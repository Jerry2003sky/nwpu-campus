"""Authentication: 30-day idToken, cross-platform credential store, env-token verification, login/logout."""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from nwpu_campus.axxt import (
    ANDROID_MOBILE_UA,
    AXXT_HOST,
    AxxtClient,
    open_same_origin_request,
    validate_same_origin_https_url,
)
from nwpu_campus.errors import (
    CAMPUS_TZ,
    AccountChangedError,
    AuthRequiredError,
    DebugLogger,
    UpstreamError,
    build_schema_diff,
)
from nwpu_campus.paths import AppPaths, FileLock, now_campus, reap_orphan_chrome
from nwpu_campus.store import (
    SCHEMA_VERSION,
    atomic_write_json,
    check_commit_session_guard_unlocked,
    clear_auth_identity_state,
    clear_chrome_profile_unlocked,
    clear_private_caches_unlocked,
    clear_public_caches_unlocked,
    load_meta,
    load_sync_state,
    load_sync_state_with_status,
    read_sync_state_unlocked,
    summarize_meta_flags,
)

_JWT_FORMAT_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_SAFE_KEYCHAIN_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]+")

KEYCHAIN_SERVICE = "nwpu-campus-idtoken"
KEYCHAIN_ACCOUNT = "default"
ENV_TOKEN_VAR = "NWPU_CAMPUS_IDTOKEN"
APP_ID = "com.lantu.MobileCampus.nwpu"

__all__ = [
    "APP_ID",
    "AuthContext",
    "CredentialBackend",
    "ENV_TOKEN_VAR",
    "JwtClaims",
    "KEYCHAIN_ACCOUNT",
    "KEYCHAIN_SERVICE",
    "KeychainLockedError",
    "KeyringBackend",
    "MacOSSecurityBackend",
    "commit_private_cache",
    "get_default_credential_backend",
    "hash_account_id",
    "hash_token",
    "inspect_auth_status_offline",
    "parse_jwt_claims",
    "perform_login",
    "perform_logout",
    "request_idtoken_via_password",
    "resolve_auth",
    "verify_active_session",
    "verify_token_with_upstream",
]


@dataclass(frozen=True, slots=True)
class JwtClaims:
    sub: str
    exp: int
    account_hash: str
    token_hash: str
    expires_at: datetime

    def is_expired(self, now: datetime | None = None) -> bool:
        current = now if now is not None else now_campus()
        return current.timestamp() >= self.exp

    def days_remaining(self, now: datetime | None = None) -> float:
        current = now if now is not None else now_campus()
        delta = (self.exp - current.timestamp()) / 86400.0
        return round(max(0.0, delta), 1)


@dataclass(frozen=True, slots=True)
class AuthContext:
    mode: str  # "token" | "qr"
    account_hash: str
    session_id: str | None
    token: str | None
    claims: JwtClaims | None
    backend: str  # "env" | "macos-keychain" | "keyring" | "qr"


class CredentialBackend(Protocol):
    name: str

    def get_token(self) -> str | None: ...
    def set_token(self, token: str) -> None: ...
    def delete_token(self) -> None: ...


def hash_account_id(raw_id: str) -> str:
    return hashlib.sha256(raw_id.strip().encode("utf-8")).hexdigest()[:16]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_jwt_claims(token: str) -> JwtClaims | None:
    """Decode JWT payload locally (no signature verify; upstream validates authenticity)."""
    if not isinstance(token, str):
        return None
    cleaned = token.strip()
    if not _JWT_FORMAT_RE.fullmatch(cleaned):
        return None
    parts = cleaned.split(".")
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(decoded.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    sub = claims.get("sub")
    exp = claims.get("exp")
    if not isinstance(sub, str) or not sub.strip():
        return None
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or not math.isfinite(exp):
        return None
    try:
        exp_int = int(exp)
        expires_at = datetime.fromtimestamp(exp_int, tz=CAMPUS_TZ)
    except (OverflowError, ValueError, OSError):
        return None
    return JwtClaims(
        sub=sub.strip(),
        exp=exp_int,
        account_hash=hash_account_id(sub),
        token_hash=hash_token(cleaned),
        expires_at=expires_at,
    )


def _map_keyring_exception(exc: Exception) -> AuthRequiredError:
    """Map keyring/keychain backend failures to deterministic exit 10 with specific recovery hints."""
    cls_name = type(exc).__name__
    mro_names = {c.__name__ for c in type(exc).__mro__}

    if "NoKeyringError" in mro_names:
        return AuthRequiredError(
            "未检测到可用的系统密码箱后端。",
            hint="请安装并启用系统密码箱后端（Linux 可安装 SecretService），或在无桌面环境中通过环境变量 NWPU_CAMPUS_IDTOKEN 传入令牌后重试。",
            stage="auth_load",
            exception_type=cls_name,
        )
    if "KeyringLocked" in mro_names or cls_name == "KeychainLockedError":
        return AuthRequiredError(
            "系统密码箱处于锁定状态或已取消解锁授权。",
            hint="请先解锁系统密码箱后直接重试命令（无需重新短信登录）；或通过环境变量 NWPU_CAMPUS_IDTOKEN 继续。",
            stage="auth_load",
            exception_type=cls_name,
        )
    if "InitError" in mro_names:
        return AuthRequiredError(
            "系统密码箱服务（如 SecretService）初始化失败或未就绪。",
            hint="请先恢复或启动 SecretService / 系统密码箱服务（如 gnome-keyring / kwallet）后重试，或改用环境变量 NWPU_CAMPUS_IDTOKEN。",
            stage="auth_load",
            exception_type=cls_name,
        )
    return AuthRequiredError(
        "读取或写入系统密码箱失败。",
        hint="请检查系统密码箱状态后重试，或改用环境变量 NWPU_CAMPUS_IDTOKEN。",
        stage="auth_load",
        exception_type=cls_name,
    )


class KeychainLockedError(Exception):
    """Raised when macOS Keychain is locked or authorization is canceled."""


_KEYCHAIN_LOCKED_CODES = (36, 51, 128)
_KEYCHAIN_LOCKED_PATTERNS = ("locked", "user interaction is not allowed", "canceled", "cancelled", "denied")


def _is_keychain_locked(proc: subprocess.CompletedProcess[str]) -> bool:
    stderr_low = (proc.stderr or "").lower()
    return proc.returncode in _KEYCHAIN_LOCKED_CODES or any(k in stderr_low for k in _KEYCHAIN_LOCKED_PATTERNS)


class MacOSSecurityBackend:
    """macOS Keychain backend using system `/usr/bin/security` to avoid venv ACL popups."""

    name = "macos-keychain"

    def __init__(self, service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT) -> None:
        self.service = service
        self.account = account

    def get_token(self) -> str | None:
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", self.service, "-a", self.account, "-w"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
        if proc.returncode == 44:  # errSecItemNotFound
            return None
        if _is_keychain_locked(proc):
            raise _map_keyring_exception(KeychainLockedError("keychain locked"))
        raise _map_keyring_exception(RuntimeError("security read error"))

    def set_token(self, token: str) -> None:
        if not isinstance(token, str) or not _SAFE_KEYCHAIN_TOKEN_RE.fullmatch(token):
            raise AuthRequiredError("令牌包含非法字符，已拒绝写入系统密码箱。", stage="auth_load")
        # Use `security -i` stdin mode so the token never appears in process argv.
        cmd_line = f'add-generic-password -U -s "{self.service}" -a "{self.account}" -w "{token}"\n'
        proc = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            if _is_keychain_locked(proc):
                raise _map_keyring_exception(KeychainLockedError("keychain locked"))
            raise _map_keyring_exception(RuntimeError("security write error"))

    def delete_token(self) -> None:
        proc = subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", self.service, "-a", self.account],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode in (0, 44):
            return
        if _is_keychain_locked(proc):
            raise _map_keyring_exception(KeychainLockedError("keychain locked"))
        raise _map_keyring_exception(RuntimeError("security delete error"))


class KeyringBackend:
    """Windows Credential Manager / Linux SecretService backend via `keyring`."""

    name = "keyring"

    def __init__(self, service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT, keyring_mod: Any = None) -> None:
        self.service = service
        self.account = account
        self._keyring = keyring_mod

    def _mod(self) -> Any:
        if self._keyring is not None:
            return self._keyring
        import keyring

        return keyring

    def get_token(self) -> str | None:
        try:
            val = self._mod().get_password(self.service, self.account)
            return val.strip() if isinstance(val, str) and val.strip() else None
        except Exception as exc:
            raise _map_keyring_exception(exc) from exc

    def set_token(self, token: str) -> None:
        try:
            self._mod().set_password(self.service, self.account, token)
        except Exception as exc:
            raise _map_keyring_exception(exc) from exc

    def delete_token(self) -> None:
        try:
            self._mod().delete_password(self.service, self.account)
        except Exception as exc:
            if "PasswordDeleteError" in {c.__name__ for c in type(exc).__mro__}:
                return
            raise _map_keyring_exception(exc) from exc


def get_default_credential_backend(platform: str | None = None) -> CredentialBackend:
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return MacOSSecurityBackend()
    return KeyringBackend()


def _open_verify_request(req: urllib.request.Request, *, timeout: float) -> Any:
    return open_same_origin_request(
        req,
        timeout=timeout,
        allowed_host=AXXT_HOST,
        endpoint_template="axxt:semester-list",
        stage="auth_load",
    )


def verify_token_with_upstream(
    token: str,
    *,
    timeout: float = 10.0,
    debug: DebugLogger | None = None,
) -> str:
    """Verify an unverified idToken against NWPU official HTTP endpoint without touching chrome-profile."""
    claims = parse_jwt_claims(token)
    if claims is None:
        raise AuthRequiredError(
            "提供的令牌格式无效。",
            hint="请提供有效的 30 天 idToken，或运行 nwpu-campus auth login 登录。",
            stage="auth_load",
        )

    client = AxxtClient(
        token,
        timeout=timeout,
        debug=debug,
        opener=_open_verify_request,
    )
    client.get_semesters(
        stage="auth_load",
        auth_hint="请确认 NWPU_CAMPUS_IDTOKEN 有效，或取消环境变量并运行 nwpu-campus auth login。",
    )
    return claims.account_hash


def _invalidate_degraded_meta_unlocked(paths: AppPaths) -> None:
    """Drop degraded, permission-denied, or incompatible meta.json on account bind/switch so new account re-syncs."""
    if not paths.meta_file.exists():
        return
    existing_meta = load_meta(paths)
    if existing_meta is None:
        try:
            paths.meta_file.unlink(missing_ok=True)
        except OSError:
            pass
        return
    _jwxt_avail, perm_denied, meta_degraded = summarize_meta_flags(existing_meta)
    if meta_degraded or perm_denied:
        try:
            paths.meta_file.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_auth(
    paths: AppPaths,
    *,
    credential_backend: CredentialBackend | None = None,
    verifier: Callable[[str], str] | None = None,
    env: Mapping[str, str] | None = None,
    debug: DebugLogger | None = None,
    now: datetime | None = None,
    allow_write: bool = True,
) -> tuple[AuthContext, list[str]]:
    """Resolve active auth context from env token, credential store, or QR session."""
    environ = os.environ if env is None else env
    current_now = now if now is not None else now_campus()
    backend = credential_backend if credential_backend is not None else get_default_credential_backend()
    warnings: list[str] = []

    env_token = (environ.get(ENV_TOKEN_VAR) or "").strip()
    if env_token:
        # Local precheck before any disk write.
        claims = parse_jwt_claims(env_token)
        if claims is None or claims.is_expired(current_now):
            raise AuthRequiredError(
                "环境变量 NWPU_CAMPUS_IDTOKEN 格式无效或已过期。",
                hint="请更新有效的 NWPU_CAMPUS_IDTOKEN，或取消环境变量并运行 nwpu-campus auth login。",
                stage="auth_load",
                record_error=False,
            )

        state, state_warnings = load_sync_state(paths, allow_write=allow_write)
        warnings.extend(state_warnings)

        if (
            state.get("verified_token_hash") == claims.token_hash
            and state.get("active_account_hash") == claims.account_hash
            and state.get("auth_mode") == "token"
            and state.get("logged_out") is False
            and state.get("session_id") is not None
        ):
            return (
                AuthContext(
                    mode="token",
                    account_hash=claims.account_hash,
                    session_id=state.get("session_id"),
                    token=env_token,
                    claims=claims,
                    backend="env",
                ),
                warnings,
            )

        # Verify upstream outside locks so failures leave existing session and profile untouched.
        pre_verify_session_id = state.get("session_id")
        verify_fn = verifier if verifier is not None else (lambda tok: verify_token_with_upstream(tok, debug=debug))
        confirmed_account_hash = verify_fn(env_token)

        if not allow_write:
            return (
                AuthContext(
                    mode="token",
                    account_hash=confirmed_account_hash,
                    session_id=pre_verify_session_id,
                    token=env_token,
                    claims=claims,
                    backend="env",
                ),
                warnings,
            )

        paths.check_writable_data_dir()
        paths.check_writable_cache_dir()
        with FileLock(paths.browser_lock_file, secure_parent=True):
            with FileLock(paths.store_lock_file, secure_parent=True):
                latest = read_sync_state_unlocked(paths)
                if latest.get("session_id") != pre_verify_session_id:
                    # Session changed mid-verification: discard result without touching disk or recent_errors.
                    if latest.get("active_account_hash") is None or latest.get("logged_out") is True:
                        raise AuthRequiredError(
                            "验证环境变量令牌期间会话已退出登录，已丢弃本次验证结果。",
                            hint="请运行 nwpu-campus auth login 或在确认退出完成后重新执行。",
                            stage="auth_load",
                            record_error=False,
                        )
                    raise AccountChangedError(
                        "验证环境变量令牌期间账号已变更，已丢弃本次验证结果。",
                        hint="请直接重试本次查询。",
                        stage="auth_load",
                        record_error=False,
                    )

                old_active = latest.get("active_account_hash")
                old_profile = latest.get("profile_account_hash")
                profile_exists = paths.chrome_profile_dir.exists() or paths.chrome_profile_dir.is_symlink()
                needs_clear_profile = old_profile != confirmed_account_hash and profile_exists
                if needs_clear_profile:
                    reap_orphan_chrome(paths.chrome_profile_dir)
                    if old_profile is not None:
                        # Invalidate stale owner before rmtree so partial deletion never leaves old owner trusted.
                        latest["profile_account_hash"] = None
                        atomic_write_json(paths.sync_state_file, latest)
                    clear_chrome_profile_unlocked(paths)
                elif old_profile is not None and old_profile != confirmed_account_hash:
                    latest["profile_account_hash"] = None
                if old_active is not None and old_active != confirmed_account_hash:
                    clear_private_caches_unlocked(paths)
                    latest["recent_errors"] = []
                if old_active != confirmed_account_hash:
                    _invalidate_degraded_meta_unlocked(paths)

                new_session_id = str(uuid.uuid4())
                latest["active_account_hash"] = confirmed_account_hash
                latest["qr_account_hash"] = None
                latest["auth_mode"] = "token"
                latest["logged_out"] = False
                latest["verified_token_hash"] = claims.token_hash
                latest["session_id"] = new_session_id
                latest["schema_version"] = SCHEMA_VERSION
                atomic_write_json(paths.sync_state_file, latest)

                return (
                    AuthContext(
                        mode="token",
                        account_hash=confirmed_account_hash,
                        session_id=new_session_id,
                        token=env_token,
                        claims=claims,
                        backend="env",
                    ),
                    warnings,
                )

    state, state_warnings, recovery_reason = load_sync_state_with_status(paths, allow_write=allow_write)
    warnings.extend(state_warnings)

    if state.get("logged_out") is True:
        if recovery_reason == "corrupt":
            msg = (
                "sync_state.json 损坏或无法解析，认证状态已重置。"
                if allow_write
                else "检测到 sync_state.json 损坏或无法解析，当前会话不可用。"
            )
        elif recovery_reason == "unmigratable":
            msg = (
                "sync_state.json 版本格式无法安全迁移，认证状态已重置。"
                if allow_write
                else "检测到 sync_state.json 版本格式无法安全迁移，当前会话不可用。"
            )
        else:
            msg = "当前处于已退出登录状态。"
        raise AuthRequiredError(
            msg,
            hint="请运行 nwpu-campus auth login 重新登录。",
            stage="auth_load",
        )

    if state.get("auth_mode") == "qr" and state.get("qr_account_hash"):
        return (
            AuthContext(
                mode="qr",
                account_hash=state["qr_account_hash"],
                session_id=state.get("session_id"),
                token=None,
                claims=None,
                backend="qr",
            ),
            warnings,
        )

    pre_bind_session_id = state.get("session_id")
    token = backend.get_token()
    if not token:
        raise AuthRequiredError(
            "尚未登录或系统密码箱中未找到有效凭证。",
            hint="请运行 nwpu-campus auth login 完成登录（或在无桌面环境设置 NWPU_CAMPUS_IDTOKEN）。",
            stage="auth_load",
        )

    claims = parse_jwt_claims(token)
    if claims is None or claims.is_expired(current_now):
        raise AuthRequiredError(
            "系统密码箱中的 idToken 无效或已过期。",
            hint="请运行 nwpu-campus auth login 重新登录。",
            stage="auth_load",
        )

    session_id = state.get("session_id")
    needs_bind = (
        state.get("active_account_hash") != claims.account_hash
        or state.get("auth_mode") != "token"
        or state.get("verified_token_hash") is not None
        or session_id is None
    )
    if allow_write and needs_bind:
        paths.check_writable_data_dir()
        paths.check_writable_cache_dir()
        with FileLock(paths.browser_lock_file, secure_parent=True):
            with FileLock(paths.store_lock_file, secure_parent=True):
                latest = read_sync_state_unlocked(paths)
                if latest.get("logged_out") is True:
                    raise AuthRequiredError(
                        "当前处于已退出登录状态。",
                        hint="请运行 nwpu-campus auth login 重新登录。",
                        stage="auth_load",
                        record_error=False,
                    )
                if latest.get("session_id") != pre_bind_session_id:
                    # Session changed while reading keychain: abort bind.
                    if latest.get("active_account_hash") is None:
                        raise AuthRequiredError(
                            "读取凭证期间当前会话已退出登录，已放弃绑定。",
                            hint="请运行 nwpu-campus auth login 重新登录。",
                            stage="auth_load",
                            record_error=False,
                        )
                    raise AccountChangedError(
                        "读取凭证期间账号已切换，已放弃旧凭证绑定。",
                        hint="请直接重试本次查询以使用当前账号。",
                        stage="auth_load",
                        record_error=False,
                    )

                old_active = latest.get("active_account_hash")
                old_profile = latest.get("profile_account_hash")
                account_changed = old_active is not None and old_active != claims.account_hash
                profile_exists = paths.chrome_profile_dir.exists() or paths.chrome_profile_dir.is_symlink()
                needs_clear_profile = old_profile != claims.account_hash and profile_exists
                if needs_clear_profile:
                    reap_orphan_chrome(paths.chrome_profile_dir)
                    if old_profile is not None:
                        latest["profile_account_hash"] = None
                        atomic_write_json(paths.sync_state_file, latest)
                    clear_chrome_profile_unlocked(paths)
                elif old_profile is not None and old_profile != claims.account_hash:
                    latest["profile_account_hash"] = None
                if account_changed:
                    clear_private_caches_unlocked(paths)
                    latest["recent_errors"] = []
                if old_active != claims.account_hash:
                    _invalidate_degraded_meta_unlocked(paths)

                session_id = str(uuid.uuid4()) if (account_changed or not latest.get("session_id")) else latest["session_id"]
                latest["active_account_hash"] = claims.account_hash
                latest["qr_account_hash"] = None
                latest["auth_mode"] = "token"
                latest["logged_out"] = False
                latest["verified_token_hash"] = None
                latest["session_id"] = session_id
                latest["schema_version"] = SCHEMA_VERSION
                atomic_write_json(paths.sync_state_file, latest)

    return (
        AuthContext(
            mode="token",
            account_hash=claims.account_hash,
            session_id=session_id,
            token=token,
            claims=claims,
            backend=backend.name,
        ),
        warnings,
    )


def commit_private_cache(
    paths: AppPaths,
    auth_ctx: AuthContext,
    writer: Callable[[], None],
) -> None:
    """Commit private cache data under store.lock only if account_hash & session_id still match."""
    paths.check_writable_data_dir()
    with FileLock(paths.store_lock_file, secure_parent=True):
        check_commit_session_guard_unlocked(paths, auth_ctx.account_hash, auth_ctx.session_id)
        writer()


def verify_active_session(paths: AppPaths, auth_ctx: AuthContext) -> None:
    """Verify sync_state is not logged out and still matches auth_ctx before reading private cache."""
    state, _ = load_sync_state(paths, allow_write=False)
    if state.get("logged_out") is True or state.get("active_account_hash") is None:
        raise AuthRequiredError(
            "当前会话已退出登录，拒绝读取旧账号私有缓存。",
            hint="请运行 nwpu-campus auth login 重新登录。",
            stage="auth_load",
            record_error=False,
        )
    if state.get("active_account_hash") != auth_ctx.account_hash or (
        auth_ctx.session_id is not None and state.get("session_id") != auth_ctx.session_id
    ):
        raise AccountChangedError(
            "账号已切换，拒绝读取旧账号私有缓存。",
            hint="请直接重试查询。",
            stage="auth_load",
            record_error=False,
        )


@contextmanager
def guard_private_upstream_error(paths: AppPaths, auth_ctx: AuthContext) -> Iterator[None]:
    """Ensure mid-flight logout or account switch takes precedence over escaped UpstreamError."""
    try:
        yield
    except UpstreamError:
        verify_active_session(paths, auth_ctx)
        raise


def inspect_auth_status_offline(
    paths: AppPaths,
    *,
    credential_backend: CredentialBackend | None = None,
    env: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """100% offline, read-only auth inspection for `nwpu-campus status` (never writes disk or leaks secrets)."""
    environ = os.environ if env is None else env
    current_now = now if now is not None else now_campus()
    backend = credential_backend if credential_backend is not None else get_default_credential_backend()

    state, _ = load_sync_state(paths, allow_write=False)
    env_set = bool((environ.get(ENV_TOKEN_VAR) or "").strip())

    if env_set:
        env_token = (environ.get(ENV_TOKEN_VAR) or "").strip()
        claims = parse_jwt_claims(env_token)
        if claims is None:
            return {
                "mode": "env_token",
                "logged_in": False,
                "backend": "env",
                "env_token_set": True,
                "expires_at": None,
                "days_remaining": 0.0,
                "status_note": "env token format invalid",
            }
        expired = claims.is_expired(current_now)
        return {
            "mode": "idtoken",
            "logged_in": not expired,
            "backend": "env",
            "env_token_set": True,
            "verified": state.get("verified_token_hash") == claims.token_hash and not state.get("logged_out", False),
            "expires_at": claims.expires_at.isoformat(timespec="seconds"),
            "days_remaining": claims.days_remaining(current_now),
        }

    if state.get("logged_out") is True:
        return {
            "mode": None,
            "logged_in": False,
            "backend": backend.name,
            "env_token_set": False,
            "expires_at": None,
            "days_remaining": 0.0,
        }

    if state.get("auth_mode") == "qr" and state.get("qr_account_hash"):
        return {
            "mode": "qr",
            "logged_in": True,
            "backend": "chrome-profile",
            "env_token_set": False,
            "expires_at": None,
            "days_remaining": None,
        }

    try:
        token = backend.get_token()
    except AuthRequiredError as exc:
        return {
            "mode": "idtoken",
            "logged_in": False,
            "backend": backend.name,
            "env_token_set": False,
            "expires_at": None,
            "days_remaining": 0.0,
            "backend_error": exc.exception_type or "KeyringError",
            "hint": exc.hint,
        }

    if not token:
        return {
            "mode": None,
            "logged_in": False,
            "backend": backend.name,
            "env_token_set": False,
            "expires_at": None,
            "days_remaining": 0.0,
        }

    claims = parse_jwt_claims(token)
    if claims is None:
        return {
            "mode": "idtoken",
            "logged_in": False,
            "backend": backend.name,
            "env_token_set": False,
            "expires_at": None,
            "days_remaining": 0.0,
            "status_note": "stored token format invalid",
        }
    return {
        "mode": "idtoken",
        "logged_in": not claims.is_expired(current_now),
        "backend": backend.name,
        "env_token_set": False,
        "expires_at": claims.expires_at.isoformat(timespec="seconds"),
        "days_remaining": claims.days_remaining(current_now),
    }


def _http_post_query(
    base_url: str,
    params: dict[str, str],
    endpoint_template: str,
    *,
    content_type: str | None = None,
    timeout: float = 15.0,
    debug: DebugLogger | None = None,
) -> dict[str, Any]:
    """POST with URL query params (AxxtSession protocol); never logs raw URL or secrets."""
    url = f"{base_url}?{urllib.parse.urlencode(params)}" if params else base_url
    headers = {
        "User-Agent": ANDROID_MOBILE_UA,
        "Accept": "application/json",
    }
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=b"", headers=headers, method="POST")
    return _execute_json_request(req, endpoint_template, timeout=timeout, debug=debug)


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    endpoint_template: str,
    *,
    timeout: float = 15.0,
    debug: DebugLogger | None = None,
) -> dict[str, Any]:
    """POST JSON body (`application/json; charset=UTF-8`) for uis attest guard endpoints."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": ANDROID_MOBILE_UA,
            "Accept": "application/json",
        },
        method="POST",
    )
    return _execute_json_request(req, endpoint_template, timeout=timeout, debug=debug)


_AUTH_ALLOWED_HOSTS = frozenset({"token.nwpu.edu.cn", "uis.nwpu.edu.cn"})
_AUTH_ORIGIN_ERROR_MSG = "校方认证响应来源不符合同源 HTTPS 约束，已中止请求。"


def _open_auth_request(
    req: urllib.request.Request,
    *,
    endpoint_template: str,
    timeout: float = 15.0,
) -> Any:
    """Open an auth/MFA HTTPS request ensuring the response comes from the expected same-origin host."""
    host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
    if host not in _AUTH_ALLOWED_HOSTS:
        raise UpstreamError(
            _AUTH_ORIGIN_ERROR_MSG,
            hint="请稍后重试，原有登录会话保持不变。",
            stage="auth_load",
            endpoint_template=endpoint_template,
            exception_type="CrossOriginRedirectError",
        )
    try:
        validate_same_origin_https_url(
            req.full_url,
            host,
            endpoint_template=endpoint_template,
            stage="auth_load",
        )
        return open_same_origin_request(
            req,
            timeout=timeout,
            allowed_host=host,
            endpoint_template=endpoint_template,
            stage="auth_load",
        )
    except UpstreamError as exc:
        if exc.exception_type == "CrossOriginRedirectError":
            raise UpstreamError(
                _AUTH_ORIGIN_ERROR_MSG,
                hint=exc.hint,
                stage=exc.stage,
                endpoint_template=exc.endpoint_template,
                http_status=exc.http_status,
                exception_type=exc.exception_type,
            ) from None
        raise


def _execute_json_request(
    req: urllib.request.Request,
    endpoint_template: str,
    *,
    timeout: float = 15.0,
    debug: DebugLogger | None = None,
    expected_keys: Sequence[str] = ("code", "data"),
) -> dict[str, Any]:
    try:
        with _open_auth_request(req, endpoint_template=endpoint_template, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        if debug:
            debug.emit("auth_load", endpoint_template=endpoint_template, http_status=status, exception_type="HTTPError")
        raise UpstreamError(
            "校方认证接口返回 HTTP 错误。",
            hint="请稍后重试；若反复失败可改用 --qr 扫码登录。",
            stage="auth_load",
            endpoint_template=endpoint_template,
            http_status=status,
            exception_type="HTTPError",
        ) from None
    except Exception as exc:
        if debug:
            debug.emit("auth_load", endpoint_template=endpoint_template, exception_type=type(exc).__name__)
        raise UpstreamError(
            "连接校方认证接口失败。",
            hint="请检查网络连接后重试。",
            stage="auth_load",
            endpoint_template=endpoint_template,
            exception_type=type(exc).__name__,
        ) from None

    if debug:
        debug.emit("auth_load", endpoint_template=endpoint_template, http_status=status)

    exp_list = list(expected_keys)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise UpstreamError(
            "校方认证接口返回非 JSON 数据。",
            hint="请稍后重试或改用 --qr 扫码登录。",
            stage="schema_parse",
            endpoint_template=endpoint_template,
            http_status=status,
            exception_type="JSONDecodeError",
            schema_diff=build_schema_diff(endpoint_template, exp_list, raw),
        ) from None
    if not isinstance(parsed, dict):
        raise UpstreamError(
            "校方认证接口响应结构异常。",
            hint="请稍后重试或改用 --qr 扫码登录。",
            stage="schema_parse",
            endpoint_template=endpoint_template,
            http_status=status,
            schema_diff=build_schema_diff(endpoint_template, exp_list, parsed),
        )
    return parsed


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _validate_securephone_send_response(resp: dict[str, Any]) -> None:
    """Validate `/attest/api/guard/securephone/send` response."""
    code = resp.get("code")
    if not _is_strict_int(code):
        raise UpstreamError(
            "校方短信发送接口响应缺少有效的 code 字段，无法确认发送状态。",
            hint="请稍后重试或改用 nwpu-campus auth login --qr。",
            stage="schema_parse",
            endpoint_template="uis:securephone-send",
            http_status=200,
            schema_diff=build_schema_diff("uis:securephone-send", ["code", "data"], resp),
        )
    data_obj = resp.get("data")
    res_val = data_obj.get("result") if isinstance(data_obj, dict) else None
    st_val = data_obj.get("status") if isinstance(data_obj, dict) else None

    if code != 0:
        raise AuthRequiredError(
            "短信验证码发送失败（可能验证会话已过期或触发频控），已中止登录。",
            hint="请稍后重新运行 nwpu-campus auth login，或改用 --qr 扫码登录。",
            stage="auth_load",
            endpoint_template="uis:securephone-send",
            http_status=200,
        )
    if isinstance(res_val, str) and res_val.strip().lower() in {"expired", "fail", "error"}:
        raise AuthRequiredError(
            "短信验证码发送被校方拒绝，已中止登录。",
            hint="请重新运行 nwpu-campus auth login，或改用 --qr 扫码登录。",
            stage="auth_load",
            endpoint_template="uis:securephone-send",
            http_status=200,
        )
    if st_val is not None:
        if not _is_strict_int(st_val):
            raise UpstreamError(
                "校方短信发送接口返回了非预期的 status 类型。",
                hint="请稍后重试或改用 --qr 扫码登录。",
                stage="schema_parse",
                endpoint_template="uis:securephone-send",
                http_status=200,
                schema_diff=build_schema_diff("uis:securephone-send", ["code", "data"], resp),
            )
        if st_val in (3, 5, 9):
            raise AuthRequiredError(
                "短信验证码发送未通过校方状态校验，已中止登录。",
                hint="请重新运行 nwpu-campus auth login，或改用 --qr 扫码登录。",
                stage="auth_load",
                endpoint_template="uis:securephone-send",
                http_status=200,
            )
        if st_val not in (0, 1, 2):
            raise UpstreamError(
                "校方短信发送接口返回了未知状态码，已中止登录。",
                hint="请稍后重试或改用 --qr 扫码登录。",
                stage="schema_parse",
                endpoint_template="uis:securephone-send",
                http_status=200,
                schema_diff=build_schema_diff("uis:securephone-send", ["code", "data"], resp),
            )


def _validate_securephone_valid_response(resp: dict[str, Any]) -> None:
    """Validate `/attest/api/guard/securephone/valid` per official NWPU login page JS (requires code==0 & status==2)."""
    code = resp.get("code")
    if not _is_strict_int(code):
        raise UpstreamError(
            "校方短信校验接口响应缺少有效的 code 字段，已中止登录。",
            hint="请稍后重试或改用 --qr 扫码登录。",
            stage="schema_parse",
            endpoint_template="uis:securephone-valid",
            http_status=200,
            schema_diff=build_schema_diff("uis:securephone-valid", ["code", "data"], resp),
        )
    if code != 0:
        raise AuthRequiredError(
            "短信验证码校验未通过，已中止登录。",
            hint="请核对验证码后重新运行 nwpu-campus auth login。",
            stage="auth_load",
            endpoint_template="uis:securephone-valid",
            http_status=200,
        )
    data_obj = resp.get("data")
    if not isinstance(data_obj, dict) or not _is_strict_int(data_obj.get("status")):
        raise UpstreamError(
            "校方短信校验接口响应缺少有效的 data.status 字段，已中止登录。",
            hint="请稍后重试或改用 --qr 扫码登录。",
            stage="schema_parse",
            endpoint_template="uis:securephone-valid",
            http_status=200,
            schema_diff=build_schema_diff(
                "uis:securephone-valid", ["result", "status"], data_obj if isinstance(data_obj, dict) else resp
            ),
        )
    if "result" in data_obj:
        res_val = data_obj["result"]
        if not isinstance(res_val, str):
            raise UpstreamError(
                "校方短信校验接口的 data.result 字段类型异常，已中止登录。",
                hint="请稍后重试或改用 --qr 扫码登录。",
                stage="schema_parse",
                endpoint_template="uis:securephone-valid",
                http_status=200,
                schema_diff=build_schema_diff("uis:securephone-valid", ["result", "status"], data_obj),
            )
        if res_val.strip().lower() != "ok":
            raise AuthRequiredError(
                "短信验证码校验未通过（result 非 ok），已中止登录。",
                hint="请重新运行 nwpu-campus auth login。",
                stage="auth_load",
                endpoint_template="uis:securephone-valid",
                http_status=200,
            )
    st_val = data_obj["status"]
    if st_val == 2:
        return
    if st_val in (0, 1, 3, 5, 9):
        raise AuthRequiredError(
            "短信验证码校验失败或已过期，已中止登录。",
            hint="请重新运行 nwpu-campus auth login 获取新验证码。",
            stage="auth_load",
            endpoint_template="uis:securephone-valid",
            http_status=200,
        )
    raise UpstreamError(
        "校方短信校验接口返回了未知的验证状态码，已中止登录。",
        hint="请稍后重试或改用 --qr 扫码登录。",
        stage="schema_parse",
        endpoint_template="uis:securephone-valid",
        http_status=200,
        schema_diff=build_schema_diff("uis:securephone-valid", ["result", "status"], data_obj),
    )


def _http_get_json(
    url: str,
    endpoint_template: str,
    *,
    timeout: float = 15.0,
    debug: DebugLogger | None = None,
    expected_keys: Sequence[str] = ("code", "data"),
) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": ANDROID_MOBILE_UA, "Accept": "application/json"},
        method="GET",
    )
    return _execute_json_request(
        req,
        endpoint_template,
        timeout=timeout,
        debug=debug,
        expected_keys=expected_keys,
    )


def _extract_nested(data: dict[str, Any], *keys: str) -> Any:
    """Extract first non-null, non-blank value across top-level and nested `data` dict."""
    for key in keys:
        if key in data:
            val = data[key]
            if val is not None and not (isinstance(val, str) and not val.strip()):
                return val
    inner = data.get("data")
    if isinstance(inner, dict):
        for key in keys:
            if key in inner:
                val = inner[key]
                if val is not None and not (isinstance(val, str) and not val.strip()):
                    return val
    return None


def request_idtoken_via_password(
    username: str,
    password: str,
    prompt_code: Callable[[], str],
    *,
    debug: DebugLogger | None = None,
) -> str:
    """Stateless 3-step token.nwpu.edu.cn login flow (detect -> optional SMS MFA -> 30-day idToken)."""
    device_id = str(uuid.uuid4())
    detect = _http_post_query(
        "https://token.nwpu.edu.cn/mfa/detect",
        {"username": username, "password": password, "deviceId": device_id},
        "token:mfa-detect",
        debug=debug,
    )
    mfa_state = str(_extract_nested(detect, "state") or "").strip()
    if not mfa_state:
        raise AuthRequiredError(
            "认证失败（可能是学号/密码错误或账号触发保护，已中止重试）。",
            hint="请核对学号与密码后重新运行 nwpu-campus auth login，或改用 --qr 扫码登录。",
            stage="auth_load",
            endpoint_template="token:mfa-detect",
        )

    need_mfa = bool(_extract_nested(detect, "need", "mfaEnabled"))
    if need_mfa:
        init_url = f"https://token.nwpu.edu.cn/mfa/initByType/securephone?state={urllib.parse.quote(mfa_state)}"
        init_resp = _http_get_json(init_url, "token:mfa-init", debug=debug, expected_keys=("gid",))
        gid = str(_extract_nested(init_resp, "gid") or "").strip()
        if not gid:
            raise UpstreamError(
                "未从校方 MFA 初始化接口获取到 gid。",
                hint="请稍后重试或改用 nwpu-campus auth login --qr。",
                stage="schema_parse",
                endpoint_template="token:mfa-init",
                schema_diff=build_schema_diff("token:mfa-init", ["gid"], init_resp),
            )
        send_resp = _http_post_json(
            "https://uis.nwpu.edu.cn/attest/api/guard/securephone/send",
            {"gid": gid},
            "uis:securephone-send",
            debug=debug,
        )
        _validate_securephone_send_response(send_resp)

        sms_code = prompt_code().strip()
        if not sms_code:
            raise AuthRequiredError(
                "未输入短信验证码，已取消登录。",
                hint="请重新运行 nwpu-campus auth login。",
                stage="auth_load",
            )
        valid_resp = _http_post_json(
            "https://uis.nwpu.edu.cn/attest/api/guard/securephone/valid",
            {"gid": gid, "code": sms_code},
            "uis:securephone-valid",
            debug=debug,
        )
        _validate_securephone_valid_response(valid_resp)

    login_params = {
        "username": username,
        "password": password,
        "appId": APP_ID,
        "geo": "",
        "deviceId": device_id,
        "osType": "android",
        "clientId": "",
        "mfaState": mfa_state,
    }
    login_resp = _http_post_query(
        "https://token.nwpu.edu.cn/password/passwordLogin",
        login_params,
        "token:password-login",
        content_type="application/json",
        debug=debug,
    )
    token = _extract_nested(login_resp, "idToken", "userToken", "token")
    if not isinstance(token, str) or not token.strip():
        raise AuthRequiredError(
            "登录未返回有效 idToken（可能是密码错误或短信校验未通过）。",
            hint="请核对信息后重试，或使用 nwpu-campus auth login --qr。",
            stage="auth_load",
            endpoint_template="token:password-login",
        )
    return token.strip()


def _commit_account_switch_browser_locked(
    paths: AppPaths,
    *,
    auth_mode: str,
    account_hash: str,
    token: str | None,
    credential_backend: CredentialBackend | None = None,
    profile_account_hash: str | None = None,
    clear_profile: bool = True,
) -> dict[str, Any]:
    """Commit account switch/login while caller already holds browser.lock."""
    backend = credential_backend if credential_backend is not None else get_default_credential_backend()
    if clear_profile:
        reap_orphan_chrome(paths.chrome_profile_dir)
    with FileLock(paths.store_lock_file, secure_parent=True):
        step1 = read_sync_state_unlocked(paths)
        clear_auth_identity_state(step1, clear_recent_errors=True)
        atomic_write_json(paths.sync_state_file, step1)

        clear_private_caches_unlocked(paths)
        if clear_profile:
            clear_chrome_profile_unlocked(paths)
        _invalidate_degraded_meta_unlocked(paths)

        verified_hash: str | None = None
        if auth_mode == "token":
            if not token:
                raise AuthRequiredError("缺少待保存的 idToken。", stage="auth_load")
            backend.set_token(token)
            verified_hash = hash_token(token)

        final_state = read_sync_state_unlocked(paths)
        new_session_id = str(uuid.uuid4())
        final_state["active_account_hash"] = account_hash
        final_state["qr_account_hash"] = account_hash if auth_mode == "qr" else None
        final_state["profile_account_hash"] = profile_account_hash
        final_state["auth_mode"] = auth_mode
        final_state["logged_out"] = False
        final_state["verified_token_hash"] = verified_hash
        final_state["session_id"] = new_session_id
        final_state["recent_errors"] = []
        final_state["schema_version"] = SCHEMA_VERSION
        atomic_write_json(paths.sync_state_file, final_state)
        return final_state


def commit_account_switch(
    paths: AppPaths,
    *,
    auth_mode: str,
    account_hash: str,
    token: str | None,
    credential_backend: CredentialBackend | None = None,
    profile_account_hash: str | None = None,
    clear_profile: bool = True,
) -> dict[str, Any]:
    """Commit account switch/login under browser.lock + store.lock; invalidates old state before wiping caches or writing credentials."""
    paths.check_writable_data_dir()
    paths.check_writable_cache_dir()

    with FileLock(paths.browser_lock_file, secure_parent=True):
        return _commit_account_switch_browser_locked(
            paths,
            auth_mode=auth_mode,
            account_hash=account_hash,
            token=token,
            credential_backend=credential_backend,
            profile_account_hash=profile_account_hash,
            clear_profile=clear_profile,
        )


def perform_login(
    paths: AppPaths,
    *,
    qr: bool = False,
    credential_backend: CredentialBackend | None = None,
    debug: DebugLogger | None = None,
    input_fn: Callable[[str], str] | None = None,
    getpass_fn: Callable[[str], str] | None = None,
    token_fetcher: Callable[[str, str, Callable[[], str]], str] | None = None,
    qr_login_fn: Callable[[AppPaths], str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Interactive login (password+MFA or --qr). Uses stderr for prompts so stdout stays pure JSON."""
    read_input = input if input_fn is None else input_fn
    read_pass = getpass.getpass if getpass_fn is None else getpass_fn
    warnings: list[str] = []
    warnings.extend(paths.check_writable_data_dir())
    warnings.extend(paths.check_writable_cache_dir())

    def _prompt_interactive(fn: Callable[[str], str], label: str) -> str:
        try:
            sys.stderr.write(label)
            sys.stderr.flush()
            return fn("")
        except (EOFError, OSError):
            raise AuthRequiredError(
                "当前终端不支持交互式输入，无法完成登录。",
                hint="请在自己的交互式终端中直接运行 nwpu-campus auth login（或 --qr）完成登录。",
                stage="auth_load",
                record_error=False,
            ) from None

    if qr:
        if qr_login_fn is None:
            raise ValueError("qr=True requires qr_login_fn")
        # Hold browser.lock continuously from QR scan through commit so no stale session can slip in between.
        with FileLock(paths.browser_lock_file, secure_parent=True):
            qr_account_hash = qr_login_fn(paths)
            _commit_account_switch_browser_locked(
                paths,
                auth_mode="qr",
                account_hash=qr_account_hash,
                token=None,
                credential_backend=credential_backend,
                profile_account_hash=qr_account_hash,
                clear_profile=False,
            )
        result: dict[str, Any] = {
            "mode": "qr",
            "logged_in": True,
            "backend": "chrome-profile",
            "expires_at": None,
            "days_remaining": None,
        }
    else:
        username = _prompt_interactive(read_input, "请输入西工大翱翔门户学号/工号: ").strip()
        if not username:
            raise AuthRequiredError("未输入学号/工号，已取消登录。", stage="auth_load", record_error=False)
        password = _prompt_interactive(read_pass, "请输入密码（输入不回显）: ")
        if not password:
            raise AuthRequiredError("未输入密码，已取消登录。", stage="auth_load", record_error=False)

        def _prompt_sms() -> str:
            return _prompt_interactive(read_input, "已发送短信验证码，请输入验证码: ")

        fetcher = token_fetcher or (lambda u, p, fn: request_idtoken_via_password(u, p, fn, debug=debug))
        token = fetcher(username, password, _prompt_sms)
        claims = parse_jwt_claims(token)
        if claims is None:
            raise AuthRequiredError("获取到的 idToken 无法解析。", stage="auth_load")

        backend = credential_backend if credential_backend is not None else get_default_credential_backend()
        commit_account_switch(
            paths,
            auth_mode="token",
            account_hash=claims.account_hash,
            token=token,
            credential_backend=backend,
            profile_account_hash=None,
            clear_profile=True,
        )
        result = {
            "mode": "idtoken",
            "logged_in": True,
            "backend": backend.name,
            "expires_at": claims.expires_at.isoformat(timespec="seconds"),
            "days_remaining": claims.days_remaining(),
        }

    return result, warnings


def perform_logout(
    paths: AppPaths,
    *,
    remove_all: bool = False,
    credential_backend: CredentialBackend | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Log out atomically: persist logged_out first so crashes never leave lingering tokens/caches resurrectable."""
    environ = os.environ if env is None else env
    backend = credential_backend if credential_backend is not None else get_default_credential_backend()
    warnings: list[str] = []
    warnings.extend(paths.check_writable_data_dir())
    warnings.extend(paths.check_writable_cache_dir())

    with FileLock(paths.browser_lock_file, secure_parent=True):
        with FileLock(paths.store_lock_file, secure_parent=True):
            state = read_sync_state_unlocked(paths)
            clear_auth_identity_state(state, logged_out=True, clear_recent_errors=True)
            atomic_write_json(paths.sync_state_file, state)

            clear_private_caches_unlocked(paths)
            if remove_all:
                clear_public_caches_unlocked(paths)
            try:
                clear_chrome_profile_unlocked(paths)
            except UpstreamError as exc:
                warnings.append(
                    f"本地退出状态已生效，但未能完整清理专用浏览器目录，目录中可能仍有残留（{exc.message}）；请先手动关闭占用该目录的后台浏览器进程或检查权限后再清理。"
                )

            try:
                backend.delete_token()
            except AuthRequiredError:
                warnings.append("本地退出状态已生效，但未能从系统密码箱删除旧令牌（请手动检查系统密码箱）。")

    env_still_set = bool((environ.get(ENV_TOKEN_VAR) or "").strip())
    if env_still_set:
        warnings.append(
            "检测到当前环境中仍设置了 NWPU_CAMPUS_IDTOKEN，本地会话已清理；请在父 Shell 中手动取消该环境变量（如 `unset NWPU_CAMPUS_IDTOKEN` 或 PowerShell `Remove-Item Env:NWPU_CAMPUS_IDTOKEN`）。"
        )

    return (
        {
            "logged_out": True,
            "removed_all_caches": remove_all,
            "env_token_still_set": env_still_set,
        },
        warnings,
    )
