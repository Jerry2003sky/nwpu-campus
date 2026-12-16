"""Generic Chrome/Edge CDP base: browser discovery, profile lock/self-heal, Ruishu 6 in-page fetch, and site session facade."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nwpu_campus.auth import AuthContext, hash_account_id
from nwpu_campus.errors import (
    AppError,
    AuthRequiredError,
    DebugLogger,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths, FileLock, directory_size_bytes, ensure_dir, reap_orphan_chrome
from nwpu_campus.sites import (
    ENTRY_A_CAS_REDIRECT,
    HqBusSite,
    IdleClassroomSite,
    JwxtSite,
    classify_page,
    is_entry_a_ui_url,
)
from nwpu_campus.store import (
    SCHEMA_VERSION,
    atomic_write_json,
    check_commit_session_guard_unlocked,
    clear_auth_identity_state,
    clear_chrome_profile_unlocked,
    clear_private_caches_unlocked,
    read_sync_state_unlocked,
)

DISK_CACHE_LIMIT_BYTES = 52_428_800  # 50 MB

__all__ = [
    "BrowserSession",
    "DISK_CACHE_LIMIT_BYTES",
    "desktop_user_agent",
    "find_browser_executable",
    "interactive_qr_login",
    "interactive_qr_login_unlocked",
    "prepare_profile_before_launch",
    "reset_browser_profile",
]


def find_browser_executable(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path | None:
    """Auto-discover installed Chrome / Edge / Chromium without `playwright install chromium`."""
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform

    override = (environ.get("NWPU_CAMPUS_BROWSER") or "").strip()
    if override:
        p = Path(os.path.expanduser(override))
        if p.is_file():
            return p
        return None

    candidates: list[Path] = []
    if plat == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            ]
        )
    elif plat.startswith("win"):
        for base_env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = environ.get(base_env)
            if not base:
                continue
            b = Path(base)
            candidates.extend(
                [
                    b / "Google" / "Chrome" / "Application" / "chrome.exe",
                    b / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    b / "Chromium" / "Application" / "chrome.exe",
                    b / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                ]
            )
        for exe in ("chrome", "msedge", "chromium"):
            found = shutil.which(exe)
            if found:
                candidates.append(Path(found))
    else:
        for exe in ("google-chrome", "google-chrome-stable", "microsoft-edge", "chromium", "chromium-browser", "brave-browser"):
            found = shutil.which(exe)
            if found:
                candidates.append(Path(found))

    for path in candidates:
        if path.is_file():
            return path
    return None


def desktop_user_agent(platform: str | None = None) -> str:
    """Return a clean desktop Chrome User-Agent (no HeadlessChrome token to avoid Ruishu 6 HTTP 400)."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    if plat.startswith("win"):
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_cdp(port: int, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    # Bypass system HTTP(S) proxies so local loopback CDP probing never routes externally.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    ws = data.get("webSocketDebuggerUrl")
                    if isinstance(ws, str) and ws:
                        return f"http://127.0.0.1:{port}"
        except Exception:
            pass
        time.sleep(0.15)
    raise UpstreamError(
        "本地浏览器调试端口启动超时。",
        hint="请确认 Chrome/Edge 可正常启动，或运行 nwpu-campus system reset-browser 后重试。",
        stage="browser_launch",
        exception_type="TimeoutError",
    )


def prepare_profile_before_launch(
    paths: AppPaths,
    auth_ctx: AuthContext,
    *,
    max_profile_mb: int = 200,
) -> list[str]:
    """Enforce session guard, profile ownership, and size guard before launching Chrome (caller holds browser.lock)."""
    warnings: list[str] = []
    paths.check_writable_cache_dir()
    ensure_dir(paths.cache_dir, secure=True)

    with FileLock(paths.store_lock_file, secure_parent=True):
        # Guard session before touching profile so a concurrent QR login isn't wiped.
        check_commit_session_guard_unlocked(paths, auth_ctx.account_hash, auth_ctx.session_id)
        state = read_sync_state_unlocked(paths)
        profile_owner = state.get("profile_account_hash")
        profile_exists = paths.chrome_profile_dir.exists() or paths.chrome_profile_dir.is_symlink()
        if auth_ctx.mode == "token":
            need_clear = profile_owner != auth_ctx.account_hash and profile_exists
            need_reset_owner = profile_owner is not None and profile_owner != auth_ctx.account_hash
        else:
            need_clear = profile_owner is not None and profile_owner != auth_ctx.account_hash and profile_exists
            need_reset_owner = profile_owner is not None and profile_owner != auth_ctx.account_hash

        if need_clear:
            reap_orphan_chrome(paths.chrome_profile_dir)
        if need_reset_owner:
            # Clear stale owner before rmtree so partial deletion never leaves an old owner trusted.
            state["profile_account_hash"] = None
            atomic_write_json(paths.sync_state_file, state)
        if need_clear:
            clear_chrome_profile_unlocked(paths)

    size_bytes = directory_size_bytes(paths.chrome_profile_dir)
    limit_bytes = max_profile_mb * 1024 * 1024
    if size_bytes > limit_bytes:
        if auth_ctx.mode == "qr":
            warnings.append(
                f"纯扫码模式下浏览器目录已超过 {max_profile_mb} MB，未自动删除以保留扫码会话；如磁盘紧张请手动运行 nwpu-campus system reset-browser 并重新扫码。"
            )
        else:
            reap_orphan_chrome(paths.chrome_profile_dir)
            with FileLock(paths.store_lock_file, secure_parent=True):
                check_commit_session_guard_unlocked(paths, auth_ctx.account_hash, auth_ctx.session_id)
                state = read_sync_state_unlocked(paths)
                if state.get("profile_account_hash") is not None:
                    state["profile_account_hash"] = None
                    atomic_write_json(paths.sync_state_file, state)
            clear_chrome_profile_unlocked(paths)
            warnings.append(f"浏览器运行目录超过 {max_profile_mb} MB，已自动清空并由 30 天 idToken 无感重建。")

    ensure_dir(paths.chrome_profile_dir, secure=True)
    return warnings


def reset_browser_profile(paths: AppPaths) -> list[str]:
    """Safely wipe chrome-profile/ under browser.lock + store.lock (invalidates QR session too)."""
    warnings: list[str] = []
    warnings.extend(paths.check_writable_cache_dir())
    warnings.extend(paths.check_writable_data_dir())

    with FileLock(paths.browser_lock_file, secure_parent=True):
        reap_orphan_chrome(paths.chrome_profile_dir)
        try:
            clear_chrome_profile_unlocked(paths)
        except UpstreamError:
            with FileLock(paths.store_lock_file, secure_parent=True):
                state = read_sync_state_unlocked(paths)
                if state.get("auth_mode") != "qr" and state.get("profile_account_hash") is not None:
                    state["profile_account_hash"] = None
                    state["schema_version"] = SCHEMA_VERSION
                    atomic_write_json(paths.sync_state_file, state)
            raise
        with FileLock(paths.store_lock_file, secure_parent=True):
            state = read_sync_state_unlocked(paths)
            state["profile_account_hash"] = None
            if state.get("auth_mode") == "qr":
                clear_auth_identity_state(state, logged_out=True)
                clear_private_caches_unlocked(paths)
                warnings.append("纯扫码模式的浏览器会话已清空，请运行 nwpu-campus auth login --qr 重新扫码登录。")
            state["schema_version"] = SCHEMA_VERSION
            atomic_write_json(paths.sync_state_file, state)
    return warnings


class BrowserSession:
    """Managed external Chrome/Edge CDP base composing NWPU site adapters (idle-classroom, jwxt, hq-bus)."""

    def __init__(
        self,
        paths: AppPaths,
        auth_ctx: AuthContext,
        *,
        headless: bool = True,
        max_profile_mb: int = 200,
        debug: DebugLogger | None = None,
    ) -> None:
        self.paths = paths
        self.auth_ctx = auth_ctx
        self.headless = headless
        self.max_profile_mb = max_profile_mb
        self.debug = debug
        self.warnings: list[str] = []

        self._lock: FileLock | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None

        self.entry_a = IdleClassroomSite(self)
        self.jwxt = JwxtSite(self)
        self.hq_bus = HqBusSite(self)

    @staticmethod
    def _monotonic() -> float:
        return time.monotonic()

    def __enter__(self) -> BrowserSession:
        """Acquire browser.lock and verify active session; defer profile prep and Chrome launch until needed."""
        self.warnings.extend(self.paths.check_writable_cache_dir())
        self._lock = FileLock(self.paths.browser_lock_file, secure_parent=True)
        self._lock.acquire()
        try:
            with FileLock(self.paths.store_lock_file, secure_parent=True):
                check_commit_session_guard_unlocked(self.paths, self.auth_ctx.account_hash, self.auth_ctx.session_id)
        except Exception:
            self.close()
            raise
        return self

    def _ensure_browser_started(self) -> None:
        """Lazily prepare chrome-profile and start headless Chrome/Edge on first actual network call."""
        if self._context is not None:
            return
        exe = find_browser_executable()
        if exe is None:
            raise UpstreamError(
                "未在本机找到可用的 Chrome / Microsoft Edge / Chromium 浏览器。",
                hint="请安装 Chrome 或 Microsoft Edge，或通过环境变量 NWPU_CAMPUS_BROWSER 指定可执行文件路径。",
                stage="browser_launch",
                exception_type="FileNotFoundError",
            )
        reap_orphan_chrome(self.paths.chrome_profile_dir)
        self.warnings.extend(
            prepare_profile_before_launch(self.paths, self.auth_ctx, max_profile_mb=self.max_profile_mb)
        )
        port = _pick_free_port()
        cmd = [
            str(exe),
            f"--user-data-dir={self.paths.chrome_profile_dir}",
            f"--remote-debugging-port={port}",
            "--no-first-run",
            "--no-default-browser-check",
            f"--disk-cache-size={DISK_CACHE_LIMIT_BYTES}",
            "--disable-background-networking",
        ]
        if self.headless:
            cmd.extend(["--headless=new", f"--user-agent={desktop_user_agent()}"])

        if self.debug:
            self.debug.emit("browser_launch")

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp_url = _wait_for_cdp(port, timeout=15.0)

        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(cdp_url)
        self._context = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()

        with FileLock(self.paths.store_lock_file, secure_parent=True):
            state = read_sync_state_unlocked(self.paths)
            if (
                state.get("active_account_hash") == self.auth_ctx.account_hash
                and state.get("session_id") == self.auth_ctx.session_id
            ):
                state["profile_account_hash"] = self.auth_ctx.account_hash
                atomic_write_json(self.paths.sync_state_file, state)

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        self._context = None
        self.entry_a.reset()
        self.jwxt.reset()
        self.hq_bus.reset()

        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass

        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def _new_page(self) -> Any:
        self._ensure_browser_started()
        assert self._context is not None
        page = self._context.new_page()
        page.set_default_timeout(20_000)
        return page

    def _safe_goto(
        self,
        page: Any,
        url: str,
        *,
        endpoint_template: str,
        stage: str = "ruishu_challenge",
        timeout_ms: int = 25_000,
    ) -> str:
        """Navigate swallowing Ruishu 6 initial HTTP 412 ERR_HTTP_RESPONSE_CODE_FAILURE without logging raw URL."""
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            exc_type = type(exc).__name__
            # Ruishu 6 returns HTTP 412 on first visit and triggers JS reload automatically.
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" in str(exc) or "Timeout" in exc_type:
                if self.debug:
                    self.debug.emit(stage, endpoint_template=endpoint_template, http_status=412)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=12_000)
                except Exception:
                    pass
            else:
                if self.debug:
                    self.debug.emit(stage, endpoint_template=endpoint_template, exception_type=exc_type)
                raise UpstreamError(
                    "浏览器访问校方页面失败。",
                    hint="请检查网络连接或稍后重试。",
                    stage=stage,
                    endpoint_template=endpoint_template,
                    exception_type=exc_type,
                ) from None

        try:
            page.wait_for_load_state("networkidle", timeout=8_000)
        except Exception:
            pass
        return self._inspect_page_category(page)

    def _inspect_page_category(self, page: Any) -> str:
        try:
            cur_url = str(page.url or "")
        except Exception:
            cur_url = ""
        try:
            snippet = str(page.evaluate("() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 500) : '')") or "")
        except Exception:
            snippet = ""
        return classify_page(cur_url, snippet)

    def _is_ruishu_challenge_page(self, page: Any) -> bool:
        try:
            return bool(
                page.evaluate(
                    "() => Boolean(document.querySelector('meta[r=\"m\"]') || (document.body && !document.body.innerText.trim() && document.scripts.length > 0))"
                )
            )
        except Exception:
            return True

    def in_page_fetch(
        self,
        page: Any,
        path: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: str | None = None,
        endpoint_template: str,
        error_message: str,
    ) -> tuple[int, str]:
        """Unified same-origin in-page fetch() so Ruishu 6 auto-encrypts params and errors stay sanitized."""
        try:
            res = page.evaluate(
                """async ({path, method, params, headers, body}) => {
                    const url = new URL(path, window.location.origin);
                    if (params) {
                        for (const [k, v] of Object.entries(params)) {
                            if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
                        }
                    }
                    const opts = {method, headers: headers || {}, credentials: 'include'};
                    if (body !== null && body !== undefined) opts.body = body;
                    const resp = await fetch(url.toString(), opts);
                    const text = await resp.text();
                    return {status: resp.status, text};
                }""",
                {
                    "path": path,
                    "method": method,
                    "params": params or {},
                    "headers": headers or {},
                    "body": body,
                },
            )
        except AppError:
            raise
        except Exception as exc:
            exc_type = type(exc).__name__
            if self.debug:
                self.debug.emit(
                    "api_fetch",
                    endpoint_template=endpoint_template,
                    error_code="UPSTREAM_ERROR",
                    exception_type=exc_type,
                    final_page_category="known_target",
                )
            raise UpstreamError(
                error_message,
                hint="请检查校园网络连接后重试。",
                stage="api_fetch",
                endpoint_template=endpoint_template,
                exception_type=exc_type,
                final_page_category="known_target",
            ) from None

        status = int(res.get("status", 0))
        text = str(res.get("text") or "")
        if self.debug:
            self.debug.emit(
                "api_fetch",
                endpoint_template=endpoint_template,
                http_status=status,
                final_page_category="known_target",
            )
        return status, text

    @staticmethod
    def _run_in_page_get_pool(
        page: Any,
        tasks: list[dict[str, Any]],
        *,
        headers: dict[str, str],
        concurrency: int = 6,
    ) -> list[dict[str, Any]]:
        """Run a bounded-concurrency in-page GET worker pool (Ruishu 6 auto-encrypts plain query params)."""
        if not tasks:
            return []
        return page.evaluate(
            """async ({tasks, headers, concurrency}) => {
                const results = new Array(tasks.length);
                let nextIdx = 0;
                async function worker() {
                    while (true) {
                        const idx = nextIdx++;
                        if (idx >= tasks.length) return;
                        const item = tasks[idx];
                        try {
                            const url = new URL(item.path, window.location.origin);
                            if (item.params) {
                                for (const [k, v] of Object.entries(item.params)) {
                                    if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
                                }
                            }
                            const resp = await fetch(url.toString(), {
                                method: 'GET',
                                headers,
                                credentials: 'include'
                            });
                            const text = await resp.text();
                            results[idx] = {key: item.key, status: resp.status, text, error_type: null};
                        } catch (err) {
                            results[idx] = {
                                key: item.key,
                                status: 0,
                                text: '',
                                error_type: (err && err.name) ? String(err.name) : 'FetchError'
                            };
                        }
                    }
                }
                const n = Math.max(1, Math.min(concurrency, tasks.length));
                await Promise.all(Array.from({length: n}, () => worker()));
                return results;
            }""",
            {"tasks": tasks, "headers": headers, "concurrency": concurrency},
        )

    def ensure_entry_a_ready(self, *, force_reauth: bool = False) -> tuple[Any, str]:
        return self.entry_a.ensure_ready(force_reauth=force_reauth)

    def entry_a_get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        endpoint_template: str,
    ) -> Any:
        return self.entry_a.get_json(path, params=params, endpoint_template=endpoint_template)

    def entry_a_fetch_classrooms_concurrent(
        self,
        tasks: list[dict[str, Any]],
        *,
        concurrency: int = 6,
    ) -> dict[str, dict[str, Any]]:
        return self.entry_a.fetch_classrooms_concurrent(tasks, concurrency=concurrency)

    def ensure_entry_b_ready(self) -> tuple[Any, bool, str]:
        return self.jwxt.ensure_room_free_ready()

    def entry_b_get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        endpoint_template: str,
    ) -> Any:
        return self.jwxt.get_json(path, params=params, endpoint_template=endpoint_template)

    def entry_b_get_json_concurrent(
        self,
        tasks: list[dict[str, Any]],
        *,
        endpoint_template: str,
        concurrency: int = 6,
    ) -> dict[str, Any]:
        return self.jwxt.get_json_concurrent(tasks, endpoint_template=endpoint_template, concurrency=concurrency)

    def entry_b_post_json(
        self,
        path: str,
        *,
        payload: dict[str, Any],
        endpoint_template: str,
    ) -> Any:
        return self.jwxt.post_json(path, payload=payload, endpoint_template=endpoint_template)

    def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
        return self.jwxt.fetch_course_table_context()

    def jwxt_fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]:
        return self.jwxt.fetch_course_table_print_data(semester_id, student_id)

    def jwxt_fetch_lesson_search_context(self) -> dict[str, Any]:
        return self.jwxt.fetch_lesson_search_context()

    def jwxt_fetch_lesson_search_page(
        self,
        semester_id: int,
        identify: str,
        *,
        campus_id: int | None = None,
        building_id: int | None = None,
        course_name_like: str | None = None,
        course_code_like: str | None = None,
        section_code_like: str | None = None,
        teacher_name_like: str | None = None,
        page_num: int,
        page_size: int = 50,
    ) -> dict[str, Any]:
        return self.jwxt.fetch_lesson_search_page(
            semester_id,
            identify,
            campus_id=campus_id,
            building_id=building_id,
            course_name_like=course_name_like,
            course_code_like=course_code_like,
            section_code_like=section_code_like,
            teacher_name_like=teacher_name_like,
            page_num=page_num,
            page_size=page_size,
        )

    def hq_bus_get_routes(self, *, bus_type: str = "通勤车") -> dict[str, Any]:
        return self.hq_bus.get_routes(bus_type=bus_type)

    def hq_bus_get_reserve_info_list(self, date_slash: str, route_id: str, *, bus_type: str = "通勤车") -> dict[str, Any]:
        return self.hq_bus.get_reserve_info_list(date_slash, route_id, bus_type=bus_type)

    def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
        return self.hq_bus.get_my_appointments(status=status)


def interactive_qr_login_unlocked(paths: AppPaths, timeout_seconds: int = 180) -> str:
    """Launch visible Chrome for QR scan and return one-way qr_account_hash (caller holds browser.lock)."""
    paths.check_writable_cache_dir()
    exe = find_browser_executable()
    if exe is None:
        raise UpstreamError(
            "未在本机找到可用的 Chrome / Microsoft Edge / Chromium 浏览器。",
            hint="请安装 Chrome 或 Microsoft Edge，或通过 NWPU_CAMPUS_BROWSER 指定路径。",
            stage="browser_launch",
        )

    proc: subprocess.Popen[bytes] | None = None
    pw: Any = None
    browser: Any = None
    account_id: str | None = None

    reap_orphan_chrome(paths.chrome_profile_dir)
    # Always clear old chrome-profile before QR scan so stale cookies/tokens cannot auto-bind an old account;
    # if previously in QR mode, invalidate QR auth state in sync_state so a canceled/timed-out scan leaves no ghost login.
    with FileLock(paths.store_lock_file, secure_parent=True):
        state = read_sync_state_unlocked(paths)
        state["profile_account_hash"] = None
        if state.get("auth_mode") == "qr":
            clear_auth_identity_state(state, logged_out=True)
            clear_private_caches_unlocked(paths)
        state["schema_version"] = SCHEMA_VERSION
        atomic_write_json(paths.sync_state_file, state)
    clear_chrome_profile_unlocked(paths)
    ensure_dir(paths.chrome_profile_dir, secure=True)
    port = _pick_free_port()
    try:
        proc = subprocess.Popen(
            [
                str(exe),
                f"--user-data-dir={paths.chrome_profile_dir}",
                f"--remote-debugging-port={port}",
                "--no-first-run",
                "--no-default-browser-check",
                f"--disk-cache-size={DISK_CACHE_LIMIT_BYTES}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cdp_url = _wait_for_cdp(port, timeout=15.0)
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.connect_over_cdp(cdp_url)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        sys.stderr.write("已打开浏览器登录页，请在浏览器中完成扫码登录...\n")
        sys.stderr.flush()
        try:
            page.goto(ENTRY_A_CAS_REDIRECT, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            pass

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                cur = str(page.url or "")
                if is_entry_a_ui_url(cur):
                    tok = page.evaluate(
                        "() => window.localStorage.getItem('token') || window.sessionStorage.getItem('token') || ''"
                    )
                    if isinstance(tok, str) and tok.strip():
                        from nwpu_campus.auth import parse_jwt_claims

                        claims = parse_jwt_claims(tok.strip())
                        if claims is not None:
                            account_id = claims.sub
                            break
                        user_hint = page.evaluate(
                            "() => window.localStorage.getItem('userId') || window.localStorage.getItem('NO') || ''"
                        )
                        if isinstance(user_hint, str) and user_hint.strip():
                            account_id = user_hint.strip()
                            break
            except Exception:
                pass
            time.sleep(0.5)

        if not account_id:
            raise AuthRequiredError(
                "扫码登录超时或未能识别当前账号归属（为防跨账号串号已拒绝保存会话）。",
                hint="请重新运行 nwpu-campus auth login --qr，或改用 nwpu-campus auth login 获取 30 天 idToken。",
                stage="cas_sso",
            )
        return hash_account_id(account_id)
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        try:
            if pw is not None:
                pw.stop()
        except Exception:
            pass
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        if not account_id:
            try:
                clear_chrome_profile_unlocked(paths)
            except UpstreamError:
                pass


def interactive_qr_login(paths: AppPaths, timeout_seconds: int = 180) -> str:
    """Launch visible Chrome to CAS login for QR scan under browser.lock, returning one-way qr_account_hash."""
    paths.check_writable_cache_dir()
    with FileLock(paths.browser_lock_file, secure_parent=True):
        return interactive_qr_login_unlocked(paths, timeout_seconds=timeout_seconds)
