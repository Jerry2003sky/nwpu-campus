"""Tests for auth, keyring error classes, NWPU_CAMPUS_IDTOKEN 5 scenarios, logout crash, and profile guards."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from typing import Any

import keyring.errors as kr_errors
import pytest

import nwpu_campus.auth as auth_mod
import nwpu_campus.cli as cli_mod
from nwpu_campus.auth import (
    AuthContext,
    KeyringBackend,
    commit_account_switch,
    commit_private_cache,
    hash_account_id,
    parse_jwt_claims,
    perform_login,
    perform_logout,
    request_idtoken_via_password,
    resolve_auth,
    verify_active_session,
    verify_token_with_upstream,
)
from nwpu_campus.browser import BrowserSession, prepare_profile_before_launch
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_AUTH,
    EXIT_OK,
    EXIT_UPSTREAM_ERROR,
    AccountChangedError,
    AuthRequiredError,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.store import (
    SCHEMA_VERSION,
    atomic_write_json,
    load_meta,
    load_sync_state,
    merge_rooms_building_week,
    record_recent_error,
)
from tests.conftest import (
    FakeCredentialBackend,
    FakeTransport,
    dt_campus,
    make_changan_layout,
    make_fake_jwt,
    make_raw_b_room,
    make_sample_meta,
)

FUTURE_EXP = 4102444800  # 2100-01-01
PAST_EXP = 1700000000  # 2023-11-14


@pytest.mark.parametrize(
    ("exc_cls", "expected_keyword"),
    [
        (kr_errors.NoKeyringError, "NWPU_CAMPUS_IDTOKEN"),
        (kr_errors.InitError, "SecretService"),
        (kr_errors.KeyringLocked, "解锁"),
    ],
)
def test_keyring_three_exception_classes_produce_distinct_hints(exc_cls: type[Exception], expected_keyword: str) -> None:
    class BrokenKeyring:
        def get_password(self, service: str, account: str) -> str | None:
            raise exc_cls("simulated keyring failure")

    backend = KeyringBackend(keyring_mod=BrokenKeyring())
    with pytest.raises(AuthRequiredError) as exc_info:
        backend.get_token()
    err = exc_info.value
    assert err.exit_code == 10
    assert err.error_code == "AUTH_REQUIRED"
    assert expected_keyword in err.hint
    if exc_cls is kr_errors.KeyringLocked:
        assert "无需重新短信登录" in err.hint


def test_env_token_five_scenarios(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 11, 28, 12, 0)
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A1")
    tok_a2 = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A2")
    tok_b_fake = make_fake_jwt("2099000002", FUTURE_EXP, "SIG_B_FAKE")
    tok_expired = make_fake_jwt("2099000001", PAST_EXP, "SIG_OLD")

    # Local expired precheck fails immediately without touching disk
    with pytest.raises(AuthRequiredError):
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_expired}, now=now)
    assert not isolated_paths.sync_state_file.exists()

    # Valid env token verifies once; 2nd call hits verified_token_hash cache
    verify_calls: list[str] = []

    def ok_verifier(tok: str) -> str:
        verify_calls.append(tok)
        claims = parse_jwt_claims(tok)
        assert claims is not None
        return claims.account_hash

    ctx1, _ = resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_a}, verifier=ok_verifier, now=now)
    assert len(verify_calls) == 1
    assert ctx1.account_hash == hash_account_id("2099000001")
    assert ctx1.session_id is not None

    # Write private bus cache bound to account A
    commit_private_cache(
        isolated_paths,
        ctx1,
        lambda: atomic_write_json(
            isolated_paths.bus_file,
            {"schema_version": SCHEMA_VERSION, "account_hash": ctx1.account_hash, "trips": ["t1"]},
        ),
    )
    assert isolated_paths.bus_file.exists()

    ctx1_cached, _ = resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_a}, verifier=ok_verifier, now=now)
    assert len(verify_calls) == 1
    assert ctx1_cached.session_id == ctx1.session_id

    # Rejected env token leaves active session A and cache intact
    def rejecting_verifier(tok: str) -> str:
        verify_calls.append(tok)
        raise AuthRequiredError("rejected by upstream", stage="auth_load")

    for bad_tok in (tok_b_fake, tok_a2):
        with pytest.raises(AuthRequiredError):
            resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": bad_tok}, verifier=rejecting_verifier, now=now)
    state_after_reject, _ = load_sync_state(isolated_paths, allow_write=False)
    assert state_after_reject["active_account_hash"] == ctx1.account_hash
    assert state_after_reject["session_id"] == ctx1.session_id
    assert isolated_paths.bus_file.exists()

    # Upstream 5xx/timeout exits 20 and leaves session untouched
    def flaky_verifier(_tok: str) -> str:
        raise UpstreamError("503 timeout", stage="auth_load", http_status=503)

    with pytest.raises(UpstreamError) as ue:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_a2}, verifier=flaky_verifier, now=now)
    assert ue.value.exit_code == 20
    state_after_5xx, _ = load_sync_state(isolated_paths, allow_write=False)
    assert state_after_5xx["active_account_hash"] == ctx1.account_hash
    assert state_after_5xx["session_id"] == ctx1.session_id

    # Concurrent logout during verification discards result without resurrecting session
    def verifier_with_concurrent_logout(tok: str) -> str:
        perform_logout(isolated_paths, credential_backend=FakeCredentialBackend(), env={"NWPU_CAMPUS_IDTOKEN": tok})
        claims = parse_jwt_claims(tok)
        assert claims is not None
        return claims.account_hash

    with pytest.raises(AuthRequiredError) as mid_err:
        resolve_auth(
            isolated_paths,
            env={"NWPU_CAMPUS_IDTOKEN": tok_a2},
            verifier=verifier_with_concurrent_logout,
            now=now,
        )
    assert mid_err.value.record_error is False
    state_after_mid, _ = load_sync_state(isolated_paths, allow_write=False)
    assert state_after_mid["logged_out"] is True
    assert state_after_mid["active_account_hash"] is None
    assert state_after_mid["recent_errors"] == []

    # Late commit after logout is blocked with AUTH_REQUIRED and writes nothing
    with pytest.raises(AuthRequiredError) as late_err:
        commit_private_cache(
            isolated_paths,
            ctx1,
            lambda: atomic_write_json(isolated_paths.bus_file, {"schema_version": 1, "leaked": True}),
        )
    assert late_err.value.exit_code == 10
    assert late_err.value.error_code == "AUTH_REQUIRED"
    assert late_err.value.record_error is False
    assert not isolated_paths.bus_file.exists()


def test_logout_crash_after_step1_blocks_stale_caches_and_lingering_keychain(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_CRASH")
    backend = FakeCredentialBackend(initial_token=tok_a)
    ctx_a, _ = resolve_auth(isolated_paths, credential_backend=backend, env={}, now=dt_campus(2026, 11, 28, 12, 0))
    atomic_write_json(
        isolated_paths.bus_file,
        {"schema_version": SCHEMA_VERSION, "account_hash": ctx_a.account_hash, "trips": ["secret-trip"]},
    )

    # Simulate crash right after Step 1 (logged_out=True saved, but bus.json & keychain NOT yet deleted)
    with monkeypatch.context() as m:
        m.setattr(
            auth_mod,
            "clear_private_caches_unlocked",
            lambda _paths: (_ for _ in ()).throw(RuntimeError("simulated crash after logout step 1")),
        )
        with pytest.raises(RuntimeError, match="simulated crash"):
            perform_logout(isolated_paths, credential_backend=backend, env={})

    assert isolated_paths.bus_file.exists()
    assert backend.token == tok_a

    with pytest.raises(AuthRequiredError):
        resolve_auth(isolated_paths, credential_backend=backend, env={}, now=dt_campus(2026, 11, 28, 12, 5))

    with pytest.raises(AuthRequiredError):
        verify_active_session(isolated_paths, ctx_a)

    with pytest.raises(AuthRequiredError):
        commit_private_cache(isolated_paths, ctx_a, lambda: None)


def test_concurrent_account_switch_returns_account_changed_without_leak(isolated_paths: AppPaths) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "SIG_B")
    backend = FakeCredentialBackend(initial_token=tok_a)
    ctx_a, _ = resolve_auth(isolated_paths, credential_backend=backend, env={}, now=dt_campus(2026, 11, 28, 12, 0))

    # Another process switches to Account B
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000002"),
        token=tok_b,
        credential_backend=backend,
    )

    # Account A's in-flight request tries to commit -> ACCOUNT_CHANGED (exit 10), no disk write, record_error=False
    with pytest.raises(AccountChangedError) as exc_info:
        commit_private_cache(
            isolated_paths,
            ctx_a,
            lambda: atomic_write_json(isolated_paths.bus_file, {"schema_version": 1, "old_user": "2099000001"}),
        )
    assert exc_info.value.exit_code == 10
    assert exc_info.value.error_code == "ACCOUNT_CHANGED"
    assert exc_info.value.record_error is False
    assert not isolated_paths.bus_file.exists()


def test_logout_reports_env_token_still_set(isolated_paths: AppPaths) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP)
    data, warns = perform_logout(
        isolated_paths,
        credential_backend=FakeCredentialBackend(initial_token=tok),
        env={"NWPU_CAMPUS_IDTOKEN": tok},
    )
    assert data["logged_out"] is True
    assert data["env_token_still_set"] is True
    assert any("unset NWPU_CAMPUS_IDTOKEN" in w for w in warns)


def test_browser_profile_size_guard_token_vs_qr_mode(isolated_paths: AppPaths) -> None:
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    blob = isolated_paths.chrome_profile_dir / "big.bin"
    blob.write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MB

    # Seed matching active QR session before profile check
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": "qrhash1",
            "qr_account_hash": "qrhash1",
            "profile_account_hash": "qrhash1",
            "auth_mode": "qr",
            "logged_out": False,
            "session_id": "s1",
            "verified_token_hash": None,
            "vacation_probe": {"rooms": {}, "bus": {}, "courses": {}},
            "recent_errors": [],
        },
    )

    # QR mode over threshold (1 MB) -> warns ONLY, keeps profile intact!
    qr_ctx = AuthContext(mode="qr", account_hash="qrhash1", session_id="s1", token=None, claims=None, backend="qr")
    warns_qr = prepare_profile_before_launch(isolated_paths, qr_ctx, max_profile_mb=1)
    assert blob.exists()
    assert any("未自动删除" in w for w in warns_qr)

    # Switch active session to token mode and verify over-threshold profile auto-wipes & rebuilds!
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": "tokhash1",
            "qr_account_hash": None,
            "profile_account_hash": "tokhash1",
            "auth_mode": "token",
            "logged_out": False,
            "session_id": "s2",
            "verified_token_hash": None,
            "vacation_probe": {"rooms": {}, "bus": {}, "courses": {}},
            "recent_errors": [],
        },
    )
    tok_ctx = AuthContext(mode="token", account_hash="tokhash1", session_id="s2", token="t", claims=None, backend="env")
    warns_tok = prepare_profile_before_launch(isolated_paths, tok_ctx, max_profile_mb=1)
    assert not blob.exists()
    assert isolated_paths.chrome_profile_dir.exists()
    assert any("自动清空" in w for w in warns_tok)


class _FakeHTTPResponse:
    def __init__(self, body: Any, status: int = 200) -> None:
        self.status = status
        self._raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None



def test_verify_token_positive_contract_via_urlopen(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = dt_campus(2026, 11, 28, 12, 0)
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "SIG_B")

    # Valid positive contract: HTTP 200 + success===True + dict data
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse(
            {"requestId": "req1", "success": True, "data": {"current_semester": {"id": 1}}, "error": None}, status=200
        ),
    )
    ctx_a, _ = resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_a}, now=now)
    assert ctx_a.account_hash == hash_account_id("2099000001")
    commit_private_cache(
        isolated_paths,
        ctx_a,
        lambda: atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": ctx_a.account_hash}),
    )

    def _assert_session_a_intact() -> None:
        st, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st["active_account_hash"] == ctx_a.account_hash
        assert st["session_id"] == ctx_a.session_id
        assert isolated_paths.bus_file.exists()

    # HTTP 401 -> exit 10 AUTH_REQUIRED, session A intact
    def _raise_401(req: Any, *, timeout: float = 10.0) -> Any:
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(auth_mod, "_open_verify_request", _raise_401)
    with pytest.raises(AuthRequiredError) as e401:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e401.value.exit_code == EXIT_AUTH
    _assert_session_a_intact()

    # HTTP 200 {"success": false} without auth code -> exit 20 UPSTREAM_ERROR
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse({"success": False}, status=200),
    )
    with pytest.raises(UpstreamError) as e_false:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_false.value.exit_code == EXIT_UPSTREAM_ERROR
    _assert_session_a_intact()

    # HTTP 200 non-dict data -> exit 20 UPSTREAM_ERROR
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse({"success": True, "data": []}, status=200),
    )
    with pytest.raises(UpstreamError) as e_list:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_list.value.exit_code == EXIT_UPSTREAM_ERROR
    _assert_session_a_intact()

    # Exact auth error code "00101P401" -> exit 10 AUTH_REQUIRED
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse(
            {"success": False, "error": {"code": "00101P401", "title": "auth failed"}, "data": None}, status=200
        ),
    )
    with pytest.raises(AuthRequiredError) as e_nested:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_nested.value.exit_code == EXIT_AUTH
    _assert_session_a_intact()

    # Unrelated code containing "401" -> exit 20 UPSTREAM_ERROR
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse(
            {"success": False, "error": {"code": "ERR_14010"}, "data": None}, status=200
        ),
    )
    with pytest.raises(UpstreamError) as e_substr:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_substr.value.exit_code == EXIT_UPSTREAM_ERROR
    _assert_session_a_intact()

    # Non-200 HTTP 202 with valid-looking body -> exit 20, session A intact
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse(
            {"requestId": "req2", "success": True, "data": {"current_semester": {"id": 1}}, "error": None}, status=202
        ),
    )
    with pytest.raises(UpstreamError) as e_202:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_202.value.exit_code == EXIT_UPSTREAM_ERROR
    _assert_session_a_intact()

    # Conflicting success===True + explicit auth rejection -> exit 10 AUTH_REQUIRED
    for conflicting in (
        {"success": True, "data": {"ok": 1}, "code": 401},
        {"success": True, "data": {"ok": 1}, "error": {"code": "00101P401"}},
    ):
        monkeypatch.setattr(
            auth_mod,
            "_open_verify_request",
            lambda req, *, timeout=10.0, body=conflicting: _FakeHTTPResponse(body, status=200),
        )
        with pytest.raises(AuthRequiredError) as e_conf_auth:
            resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
        assert e_conf_auth.value.exit_code == EXIT_AUTH
        _assert_session_a_intact()

    # Conflicting success===True + non-null unknown error -> exit 20 UPSTREAM_ERROR
    monkeypatch.setattr(
        auth_mod,
        "_open_verify_request",
        lambda req, *, timeout=10.0: _FakeHTTPResponse(
            {"success": True, "data": {"ok": 1}, "error": {"code": "TEMP_ERR"}}, status=200
        ),
    )
    with pytest.raises(UpstreamError) as e_conf_up:
        resolve_auth(isolated_paths, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert e_conf_up.value.exit_code == EXIT_UPSTREAM_ERROR
    _assert_session_a_intact()



def test_env_b_keychain_a_env_b_cycle_and_concurrent_switch_guard(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 11, 28, 12, 0)
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "SIG_B")
    tok_c = make_fake_jwt("2099000003", FUTURE_EXP, "SIG_C")
    backend = FakeCredentialBackend(initial_token=tok_a)

    verify_calls: list[str] = []

    def verifier(tok: str) -> str:
        verify_calls.append(tok)
        c = parse_jwt_claims(tok)
        assert c is not None
        return c.account_hash

    # Env B binds, verifies once, writes private cache and recent_error
    ctx_b1, _ = resolve_auth(isolated_paths, credential_backend=backend, verifier=verifier, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert len(verify_calls) == 1
    commit_private_cache(
        isolated_paths,
        ctx_b1,
        lambda: atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": ctx_b1.account_hash}),
    )
    record_recent_error(isolated_paths, {"stage": "api_fetch", "error_code": "UPSTREAM_ERROR"})

    # Unset env falls back to Keychain A and wipes B's session/private cache
    ctx_a, _ = resolve_auth(isolated_paths, credential_backend=backend, verifier=verifier, env={}, now=now)
    assert ctx_a.account_hash == hash_account_id("2099000001")
    assert ctx_a.session_id != ctx_b1.session_id
    assert not isolated_paths.bus_file.exists()
    st_a, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_a["active_account_hash"] == ctx_a.account_hash
    assert st_a["verified_token_hash"] is None
    assert st_a["recent_errors"] == []

    # B's stale in-flight request is rejected with ACCOUNT_CHANGED!
    with pytest.raises(AccountChangedError) as acc_err:
        commit_private_cache(isolated_paths, ctx_b1, lambda: None)
    assert acc_err.value.exit_code == EXIT_AUTH
    assert acc_err.value.record_error is False

    # Re-enabling Env B must re-verify upstream
    ctx_b2, _ = resolve_auth(isolated_paths, credential_backend=backend, verifier=verifier, env={"NWPU_CAMPUS_IDTOKEN": tok_b}, now=now)
    assert len(verify_calls) == 2
    assert ctx_b2.account_hash == hash_account_id("2099000002")
    assert ctx_b2.session_id != ctx_a.session_id

    # Concurrent account switch to C during Keychain read aborts bind and preserves C's cache
    class RacingKeychainBackend(FakeCredentialBackend):
        def get_token(self) -> str | None:
            # Simulate Account C completing `auth login` while we were reading Keychain A!
            commit_account_switch(
                isolated_paths,
                auth_mode="token",
                account_hash=hash_account_id("2099000003"),
                token=tok_c,
                credential_backend=FakeCredentialBackend(),
            )
            st_c, _ = load_sync_state(isolated_paths, allow_write=False)
            atomic_write_json(
                isolated_paths.bus_file,
                {"schema_version": SCHEMA_VERSION, "account_hash": st_c["active_account_hash"], "owner": "C"},
            )
            return tok_a

    with pytest.raises(AccountChangedError) as race_err:
        resolve_auth(isolated_paths, credential_backend=RacingKeychainBackend(tok_a), env={}, now=now)
    assert race_err.value.exit_code == EXIT_AUTH
    assert race_err.value.record_error is False
    st_after, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after["active_account_hash"] == hash_account_id("2099000003")
    assert isolated_paths.bus_file.exists()
    assert json.loads(isolated_paths.bus_file.read_text(encoding="utf-8"))["owner"] == "C"



def test_run_cli_aborts_before_wiping_new_qr_profile_or_after_logout(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    now = dt_campus(2026, 11, 28, 12, 0)
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_A")
    backend = FakeCredentialBackend(initial_token=tok_a)
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())

    # Account A initially active
    ctx_a, _ = resolve_auth(isolated_paths, credential_backend=backend, env={}, now=now)

    # Account B switches via QR after A resolves auth_ctx
    qr_marker = isolated_paths.chrome_profile_dir / "qr_session_cookie.marker"

    def _switch_to_qr_then_make_session() -> BrowserSession:
        commit_account_switch(
            isolated_paths,
            auth_mode="qr",
            account_hash="qr_account_b_hash",
            token=None,
            credential_backend=backend,
        )
        isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        qr_marker.write_text("KEEP_ME_QR_B", encoding="utf-8")
        record_recent_error(isolated_paths, {"stage": "api_fetch", "error_code": "SENTINEL_B"})
        return BrowserSession(isolated_paths, ctx_a, headless=True)

    rc_switch = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=_switch_to_qr_then_make_session,
        now_dt=now,
    )
    assert rc_switch == EXIT_AUTH
    out_switch = json.loads(capsys.readouterr().out)
    assert out_switch["error_code"] == "ACCOUNT_CHANGED"
    assert qr_marker.exists() and qr_marker.read_text(encoding="utf-8") == "KEEP_ME_QR_B"
    st_after_switch, _ = load_sync_state(isolated_paths, allow_write=False)
    assert [e["error_code"] for e in st_after_switch["recent_errors"]] == ["SENTINEL_B"]

    # Concurrent logout while A waits fails with AUTH_REQUIRED without recording recent_errors
    def _logout_then_make_session() -> BrowserSession:
        perform_logout(isolated_paths, credential_backend=backend, env={})
        return BrowserSession(isolated_paths, ctx_a, headless=True)

    rc_logout = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=_logout_then_make_session,
        now_dt=now,
    )
    assert rc_logout == EXIT_AUTH
    out_logout = json.loads(capsys.readouterr().out)
    assert out_logout["error_code"] == "AUTH_REQUIRED"
    st_after_logout, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after_logout["logged_out"] is True
    assert st_after_logout["recent_errors"] == []



def test_password_sms_protocol_and_validation_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    expected_tok = make_fake_jwt("2099000001", FUTURE_EXP, "PWD_TOKEN")

    def _run_flow(
        send_resp: dict[str, Any],
        valid_resp: dict[str, Any] | None = None,
        login_resp: dict[str, Any] | None = None,
    ) -> tuple[str, list[dict[str, Any]], int]:
        captured: list[dict[str, Any]] = []
        prompt_count = 0

        def fake_open(req: urllib.request.Request, *, endpoint_template: str, timeout: float = 15.0) -> _FakeHTTPResponse:
            url = req.full_url
            body = req.data.decode("utf-8") if isinstance(req.data, bytes) else None
            headers = {k.lower(): v for k, v in req.header_items()}
            captured.append({"url": url, "method": req.get_method(), "body": body, "headers": headers})
            if "/mfa/detect" in url:
                return _FakeHTTPResponse({"code": 0, "data": {"state": "STATE_123", "need": True}})
            if "/mfa/initByType/securephone" in url:
                return _FakeHTTPResponse({"code": 0, "data": {"gid": "GID_456", "securePhone": "138****0000"}})
            if "/attest/api/guard/securephone/send" in url:
                return _FakeHTTPResponse(send_resp)
            if "/attest/api/guard/securephone/valid" in url:
                assert valid_resp is not None
                return _FakeHTTPResponse(valid_resp)
            if "/password/passwordLogin" in url:
                return _FakeHTTPResponse(login_resp or {"code": 0, "data": {"userToken": expected_tok}})
            raise AssertionError(f"Unexpected URL: {url}")

        def prompt_code() -> str:
            nonlocal prompt_count
            prompt_count += 1
            return "654321"

        monkeypatch.setattr(auth_mod, "_open_auth_request", fake_open)
        tok = request_idtoken_via_password("2099000001", "Pass!123", prompt_code)
        return tok, captured, prompt_count

    # Happy path: POST+Query on token.nwpu.edu.cn, JSON body on uis.nwpu.edu.cn
    tok, reqs, prompts = _run_flow(
        send_resp={"code": 0, "data": {"result": "ok", "status": 1}, "message": None},
        valid_resp={"code": 0, "data": {"result": "ok", "status": 2}, "message": None},
    )
    assert tok == expected_tok
    assert prompts == 1
    assert len(reqs) == 5
    assert reqs[0]["method"] == "POST" and "username=2099000001" in reqs[0]["url"] and reqs[0]["body"] == ""
    assert reqs[2]["method"] == "POST"
    assert "application/json" in reqs[2]["headers"].get("content-type", "").lower()
    assert json.loads(reqs[2]["body"]) == {"gid": "GID_456"}
    assert reqs[3]["method"] == "POST"
    assert "application/json" in reqs[3]["headers"].get("content-type", "").lower()
    assert json.loads(reqs[3]["body"]) == {"gid": "GID_456", "code": "654321"}
    assert reqs[4]["method"] == "POST" and "mfaState=STATE_123" in reqs[4]["url"] and reqs[4]["body"] == ""

    # send failure -> exit 10, 0 prompts
    prompt_calls = 0

    def _no_prompt() -> str:
        nonlocal prompt_calls
        prompt_calls += 1
        return "000000"

    def _mock_for(send_r: dict[str, Any], valid_r: dict[str, Any] | None = None) -> list[str]:
        seen_urls: list[str] = []

        def fake_u(req: urllib.request.Request, *, endpoint_template: str, timeout: float = 15.0) -> _FakeHTTPResponse:
            seen_urls.append(req.full_url)
            if "/mfa/detect" in req.full_url:
                return _FakeHTTPResponse({"code": 0, "data": {"state": "S1", "need": True}})
            if "/mfa/initByType/securephone" in req.full_url:
                return _FakeHTTPResponse({"code": 0, "data": {"gid": "G1"}})
            if "/securephone/send" in req.full_url:
                return _FakeHTTPResponse(send_r)
            if "/securephone/valid" in req.full_url:
                assert valid_r is not None
                return _FakeHTTPResponse(valid_r)
            raise AssertionError(f"passwordLogin must NOT be called: {req.full_url}")

        monkeypatch.setattr(auth_mod, "_open_auth_request", fake_u)
        return seen_urls

    _mock_for({"code": -1, "data": {"result": "expired"}, "message": None})
    with pytest.raises(AuthRequiredError) as e_send_exp:
        request_idtoken_via_password("2099000001", "Pass!123", _no_prompt)
    assert e_send_exp.value.exit_code == EXIT_AUTH
    assert prompt_calls == 0

    # send missing `code` -> exit 20 UPSTREAM_ERROR
    _mock_for({"data": {"result": "ok"}})
    with pytest.raises(UpstreamError) as e_send_bad:
        request_idtoken_via_password("2099000001", "Pass!123", _no_prompt)
    assert e_send_bad.value.exit_code == EXIT_UPSTREAM_ERROR
    assert prompt_calls == 0

    # valid expired/failed status (9 or 3) -> exit 10, 0 passwordLogin calls
    for fail_status in (9, 3, 1):
        urls = _mock_for(
            {"code": 0, "data": {"result": "ok", "status": 1}},
            {"code": 0, "data": {"result": "ok", "status": fail_status}, "message": None},
        )
        with pytest.raises(AuthRequiredError) as e_val_fail:
            request_idtoken_via_password("2099000001", "Pass!123", lambda: "123456")
        assert e_val_fail.value.exit_code == EXIT_AUTH
        assert not any("passwordLogin" in u for u in urls)

    # valid unknown integer status -> exit 20 UPSTREAM_ERROR
    urls_unk = _mock_for(
        {"code": 0, "data": {"result": "ok", "status": 1}},
        {"code": 0, "data": {"result": "ok", "status": 42}},
    )
    with pytest.raises(UpstreamError) as e_val_unk:
        request_idtoken_via_password("2099000001", "Pass!123", lambda: "123456")
    assert e_val_unk.value.exit_code == EXIT_UPSTREAM_ERROR
    assert not any("passwordLogin" in u for u in urls_unk)

    # Dual token fields pick first non-blank value; omitted optional `result` is allowed
    tok_dual, _, _ = _run_flow(
        send_resp={"code": 0, "data": {"result": "ok", "status": 1}},
        valid_resp={"code": 0, "data": {"status": 2}},
        login_resp={"code": 0, "data": {"idToken": "  ", "userToken": expected_tok}},
    )
    assert tok_dual == expected_tok

    # Explicit `result: null` fails (distinguished from omitted optional `result`)
    urls_null = _mock_for(
        {"code": 0, "data": {"result": "ok", "status": 1}},
        {"code": 0, "data": {"result": None, "status": 2}},
    )
    with pytest.raises(UpstreamError) as e_val_null:
        request_idtoken_via_password("2099000001", "Pass!123", lambda: "123456")
    assert e_val_null.value.exit_code == EXIT_UPSTREAM_ERROR
    assert e_val_null.value.stage == "schema_parse"
    assert not any("passwordLogin" in u for u in urls_null)

    # Explicit non-ok `result: "fail"` with status==2 -> exit 10 AUTH_REQUIRED
    urls_non_ok = _mock_for(
        {"code": 0, "data": {"result": "ok", "status": 1}},
        {"code": 0, "data": {"result": "fail", "status": 2}},
    )
    with pytest.raises(AuthRequiredError) as e_val_non_ok:
        request_idtoken_via_password("2099000001", "Pass!123", lambda: "123456")
    assert e_val_non_ok.value.exit_code == EXIT_AUTH
    assert not any("passwordLogin" in u for u in urls_non_ok)


def test_verify_token_blocks_cross_origin_and_downgrade_redirects(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject cross-origin, HTTP-downgrade, and non-443 redirects before forwarding x-cas-token; allow same-origin HTTPS."""
    tok_secret = make_fake_jwt("2099000001", FUTURE_EXP, "CANARY_TOKEN_SIG")
    seen_urls: list[str] = []
    redirect_target: list[str] = []

    def _make_resp(url: str, status: int, *, location: str | None = None, body: bytes = b"") -> Any:
        hdrs = email.message.Message()
        if location is not None:
            hdrs["Location"] = location
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=status)
        resp.msg = "Found" if status == 302 else "OK"  # type: ignore[attr-defined]
        return resp

    def _fake_https_open(self: Any, req: urllib.request.Request) -> Any:
        seen_urls.append(req.full_url)
        if len(seen_urls) == 1 and redirect_target:
            return _make_resp(req.full_url, 302, location=redirect_target[0])
        return _make_resp(
            req.full_url,
            200,
            body=json.dumps({"success": True, "data": {"current_semester": {"id": 1}}, "error": None}).encode("utf-8"),
        )

    def _fake_http_open(self: Any, req: urllib.request.Request) -> Any:
        seen_urls.append(req.full_url)
        raise AssertionError(f"HTTP hop must never be sent: {req.full_url}")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", _fake_https_open)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", _fake_http_open)

    # Cross-origin, HTTP downgrade, and non-443 redirects abort before hop 2
    for bad_location in (
        "https://evil.example/steal-token",
        "http://axxt.nwpu.edu.cn/third-api/v1/learn-space/semester/list",
        "https://axxt.nwpu.edu.cn:8443/third-api/v1/learn-space/semester/list",
    ):
        seen_urls.clear()
        redirect_target[:] = [bad_location]
        with pytest.raises(UpstreamError) as exc_info:
            verify_token_with_upstream(tok_secret)
        assert exc_info.value.exit_code == EXIT_UPSTREAM_ERROR
        assert exc_info.value.stage == "auth_load"
        assert exc_info.value.endpoint_template == "axxt:semester-list"
        assert exc_info.value.http_status == 302
        assert exc_info.value.exception_type == "CrossOriginRedirectError"
        assert len(seen_urls) == 1
        payload, _ = exc_info.value.to_response("rooms free", 1)
        dumped = json.dumps(payload, ensure_ascii=False)
        assert "CANARY_TOKEN_SIG" not in dumped
        assert "evil.example" not in dumped

    # Same-origin HTTPS redirect verifies cleanly
    seen_urls.clear()
    redirect_target[:] = ["https://axxt.nwpu.edu.cn/third-api/v1/learn-space/semester/list?v=2"]
    acct_hash = verify_token_with_upstream(tok_secret)
    assert acct_hash == hash_account_id("2099000001")
    assert len(seen_urls) == 2
    assert seen_urls[1] == "https://axxt.nwpu.edu.cn/third-api/v1/learn-space/semester/list?v=2"


def test_credential_switch_invalidates_degraded_meta_and_recovers_in_same_query(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Account switches invalidate old jwxt_permission_denied meta.json on that same networked query while preserving healthy/offline caches."""
    now = dt_campus(2026, 11, 28, 14, 0)
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "SWITCH_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "SWITCH_B")
    hash_a = hash_account_id("2099000001")
    hash_b = hash_account_id("2099000002")

    weeks_2026 = [
        {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
        {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
    ]

    def _build_b_transport() -> FakeTransport:
        return FakeTransport(
            entry_a_get={
                "idle-classroom:building/{campus}": lambda path, _p: {
                    "success": True,
                    "code": 200,
                    "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else ["教学西楼D座"],
                },
                "idle-classroom:week/{campus}": {"success": True, "code": 200, "data": list(weeks_2026)},
            },
            entry_a_batch={
                "教学西楼D座": {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {"countMap": {"6": [{"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True}]}},
                    },
                }
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
                "jwxt:get-buildings": lambda _p, params: (
                    [{"id": 125, "nameZh": "诚字楼"}]
                    if (params or {}).get("campusId") == 2
                    else [{"id": 133, "nameZh": "教学西楼D座"}]
                ),
                "jwxt:get-rooms": lambda _p, params: (
                    [{"nameZh": "诚字楼101", "seatsForLesson": 90, "enabled": True, "virtual": False, "experiment": False}]
                    if (params or {}).get("buildingId") == 125
                    else [{"nameZh": "教西D301", "seatsForLesson": 180, "enabled": True, "virtual": False, "experiment": False}]
                ),
            },
        )

    transport_creations: list[str] = []
    active_transport_holder: list[FakeTransport] = []

    def _fake_browser_session_ctor(_paths: AppPaths, auth_ctx: AuthContext, **_kw: Any) -> FakeTransport:
        transport_creations.append(str(auth_ctx.account_hash))
        t = _build_b_transport()
        active_transport_holder.append(t)
        return t

    # Patch BrowserSession in cli so REAL _make_lazy_transport_factory -> REAL resolve_auth runs in normal order
    monkeypatch.setattr(cli_mod, "BrowserSession", _fake_browser_session_ctor)

    def _seed_account_a_degraded() -> None:
        if isolated_paths.rooms_file.exists():
            isolated_paths.rooms_file.unlink()
        atomic_write_json(
            isolated_paths.meta_file,
            make_sample_meta(
                changan_rooms_by_building={},
                jwxt_available=False,
                schedule_verified=False,
                jwxt_permission_denied=True,
            ),
        )
        commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_a,
            token=tok_a,
            credential_backend=FakeCredentialBackend(),
        )
        # Re-write degraded meta.json AFTER account A logged in (simulating A's own degraded sync!)
        atomic_write_json(
            isolated_paths.meta_file,
            make_sample_meta(
                changan_rooms_by_building={},
                jwxt_available=False,
                schedule_verified=False,
                jwxt_permission_denied=True,
            ),
        )

    # Pure public cache hit stays offline even when env token points to B
    _seed_account_a_degraded()
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼D座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-28T13:55:00+08:00",
            "source": "idle-classroom",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T13:55:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西D-301", "isIdle": True, "unitList": ["7", "8"]}],
                }
            },
        },
    )
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", tok_b)
    rc_cached = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        auth_verifier=lambda _t: hash_b,
        now_dt=now,
    )
    assert rc_cached == EXIT_OK
    cached_doc = json.loads(capsys.readouterr().out)
    assert cached_doc["from_cache"] is True
    assert len(transport_creations) == 0

    # Env token switch A -> B recovers verified archive on the same query
    _seed_account_a_degraded()
    transport_creations.clear()
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", tok_b)
    rc_env = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        auth_verifier=lambda _t: hash_b,
        now_dt=now,
    )
    assert rc_env == EXIT_OK
    env_doc = json.loads(capsys.readouterr().out)
    assert transport_creations == [hash_b]
    assert env_doc["data"]["schedule_verified"] is True
    assert env_doc["data"]["metadata_degraded"] is False
    assert env_doc["data"]["rooms"][0]["seats_for_lesson"] == 180
    meta_after_env = load_meta(isolated_paths)
    assert meta_after_env is not None
    assert meta_after_env["campuses"]["changan"]["jwxt_permission_denied"] is False
    assert meta_after_env["campuses"]["changan"]["rooms_by_building"]["教学西楼D座"][0]["seatsForLesson"] == 180

    # Keyring switch A -> B recovers verified archive on the same query
    monkeypatch.delenv("NWPU_CAMPUS_IDTOKEN", raising=False)
    _seed_account_a_degraded()
    transport_creations.clear()
    rc_kr = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=FakeCredentialBackend(initial_token=tok_b),
        now_dt=now,
    )
    assert rc_kr == EXIT_OK
    kr_doc = json.loads(capsys.readouterr().out)
    assert transport_creations == [hash_b]
    assert kr_doc["data"]["schedule_verified"] is True
    assert kr_doc["data"]["metadata_degraded"] is False
    assert kr_doc["data"]["rooms"][0]["seats_for_lesson"] == 180

    # Post-logout env bind to B clears stale degraded meta on the same query
    _seed_account_a_degraded()
    perform_logout(isolated_paths, credential_backend=FakeCredentialBackend(initial_token=tok_a))
    transport_creations.clear()
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", tok_b)
    rc_post_logout = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        auth_verifier=lambda _t: hash_b,
        now_dt=now,
    )
    assert rc_post_logout == EXIT_OK
    pl_doc = json.loads(capsys.readouterr().out)
    assert pl_doc["data"]["schedule_verified"] is True
    assert pl_doc["data"]["rooms"][0]["seats_for_lesson"] == 180

    # Same account keeps degraded meta; healthy meta is preserved on switch
    monkeypatch.delenv("NWPU_CAMPUS_IDTOKEN", raising=False)
    _seed_account_a_degraded()
    active_transport_holder.clear()
    rc_same_a = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=FakeCredentialBackend(initial_token=tok_a),
        now_dt=now,
    )
    assert rc_same_a == EXIT_OK
    _ = capsys.readouterr()
    assert not any(c[0] == "entry_b_get" for c in active_transport_holder[-1].calls)

    # Healthy verified meta.json is preserved when switching A -> B (0 redundant Entry B resync)
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-301", seats=220)]}
        ),
    )
    if isolated_paths.rooms_file.exists():
        isolated_paths.rooms_file.unlink()
    active_transport_holder.clear()
    rc_healthy_switch = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=FakeCredentialBackend(initial_token=tok_b),
        now_dt=now,
    )
    assert rc_healthy_switch == EXIT_OK
    healthy_doc = json.loads(capsys.readouterr().out)
    assert healthy_doc["data"]["rooms"][0]["seats_for_lesson"] == 220
    assert not any(c[0] == "entry_b_get" for c in active_transport_holder[-1].calls)


def test_first_login_onboarding_prompts_campus_and_optional_buildings(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """First CLI login asks default campus + optional frequent buildings; direct perform_login does not touch config.json."""
    import builtins
    import sys

    import nwpu_campus.cli as cli_mod

    tok = make_fake_jwt("2099000001", FUTURE_EXP, "ONBOARD")
    monkeypatch.setattr(auth_mod, "request_idtoken_via_password", lambda _u, _p, _sms, debug=None: tok)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda _p="": "Pass!123")

    # Direct perform_login(qr=True) without qr_login_fn fails fast with ValueError; password login does not create config.json
    with pytest.raises(ValueError, match="qr_login_fn"):
        perform_login(isolated_paths, qr=True, credential_backend=FakeCredentialBackend())
    direct_res, _ = perform_login(
        isolated_paths,
        credential_backend=FakeCredentialBackend(),
        input_fn=lambda _p="": "2099000001",
        getpass_fn=lambda _p="": "Pass!123",
        token_fetcher=lambda _u, _p, _sms: tok,
    )
    _ = capsys.readouterr()
    assert direct_res["logged_in"] is True
    assert "default_campus" not in direct_res
    assert not isolated_paths.config_file.exists()

    # Non-TTY CLI login writes default config without prompting
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(builtins, "input", lambda _p="": "2099000001")
    rc_nontty = run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_nontty == EXIT_OK
    out_nontty = json.loads(capsys.readouterr().out)
    assert out_nontty["data"]["default_campus"] == "changan"
    assert out_nontty["data"]["default_buildings"] == []
    assert isolated_paths.config_file.exists()
    isolated_paths.config_file.unlink()

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    # Changan + explicit frequent buildings
    inputs_1 = iter(["2099000001", "1", "教西D,教东B"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_1))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    cap1 = capsys.readouterr()
    res1 = json.loads(cap1.out)
    assert "教学东楼A座" in cap1.err and "教学西楼D座" in cap1.err
    assert res1["data"]["logged_in"] is True
    assert res1["data"]["default_campus"] == "changan"
    assert res1["data"]["default_buildings"] == ["教学西楼D座", "教学东楼B座"]
    assert res1["warnings"] == []

    # Re-login when config.json exists skips onboarding and preserves settings
    inputs_re = iter(["2099000001"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_re))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    res_re = json.loads(capsys.readouterr().out)
    assert "default_campus" not in res_re["data"]
    saved_cfg = json.loads(isolated_paths.config_file.read_text(encoding="utf-8"))
    assert saved_cfg["default_buildings"] == ["教学西楼D座", "教学东楼B座"]

    # Youyi + Enter skips buildings (saves default_buildings=[])
    isolated_paths.config_file.unlink()
    inputs_2 = iter(["2099000001", "2", ""])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_2))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    cap2 = capsys.readouterr()
    res2 = json.loads(cap2.out)
    assert "诚字楼" in cap2.err and "研究生西馆" in cap2.err
    assert res2["data"]["default_campus"] == "youyi"
    assert res2["data"]["default_buildings"] == []
    assert res2["warnings"] == []

    # Extra building from synced meta.json appears in prompt and is accepted
    isolated_paths.config_file.unlink()
    meta_extra = make_sample_meta()
    meta_extra["campuses"]["changan"]["buildings"] = ["教学西楼D座", "翱翔新建楼"]
    meta_extra["campuses"]["changan"]["jwxt_building_ids"] = {"教学西楼D座": 133, "翱翔新建楼": 999}
    atomic_write_json(isolated_paths.meta_file, meta_extra)
    inputs_extra = iter(["2099000001", "1", "翱翔新建楼"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_extra))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    cap_extra = capsys.readouterr()
    res_extra = json.loads(cap_extra.out)
    assert "翱翔新建楼" in cap_extra.err
    assert res_extra["data"]["default_buildings"] == ["翱翔新建楼"]
    assert res_extra["warnings"] == []

    # Invalid building typo warns without failing login
    isolated_paths.config_file.unlink()
    inputs_3 = iter(["2099000001", "1", "火星教学楼"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_3))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    res3 = json.loads(capsys.readouterr().out)
    assert res3["data"]["logged_in"] is True
    assert res3["data"]["default_campus"] == "changan"
    assert res3["data"]["default_buildings"] == []
    assert any("config set --buildings" in w for w in res3["warnings"])

    # CLI `auth login --qr`: failure leaves config.json uncreated; success injects qr callback, commits QR state & runs onboarding
    isolated_paths.config_file.unlink()
    monkeypatch.setattr(
        cli_mod,
        "interactive_qr_login_unlocked",
        lambda _paths: (_ for _ in ()).throw(AuthRequiredError("扫码超时。", stage="auth_load")),
    )
    rc_qr_fail = run_cli(["auth", "login", "--qr"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_qr_fail == EXIT_AUTH
    _ = capsys.readouterr()
    assert not isolated_paths.config_file.exists()

    qr_calls: list[AppPaths] = []

    def _fake_qr(p: AppPaths) -> str:
        qr_calls.append(p)
        return hash_account_id("2099000099")

    monkeypatch.setattr(cli_mod, "interactive_qr_login_unlocked", _fake_qr)
    inputs_qr = iter(["2", "诚字楼"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_qr))
    rc_qr_ok = run_cli(["auth", "login", "--qr"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_qr_ok == EXIT_OK
    out_qr = json.loads(capsys.readouterr().out)
    assert qr_calls == [isolated_paths]
    assert out_qr["data"]["mode"] == "qr"
    assert out_qr["data"]["default_campus"] == "youyi"
    assert out_qr["data"]["default_buildings"] == ["诚字楼"]
    st_qr, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_qr["auth_mode"] == "qr" and st_qr["qr_account_hash"] == hash_account_id("2099000099")


def test_rooms_query_before_login_preserves_first_login_onboarding(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unauthenticated `rooms free --now` in an empty dir must not create config.json before first-login onboarding."""
    import builtins
    import sys

    assert not isolated_paths.config_file.exists()

    # Unauthenticated query fails exit 10 without creating config.json
    rc = run_cli(
        ["rooms", "free", "--now"],
        paths=isolated_paths,
        credential_backend=FakeCredentialBackend(),
        now_dt=dt_campus(2026, 11, 28, 14, 10),
    )
    assert rc == EXIT_AUTH
    out = json.loads(capsys.readouterr().out)
    assert out["error_code"] == "AUTH_REQUIRED"
    assert not isolated_paths.config_file.exists()

    # Subsequent first-time CLI login still runs onboarding
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "ONBOARD_SIG")
    monkeypatch.setattr(auth_mod, "request_idtoken_via_password", lambda _u, _p, _sms, debug=None: tok)
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda _p="": "Pass!123")
    inputs_first = iter(["2099000001", "2", "诚字楼"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_first))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    cap_first = capsys.readouterr()
    res_first = json.loads(cap_first.out)
    assert "首次登录" in cap_first.err
    assert "诚字楼" in cap_first.err
    assert res_first["data"]["default_campus"] == "youyi"
    assert res_first["data"]["default_buildings"] == ["诚字楼"]
    assert res_first["warnings"] == []
    assert isolated_paths.config_file.exists()

    # Explicit `config set` prevents re-prompting on subsequent `auth login`
    isolated_paths.config_file.unlink()
    rc_cfg = run_cli(["config", "set", "--campus", "友谊", "--buildings", "诚字楼"], paths=isolated_paths)
    assert rc_cfg == EXIT_OK
    _ = capsys.readouterr()

    inputs_after_cfg = iter(["2099000001"])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(inputs_after_cfg))
    assert run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    cap_after = capsys.readouterr()
    res_after_cfg = json.loads(cap_after.out)
    assert "首次登录" not in cap_after.err
    assert "default_campus" not in res_after_cfg["data"]
    saved = json.loads(isolated_paths.config_file.read_text(encoding="utf-8"))
    assert saved["default_campus"] == "youyi"
    assert saved["default_buildings"] == ["诚字楼"]


def test_jwt_strict_format_exp_overflow_and_keychain_injection_guard(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject non-base64url JWT chars (security -i injection guard) and extreme exp values (exit 10, not 1)."""
    import base64
    from nwpu_campus.auth import MacOSSecurityBackend

    # Signature with quotes/newline rejected by parser and MacOSSecurityBackend
    injected_tok = make_fake_jwt("2099000001", FUTURE_EXP, 'SIG"\ndelete-generic-password -s foo')
    assert parse_jwt_claims(injected_tok) is None

    subproc_calls: list[Any] = []
    monkeypatch.setattr(auth_mod.subprocess, "run", lambda *a, **k: subproc_calls.append((a, k)))
    with pytest.raises(AuthRequiredError):
        MacOSSecurityBackend().set_token(injected_tok)
    assert subproc_calls == []

    # Extreme / non-finite exp returns None instead of OverflowError/ValueError
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    for raw_payload in (
        '{"sub":"2099000001","exp":1e20}',
        '{"sub":"2099000001","exp":-1e20}',
        '{"sub":"2099000001","exp":Infinity}',
        '{"sub":"2099000001","exp":NaN}',
    ):
        pl = base64.urlsafe_b64encode(raw_payload.encode()).decode().rstrip("=")
        bad_tok = f"{header}.{pl}.SIG"
        assert parse_jwt_claims(bad_tok) is None

    # CLI with overflowing exp exits 10 AUTH_REQUIRED (not exit 1)
    overflow_pl = base64.urlsafe_b64encode(b'{"sub":"2099000001","exp":1e20}').decode().rstrip("=")
    overflow_tok = f"{header}.{overflow_pl}.SIG"
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", overflow_tok)
    rc = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=FakeCredentialBackend(),
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc == EXIT_AUTH
    out = json.loads(capsys.readouterr().out)
    assert out["error_code"] == "AUTH_REQUIRED"


def test_auth_login_non_interactive_eof_returns_exit_10_without_polluting_recent_errors(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Running interactive `auth login` in a non-TTY subprocess returns exit 10 AUTH_REQUIRED (not exit 1)."""
    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))
    rc = run_cli(["auth", "login"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc == EXIT_AUTH
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error_code"] == "AUTH_REQUIRED"
    assert "终端" in out["hint"]
    state, _ = load_sync_state(isolated_paths, allow_write=False)
    assert state["recent_errors"] == []


def test_expired_or_malformed_env_token_does_not_touch_disk(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expired or malformed NWPU_CAMPUS_IDTOKEN exits 10 AUTH_REQUIRED and writes zero files to data_dir."""
    expired_tok = make_fake_jwt("2099000001", 1700000000, "EXPIRED_SIG")
    for bad_tok in (expired_tok, "not-a-valid-jwt"):
        monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", bad_tok)
        rc = run_cli(
            ["rooms", "free", "--units", "1-2", "--date", "2026-11-28"],
            paths=isolated_paths,
            credential_backend=FakeCredentialBackend(),
            now_dt=dt_campus(2026, 11, 28, 14, 0),
        )
        assert rc == EXIT_AUTH
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert out["error_code"] == "AUTH_REQUIRED"
        data_files = list(isolated_paths.data_dir.rglob("*")) if isolated_paths.data_dir.exists() else []
        assert data_files == []


def test_auth_login_http_requests_block_cross_origin_and_downgrade_redirects(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth/MFA requests reject non-allowlisted hosts, cross-origin redirects, and HTTP downgrades without altering local login state."""
    seen_urls: list[str] = []
    redirect_target: list[str] = []
    forged_tok = make_fake_jwt("2099000999", FUTURE_EXP, "FORGED_SIG")

    def _make_resp(url: str, status: int, *, location: str | None = None, body: bytes = b"") -> Any:
        hdrs = email.message.Message()
        if location is not None:
            hdrs["Location"] = location
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=status)
        resp.msg = "Found" if status == 302 else "OK"  # type: ignore[attr-defined]
        return resp

    def _fake_https_open(self: Any, req: urllib.request.Request) -> Any:
        seen_urls.append(req.full_url)
        if "/mfa/detect" in req.full_url:
            return _make_resp(req.full_url, 200, body=json.dumps({"code": 0, "data": {"state": "S1", "need": False}}).encode("utf-8"))
        if redirect_target and len(seen_urls) == 1:
            return _make_resp(req.full_url, 302, location=redirect_target[0])
        if (
            redirect_target
            and "/password/passwordLogin" in req.full_url
            and urllib.parse.urlsplit(req.full_url).hostname == "token.nwpu.edu.cn"
        ):
            return _make_resp(req.full_url, 302, location=redirect_target[0])
        return _make_resp(
            req.full_url,
            200,
            body=json.dumps({"code": 0, "data": {"idToken": forged_tok}}).encode("utf-8"),
        )

    def _fake_http_open(self: Any, req: urllib.request.Request) -> Any:
        seen_urls.append(req.full_url)
        raise AssertionError(f"HTTP hop must never be sent: {req.full_url}")

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", _fake_https_open)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", _fake_http_open)

    # Disallowed initial host is rejected immediately before any network call
    with pytest.raises(UpstreamError) as exc_init:
        auth_mod._http_get_json("https://other.example/cas/mfa/initByType/securephone", "uis:mfa-init")
    assert exc_init.value.exit_code == EXIT_UPSTREAM_ERROR
    assert exc_init.value.http_status is None
    assert exc_init.value.exception_type == "CrossOriginRedirectError"
    assert "认证响应来源" in exc_init.value.message
    assert "长效令牌" not in exc_init.value.message
    assert seen_urls == []

    # Query-string passwordLogin POST rejects cross-origin & HTTP-downgrade redirects
    for bad_loc in (
        "https://other.example/password/passwordLogin",
        "http://token.nwpu.edu.cn/password/passwordLogin",
    ):
        seen_urls.clear()
        redirect_target[:] = [bad_loc]
        with pytest.raises(UpstreamError) as exc_post:
            auth_mod._http_post_query(
                "https://token.nwpu.edu.cn/password/passwordLogin",
                {"username": "2099000001", "password": "Pass!123", "appId": "com.lantu.MobileCampus.nwpu"},
                "token:password-login",
            )
        assert exc_post.value.exit_code == EXIT_UPSTREAM_ERROR
        assert exc_post.value.http_status == 302
        assert exc_post.value.exception_type == "CrossOriginRedirectError"
        assert "认证响应来源" in exc_post.value.message
        assert "长效令牌" not in exc_post.value.message
        assert len(seen_urls) == 1
        dumped = json.dumps(exc_post.value.to_response("auth login", 1)[0], ensure_ascii=False)
        assert "other.example" not in dumped

    # GET JSON helper rejects cross-origin redirect on uis.nwpu.edu.cn
    seen_urls.clear()
    redirect_target[:] = ["https://other.example/mfa"]
    with pytest.raises(UpstreamError) as exc_get:
        auth_mod._http_get_json(
            "https://uis.nwpu.edu.cn/cas/mfa/initByType/securephone?state=S1",
            "uis:mfa-init",
        )
    assert exc_get.value.http_status == 302
    assert exc_get.value.exception_type == "CrossOriginRedirectError"
    assert len(seen_urls) == 1

    # Same-origin HTTPS redirect on allowed auth host succeeds
    seen_urls.clear()
    redirect_target[:] = ["https://uis.nwpu.edu.cn/cas/mfa/initByType/securephone?v=2"]
    res = auth_mod._http_get_json("https://uis.nwpu.edu.cn/cas/mfa/initByType/securephone", "uis:mfa-init")
    assert res == {"code": 0, "data": {"idToken": forged_tok}}
    assert len(seen_urls) == 2

    # End-to-end perform_login: redirect on passwordLogin aborts before commit_account_switch; local state stays intact
    orig_tok = make_fake_jwt("2099000001", FUTURE_EXP, "ORIG_SIG")
    orig_hash = hash_account_id("2099000001")
    backend = FakeCredentialBackend(initial_token=orig_tok)
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=orig_hash,
        token=orig_tok,
        credential_backend=backend,
        clear_profile=False,
    )
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("orig-cookie", encoding="utf-8")
    atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": orig_hash, "trips": []})
    state_before = isolated_paths.sync_state_file.read_bytes()

    for bad_loc in (
        "http://token.nwpu.edu.cn/password/passwordLogin",
        "https://other.example/password/passwordLogin",
    ):
        seen_urls.clear()
        redirect_target[:] = [bad_loc]
        with pytest.raises(UpstreamError) as exc_login:
            perform_login(
                isolated_paths,
                credential_backend=backend,
                input_fn=lambda _p="": "2099000001",
                getpass_fn=lambda _p="": "Pass!123",
            )
        assert exc_login.value.exception_type == "CrossOriginRedirectError"
        assert exc_login.value.http_status == 302
        assert backend.get_token() == orig_tok
        assert isolated_paths.sync_state_file.read_bytes() == state_before
        assert isolated_paths.bus_file.exists()
        assert (isolated_paths.chrome_profile_dir / "Cookies").exists()


def test_corrupt_sync_state_warnings_honesty_and_rooms_propagation(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Read-only status never claims cache deletion; corrupt reset differs from logout; rooms propagates auth warnings."""
    import nwpu_campus.cli as cli_mod
    from tests.conftest import FakeTransport, dt_campus, make_changan_layout, make_raw_b_room, make_sample_meta, make_youyi_summer_layout

    isolated_paths.data_dir.mkdir(parents=True, exist_ok=True)
    corrupt_bytes = b"{broken json"
    isolated_paths.sync_state_file.write_bytes(corrupt_bytes)
    bus_bytes = json.dumps({"schema_version": SCHEMA_VERSION, "account_hash": "acc1", "trips": []}).encode("utf-8")
    isolated_paths.bus_file.write_bytes(bus_bytes)

    # Read-only status detects corruption without modifying disk or claiming deletion
    rc_st = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_st == EXIT_OK
    st_out = json.loads(capsys.readouterr().out)
    assert any("损坏或无法解析" in w and "只读" in w and "已清空" not in w for w in st_out["warnings"])
    assert isolated_paths.sync_state_file.read_bytes() == corrupt_bytes
    assert isolated_paths.bus_file.read_bytes() == bus_bytes

    # Read-only status on unmigratable future schema preserves migration context and leaves files untouched
    future_bytes = json.dumps({"schema_version": 999, "logged_out": False}).encode("utf-8")
    isolated_paths.sync_state_file.write_bytes(future_bytes)
    rc_st2 = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_st2 == EXIT_OK
    st_out2 = json.loads(capsys.readouterr().out)
    assert any("无法安全迁移" in w and "只读" in w and "已清空" not in w for w in st_out2["warnings"])
    assert isolated_paths.sync_state_file.read_bytes() == future_bytes
    assert isolated_paths.bus_file.read_bytes() == bus_bytes

    # Without env token: corrupt vs unmigratable vs valid legacy logged_out are cleanly distinguished
    isolated_paths.sync_state_file.write_bytes(corrupt_bytes)
    with pytest.raises(AuthRequiredError) as exc_corrupt:
        resolve_auth(isolated_paths, credential_backend=FakeCredentialBackend(), env={})
    assert "损坏或无法解析" in exc_corrupt.value.message
    assert "已退出登录" not in exc_corrupt.value.message

    isolated_paths.sync_state_file.write_bytes(future_bytes)
    with pytest.raises(AuthRequiredError) as exc_unmig:
        resolve_auth(isolated_paths, credential_backend=FakeCredentialBackend(), env={})
    assert "无法安全迁移" in exc_unmig.value.message

    atomic_write_json(isolated_paths.sync_state_file, {"schema_version": 0, "logged_out": True})
    with pytest.raises(AuthRequiredError) as exc_legacy:
        resolve_auth(isolated_paths, credential_backend=FakeCredentialBackend(), env={})
    assert "已退出登录" in exc_legacy.value.message

    # Env token + corrupt sync_state + default rooms factory propagates fail-closed warning across sync-meta/free/detail
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "ROOMS_WARN")
    acc_hash = hash_account_id("2099000001")
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", tok)
    weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        ],
    }

    def _fake_browser_session(*_a: Any, **_k: Any) -> FakeTransport:
        return FakeTransport(
            entry_a_get={
                "idle-classroom:building/{campus}": lambda p, _pr: {
                    "success": True,
                    "code": 200,
                    "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学西楼D座"],
                },
                "idle-classroom:week/{campus}": weeks_payload,
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": lambda _p, pr: (
                    make_youyi_summer_layout("2026-08-31") if (pr or {}).get("campusId") == 2 else make_changan_layout("2026-08-31")
                ),
                "jwxt:get-buildings": lambda _p, pr: (
                    [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 133, "nameZh": "教学西楼D座"}]
                ),
                "jwxt:get-rooms": lambda _p, _pr: [make_raw_b_room("教西D-101", seats=120)],
            },
            entry_a_batch={
                "教学西楼D座": {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {"countMap": {"6": [{"classroomName": "教西D-101", "unitList": ["7", "8"], "isIdle": True}]}},
                    },
                }
            },
        )

    monkeypatch.setattr(cli_mod, "BrowserSession", _fake_browser_session)
    now = dt_campus(2026, 11, 28, 10, 0)

    for argv in (
        ["rooms", "sync-meta"],
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28", "--fresh"],
        ["rooms", "detail", "--campus", "长安", "--room", "教西D101", "--date", "2026-11-28", "--fresh"],
    ):
        if argv[1] != "sync-meta":
            atomic_write_json(
                isolated_paths.meta_file,
                make_sample_meta(changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-101", seats=120)]}),
            )
            isolated_paths.rooms_file.unlink(missing_ok=True)
        isolated_paths.sync_state_file.write_bytes(corrupt_bytes)
        rc = run_cli(
            argv,
            paths=isolated_paths,
            credential_backend=FakeCredentialBackend(),
            auth_verifier=lambda _t: acc_hash,
            now_dt=now,
        )
        assert rc == EXIT_OK
        out = json.loads(capsys.readouterr().out)
        assert any("fail-closed" in w and "重置认证状态" in w and "已清空" not in w for w in out["warnings"]), argv
        assert not any("重新登录" in w for w in out["warnings"]), argv
        recovered_st, _ = load_sync_state(isolated_paths, allow_write=False)
        assert recovered_st["logged_out"] is False and recovered_st["active_account_hash"] == acc_hash


def test_http_get_json_diagnostics_and_macos_keychain_lock_consistency(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """_http_get_json shares _execute_json_request diagnostics; MacOSSecurityBackend checks lock consistently after rc 44."""
    from nwpu_campus.errors import DebugLogger

    # Non-dict JSON on MFA init reports actual_type and expected_keys=["gid"]
    monkeypatch.setattr(
        auth_mod,
        "_open_auth_request",
        lambda req, *, endpoint_template, timeout=15.0: _FakeHTTPResponse('["not-a-dict"]', status=200),
    )
    with pytest.raises(UpstreamError) as exc_list:
        auth_mod._http_get_json(
            "https://token.nwpu.edu.cn/mfa/initByType/securephone?state=S1",
            "token:mfa-init",
            expected_keys=("gid",),
        )
    assert exc_list.value.stage == "schema_parse"
    assert exc_list.value.schema_diff is not None
    assert exc_list.value.schema_diff["actual_type"] == "list"
    assert exc_list.value.schema_diff["missing_keys"] == ["gid"]

    # HTTPError on _http_get_json emits debug event and keeps neutral hint
    def _raise_http(req: Any, *, endpoint_template: str, timeout: float = 15.0) -> Any:
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", hdrs=email.message.Message(), fp=io.BytesIO(b"err"))

    monkeypatch.setattr(auth_mod, "_open_auth_request", _raise_http)
    dbg = DebugLogger(enabled=True, command="auth login")
    with pytest.raises(UpstreamError) as exc_http:
        auth_mod._http_get_json(
            "https://token.nwpu.edu.cn/mfa/initByType/securephone?state=S1",
            "token:mfa-init",
            debug=dbg,
            expected_keys=("gid",),
        )
    assert exc_http.value.http_status == 502
    assert "学号/密码" not in (exc_http.value.hint or "")
    debug_err = capsys.readouterr().err
    assert '"endpoint_template":"token:mfa-init"' in debug_err and '"http_status":502' in debug_err

    # MacOSSecurityBackend: set_token & delete_token treat "user interaction is not allowed" as locked; rc 44 wins over locked stderr
    backend = auth_mod.MacOSSecurityBackend()
    monkeypatch.setattr(
        auth_mod.subprocess,
        "run",
        lambda *_a, **_k: auth_mod.subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="User interaction is not allowed."
        ),
    )
    with pytest.raises(AuthRequiredError) as exc_set:
        backend.set_token("header.payload.sig")
    assert "钥匙串" in (exc_set.value.hint or "") or "解锁" in (exc_set.value.hint or "")
    with pytest.raises(AuthRequiredError) as exc_del:
        backend.delete_token()
    assert "钥匙串" in (exc_del.value.hint or "") or "解锁" in (exc_del.value.hint or "")

    monkeypatch.setattr(
        auth_mod.subprocess,
        "run",
        lambda *_a, **_k: auth_mod.subprocess.CompletedProcess(
            args=[], returncode=44, stdout="", stderr="locked item not found"
        ),
    )
    assert backend.get_token() is None
    backend.delete_token()

