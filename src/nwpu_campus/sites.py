"""Thin NWPU site adapters (idle-classroom, jwxt, hq-bus) and strict CAS URL verification.

Depends only on `errors` and stdlib so site protocol logic stays decoupled from CDP/Playwright lifecycle.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any, Protocol

from nwpu_campus.errors import (
    AppError,
    AuthRequiredError,
    DebugLogger,
    UpstreamError,
    build_schema_diff,
)

UIS_CAS_LOGIN = "https://uis.nwpu.edu.cn/cas/login"

ENTRY_A_ORIGIN = "https://idle-classroom.nwpu.edu.cn"
ENTRY_A_UI_URL = f"{ENTRY_A_ORIGIN}/ui/leisureClassroom"

ENTRY_B_ORIGIN = "https://jwxt.nwpu.edu.cn"
ENTRY_B_SSO_SERVICE = f"{ENTRY_B_ORIGIN}/student/sso-login"
ENTRY_B_HOME_URL = f"{ENTRY_B_ORIGIN}/student/home"
ENTRY_B_ROOM_FREE_URL = f"{ENTRY_B_ORIGIN}/student/for-std/room-free"
ENTRY_B_COURSE_TABLE_URL = f"{ENTRY_B_ORIGIN}/student/for-std/course-table"
ENTRY_B_LESSON_SEARCH_URL = f"{ENTRY_B_ORIGIN}/student/for-std/lesson-search"

HQ_BUS_ORIGIN = "https://hq-bus.nwpu.edu.cn"
HQ_BUS_H5_URL = f"{HQ_BUS_ORIGIN}/h5/"


def _build_entry_a_service_url(norm_path: str, canonical_redirect: str | None = None) -> str:
    """Serialize Entry A CAS callback URL with proper inner query encoding."""
    base = f"{ENTRY_A_ORIGIN}{norm_path}"
    if canonical_redirect is None:
        return base
    return f"{base}?{urllib.parse.urlencode({'redirect_uri': canonical_redirect})}"


ENTRY_A_CAS_REDIRECT = _build_entry_a_service_url("/login/cas", ENTRY_A_UI_URL)

__all__ = [
    "BrowserSessionProtocol",
    "ENTRY_A_CAS_REDIRECT",
    "ENTRY_A_ORIGIN",
    "ENTRY_A_UI_URL",
    "ENTRY_B_COURSE_TABLE_URL",
    "ENTRY_B_HOME_URL",
    "ENTRY_B_LESSON_SEARCH_URL",
    "ENTRY_B_ORIGIN",
    "ENTRY_B_ROOM_FREE_URL",
    "ENTRY_B_SSO_SERVICE",
    "HQ_BUS_H5_URL",
    "HQ_BUS_ORIGIN",
    "HqBusSite",
    "IdleClassroomSite",
    "JwxtSite",
    "UIS_CAS_LOGIN",
    "build_entry_a_cas_url",
    "build_hq_bus_cas_url",
    "classify_page",
    "parse_https_url",
    "select_active_enrollment_button",
]


def parse_https_url(url: str) -> urllib.parse.SplitResult | None:
    """Parse URL strictly requiring HTTPS, no userinfo, and standard port (None or 443)."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if not parsed.hostname:
        return None
    if port not in (None, 443):
        return None
    return parsed


def is_uis_cas_login_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "uis.nwpu.edu.cn" and p.path.rstrip("/") == "/cas/login"


def is_entry_a_ui_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "idle-classroom.nwpu.edu.cn" and (
        p.path == "/ui" or p.path.startswith("/ui/")
    )


def is_entry_a_origin_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "idle-classroom.nwpu.edu.cn"


def is_jwxt_login_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "jwxt.nwpu.edu.cn" and p.path.rstrip("/") == "/student/login"


def is_jwxt_home_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "jwxt.nwpu.edu.cn" and (
        p.path.rstrip("/") == "/student/home" or p.path.startswith("/student/home/")
    )


def is_jwxt_room_free_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "jwxt.nwpu.edu.cn" and (
        p.path.rstrip("/") == "/student/for-std/room-free" or p.path.startswith("/student/for-std/room-free/")
    )


def is_jwxt_course_table_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "jwxt.nwpu.edu.cn" and (
        p.path.rstrip("/") == "/student/for-std/course-table" or p.path.startswith("/student/for-std/course-table/")
    )


def is_jwxt_lesson_search_index_url(url: str) -> bool:
    p = parse_https_url(url)
    return (
        p is not None
        and p.hostname.lower() == "jwxt.nwpu.edu.cn"
        and p.path.startswith("/student/for-std/lesson-search/index/")
        and bool(p.path[len("/student/for-std/lesson-search/index/"):].strip("/"))
    )


def is_hq_bus_h5_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "hq-bus.nwpu.edu.cn" and (
        p.path.rstrip("/") == "/h5" or p.path.startswith("/h5/")
    )


def is_hq_bus_origin_url(url: str) -> bool:
    p = parse_https_url(url)
    return p is not None and p.hostname.lower() == "hq-bus.nwpu.edu.cn"


def _canonicalize_entry_a_service_url(service_url: str) -> str | None:
    """Validate and canonically reconstruct Entry A CAS callback URL from trusted components only."""
    p = parse_https_url(service_url)
    if p is None or p.hostname.lower() != "idle-classroom.nwpu.edu.cn" or p.fragment:
        return None
    norm_path = p.path.rstrip("/")
    if norm_path not in ("/login/cas", "/cas/login"):
        return None

    qs = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    if set(qs.keys()) - {"redirect_uri"}:
        return None

    redirects = qs.get("redirect_uri")
    if redirects is None:
        return _build_entry_a_service_url(norm_path)
    if len(redirects) != 1:
        return None

    ru = parse_https_url(redirects[0])
    if (
        ru is None
        or ru.hostname.lower() != "idle-classroom.nwpu.edu.cn"
        or ru.query
        or ru.fragment
        or not (ru.path == "/ui" or ru.path.startswith("/ui/"))
        or ".." in ru.path.split("/")
    ):
        return None
    canonical_redirect = f"{ENTRY_A_ORIGIN}{ru.path}"
    return _build_entry_a_service_url(norm_path, canonical_redirect)


def build_entry_a_cas_url(cur_url: str, token: str) -> str:
    """Construct verified Entry A CAS SSO URL strictly from UIS_CAS_LOGIN and canonicalized service."""
    if is_uis_cas_login_url(cur_url):
        parsed = parse_https_url(cur_url)
        assert parsed is not None
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        services = qs.get("service")
        canonical_service = (
            _canonicalize_entry_a_service_url(services[0]) if (services and len(services) == 1) else None
        )
        if canonical_service is None:
            raise UpstreamError(
                "CAS 跳转页中的 service 回调地址无效或指向非预期目标，已中止发送凭证。",
                hint="请稍后重试，或运行 nwpu-campus system reset-browser 后重试。",
                stage="cas_sso",
                endpoint_template="uis:cas-login",
                final_page_category="unknown_page",
            )
        return f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': canonical_service, 'idToken': token})}"

    if is_entry_a_origin_url(cur_url):
        return f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': ENTRY_A_CAS_REDIRECT, 'idToken': token})}"

    raise UpstreamError(
        "当前页面位于非预期的来源域名，已中止向未知目标发送长效凭证。",
        hint="请检查网络环境或稍后重试。",
        stage="cas_sso",
        endpoint_template="uis:cas-login",
        final_page_category="unknown_page",
    )


def _canonicalize_hq_bus_service_url(service_url: str) -> str | None:
    """Validate and canonically reconstruct hq-bus CAS callback URL from trusted components only."""
    p = parse_https_url(service_url)
    if p is None or p.hostname.lower() != "hq-bus.nwpu.edu.cn" or p.fragment or p.query:
        return None
    if ".." in p.path.split("/"):
        return None
    if not (p.path in ("", "/") or p.path.rstrip("/") == "/h5" or p.path.startswith("/h5/")):
        return None
    path = p.path or "/h5/"
    return f"{HQ_BUS_ORIGIN}{path}"


def build_hq_bus_cas_url(cur_url: str, token: str) -> str:
    """Construct verified hq-bus CAS SSO URL strictly from UIS_CAS_LOGIN and canonicalized service."""
    if is_uis_cas_login_url(cur_url):
        parsed = parse_https_url(cur_url)
        assert parsed is not None
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        services = qs.get("service")
        canonical_service = (
            _canonicalize_hq_bus_service_url(services[0]) if (services and len(services) == 1) else None
        )
        if canonical_service is None:
            raise UpstreamError(
                "校车 CAS 跳转页中的 service 回调地址无效或指向非预期目标，已中止发送凭证。",
                hint="请稍后重试，或运行 nwpu-campus system reset-browser 后重试。",
                stage="cas_sso",
                endpoint_template="hq-bus:h5-login",
                final_page_category="unknown_page",
            )
        return f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': canonical_service, 'idToken': token})}"

    if is_hq_bus_origin_url(cur_url):
        return f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': HQ_BUS_H5_URL, 'idToken': token})}"

    raise UpstreamError(
        "当前页面位于非预期的校车域名，已中止发送长效凭证。",
        hint="请检查网络环境或稍后重试。",
        stage="cas_sso",
        endpoint_template="hq-bus:h5-login",
        final_page_category="unknown_page",
    )


def classify_page(url: str, body_snippet: str = "") -> str:
    """Map current browser URL and text to a whitelisted final_page_category."""
    snippet = body_snippet or ""
    low_snippet = snippet.lower()

    if is_uis_cas_login_url(url):
        return "cas_login"
    if is_jwxt_login_url(url):
        return "jwxt_local_login"
    if "在籍在校" in snippet and ("学籍信息" in snippet or "学籍状态" in snippet):
        return "multi_student_select"
    if any(k in low_snippet for k in ("access denied", "403 forbidden")) or any(
        k in snippet for k in ("无权限", "没有权限", "禁止访问", "您无权访问")
    ):
        return "access_denied"
    if (
        is_entry_a_ui_url(url)
        or is_jwxt_room_free_url(url)
        or is_jwxt_home_url(url)
        or is_jwxt_course_table_url(url)
        or is_jwxt_lesson_search_index_url(url)
        or is_hq_bus_h5_url(url)
    ):
        return "known_target"
    return "unknown_page"


class BrowserSessionProtocol(Protocol):
    """Minimal generic CDP/in-page fetch base consumed by NWPU site adapters."""

    auth_ctx: Any
    debug: DebugLogger | None

    def _monotonic(self) -> float: ...
    def _new_page(self) -> Any: ...
    def _safe_goto(
        self,
        page: Any,
        url: str,
        *,
        endpoint_template: str,
        stage: str = "ruishu_challenge",
        timeout_ms: int = 25_000,
    ) -> str: ...
    def _inspect_page_category(self, page: Any) -> str: ...
    def _is_ruishu_challenge_page(self, page: Any) -> bool: ...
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
    ) -> tuple[int, str]: ...
    def _run_in_page_get_pool(
        self,
        page: Any,
        tasks: list[dict[str, Any]],
        *,
        headers: dict[str, str],
        concurrency: int = 6,
    ) -> list[dict[str, Any]]: ...
    def ensure_entry_a_ready(self, *, force_reauth: bool = False) -> tuple[Any, str]: ...
    def ensure_entry_b_ready(self) -> tuple[Any, bool, str]: ...


class IdleClassroomSite:
    """Thin adapter for `idle-classroom.nwpu.edu.cn` (Entry A)."""

    def __init__(self, session: BrowserSessionProtocol) -> None:
        self._session = session
        self.page: Any = None
        self.token: str | None = None

    def reset(self) -> None:
        self.page = None
        self.token = None

    @staticmethod
    def _read_storage_token(page: Any) -> str | None:
        try:
            tok = page.evaluate(
                "() => window.localStorage.getItem('token') || window.sessionStorage.getItem('token') || null"
            )
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
        except Exception:
            pass
        return None

    def ensure_ready(self, *, force_reauth: bool = False) -> tuple[Any, str]:
        """Ensure Entry A (/ui/leisureClassroom) is loaded and X-Id-Token is ready."""
        if not force_reauth and self.page is not None and self.token is not None:
            return self.page, self.token

        if self.page is None:
            self.page = self._session._new_page()
        page = self.page
        self.token = None

        # Visit Entry A first to clear Ruishu 6 challenge on cold profiles and reuse warm sessions.
        self._session._safe_goto(page, ENTRY_A_UI_URL, endpoint_template="idle-classroom:cas-login", stage="ruishu_challenge")
        deadline = self._session._monotonic() + 12.0
        while self._session._monotonic() < deadline:
            cur_url = str(getattr(page, "url", "") or "")
            if is_uis_cas_login_url(cur_url):
                break
            if not force_reauth and is_entry_a_ui_url(cur_url):
                tok = self._read_storage_token(page)
                if tok:
                    self.token = tok
                    return page, tok
            time.sleep(0.25)

        if not force_reauth:
            tok = self._read_storage_token(page)
            if tok and is_entry_a_ui_url(str(getattr(page, "url", "") or "")):
                self.token = tok
                return page, tok

        if self._session.auth_ctx.mode != "token" or not self._session.auth_ctx.token:
            raise AuthRequiredError(
                "扫码会话在空教室站点已失效，无法自动续签。",
                hint="请运行 nwpu-campus auth login --qr 重新扫码登录（或改用账号密码获取 30 天 idToken）。",
                stage="cas_sso",
                endpoint_template="idle-classroom:cas-login",
                final_page_category="cas_login",
            )

        cur_url = str(getattr(page, "url", "") or "")
        cas_url = build_entry_a_cas_url(cur_url, self._session.auth_ctx.token)
        self._session._safe_goto(page, cas_url, endpoint_template="uis:cas-login", stage="cas_sso")

        deadline = self._session._monotonic() + 12.0
        tok = None
        while self._session._monotonic() < deadline:
            cur_url = str(getattr(page, "url", "") or "")
            if is_entry_a_ui_url(cur_url):
                tok = self._read_storage_token(page)
                if tok:
                    break
            time.sleep(0.25)

        if not tok:
            cat = self._session._inspect_page_category(page)
            if cat == "cas_login":
                raise AuthRequiredError(
                    "长效 idToken 在统一身份认证（CAS）处未获放行，会话可能已失效。",
                    hint="请运行 nwpu-campus auth login 重新登录。",
                    stage="cas_sso",
                    endpoint_template="uis:cas-login",
                    final_page_category=cat,
                )
            raise UpstreamError(
                "进入空教室页面后未能读取会话令牌。",
                hint="请稍后重试，或运行 nwpu-campus system reset-browser 后重试。",
                stage="cas_sso",
                endpoint_template="idle-classroom:cas-login",
                final_page_category=cat,
            )

        self.token = tok
        return page, tok

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        endpoint_template: str,
    ) -> Any:
        """Issue same-origin GET fetch() inside Entry A page so Ruishu 6 auto-encrypts query params."""
        page, tok = self._session.ensure_entry_a_ready()

        for attempt in range(2):
            status, text = self._session.in_page_fetch(
                page,
                path,
                method="GET",
                params=params,
                headers={"X-Id-Token": tok, "Accept": "application/json"},
                endpoint_template=endpoint_template,
                error_message="空教室接口网络请求失败。",
            )
            if status == 401 and attempt == 0:
                page, tok = self._session.ensure_entry_a_ready(force_reauth=True)
                continue
            if status == 401:
                raise AuthRequiredError(
                    "空教室接口返回 401 未授权，登录会话已失效。",
                    hint="请运行 nwpu-campus auth login 重新登录。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                )
            if status != 200:
                raise UpstreamError(
                    f"空教室接口返回非 200 状态码（HTTP {status}）。",
                    hint="请稍后重试。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                )
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                raise UpstreamError(
                    "空教室接口返回了非 JSON 响应，无法解析。",
                    hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                    stage="schema_parse",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    exception_type="JSONDecodeError",
                    final_page_category="known_target",
                    schema_diff=build_schema_diff(endpoint_template, ["data"], text),
                ) from None

            if isinstance(parsed, dict) and parsed.get("code") == 401 and attempt == 0:
                page, tok = self._session.ensure_entry_a_ready(force_reauth=True)
                continue
            return parsed

        raise UpstreamError("空教室接口重试后仍失败。", stage="api_fetch", endpoint_template=endpoint_template)

    def fetch_classrooms_concurrent(
        self,
        tasks: list[dict[str, Any]],
        *,
        concurrency: int = 6,
    ) -> dict[str, dict[str, Any]]:
        """Run bounded-concurrency in-page GET pool for Entry A classroom matrix."""
        page, tok = self._session.ensure_entry_a_ready()

        def _run_pool(task_list: list[dict[str, Any]], token_val: str) -> list[dict[str, Any]]:
            pool_tasks = [
                {"key": t["building"], "path": "/api/idleclassroom/classroom", "params": t["params"]}
                for t in task_list
            ]
            try:
                return self._session._run_in_page_get_pool(
                    page,
                    pool_tasks,
                    headers={"X-Id-Token": token_val, "Accept": "application/json"},
                    concurrency=concurrency,
                )
            except AppError:
                raise
            except Exception as exc:
                exc_type = type(exc).__name__
                if self._session.debug:
                    self._session.debug.emit(
                        "api_fetch",
                        endpoint_template="idle-classroom:classroom",
                        error_code="UPSTREAM_ERROR",
                        exception_type=exc_type,
                        final_page_category="known_target",
                    )
                raise UpstreamError(
                    "空教室批量接口网络请求失败。",
                    hint="请检查校园网络连接后重试。",
                    stage="api_fetch",
                    endpoint_template="idle-classroom:classroom",
                    exception_type=exc_type,
                    final_page_category="known_target",
                ) from None

        raw_results = _run_pool(tasks, tok)
        auth_failed = [r for r in raw_results if r.get("status") == 401 or '"code":401' in (r.get("text") or "")]
        if auth_failed:
            page, tok = self._session.ensure_entry_a_ready(force_reauth=True)
            retry_names = {r["key"] for r in auth_failed}
            retry_tasks = [t for t in tasks if t["building"] in retry_names]
            retried = {r["key"]: r for r in _run_pool(retry_tasks, tok)}
            raw_results = [retried.get(r["key"], r) for r in raw_results]

        out: dict[str, dict[str, Any]] = {}
        for item in raw_results:
            bldg = str(item["key"])
            status = int(item.get("status") or 0)
            text = str(item.get("text") or "")
            err_type = item.get("error_type")
            if self._session.debug:
                self._session.debug.emit(
                    "api_fetch",
                    endpoint_template="idle-classroom:classroom",
                    http_status=status or None,
                    exception_type=str(err_type) if err_type else None,
                    final_page_category="known_target",
                )
            if err_type:
                out[bldg] = {"ok": False, "status": status, "error_code": "UPSTREAM_ERROR", "exception_type": str(err_type)}
                continue
            if status == 401:
                out[bldg] = {"ok": False, "status": status, "error_code": "AUTH_REQUIRED", "exception_type": None}
                continue
            if status != 200:
                out[bldg] = {"ok": False, "status": status, "error_code": "UPSTREAM_ERROR", "exception_type": None}
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                out[bldg] = {
                    "ok": False,
                    "status": status,
                    "error_code": "SCHEMA_PARSE",
                    "exception_type": "JSONDecodeError",
                    "schema_diff": build_schema_diff("idle-classroom:classroom", ["data"], text),
                }
                continue
            if isinstance(parsed, dict) and parsed.get("code") == 401:
                out[bldg] = {"ok": False, "status": 401, "error_code": "AUTH_REQUIRED", "exception_type": None}
                continue
            out[bldg] = {"ok": True, "status": status, "payload": parsed}
        return out


_INACTIVE_ENROLLMENT_MARKERS = ("已毕业", "已结业", "已退学", "已休学")
_ENROLLMENT_DETAIL_LABEL = "查看详情"


def select_active_enrollment_button(candidates: list[dict[str, Any]]) -> int | None:
    """Pick the unique '查看详情' anchor whose minimal card ancestor has '在籍在校' and no inactive markers."""
    active = [
        c
        for c in candidates
        if isinstance(c, dict)
        and isinstance(c.get("idx"), int)
        and not isinstance(c.get("idx"), bool)
        and isinstance(c.get("button_text"), str)
        and _ENROLLMENT_DETAIL_LABEL in c["button_text"]
        and isinstance(c.get("card_text"), str)
        and "在籍在校" in c["card_text"]
        and not any(marker in c["card_text"] for marker in _INACTIVE_ENROLLMENT_MARKERS)
    ]
    if len(active) != 1:
        return None
    return int(active[0]["idx"])


class JwxtSite:
    """Thin adapter for `jwxt.nwpu.edu.cn` (Entry B room metadata/fallback, course table, and lesson search)."""

    def __init__(self, session: BrowserSessionProtocol) -> None:
        self._session = session
        self.page: Any = None
        self.room_free_ready: bool = False
        self.course_table_ready: bool = False
        self.lesson_search_ready: bool = False

    def reset(self) -> None:
        self.page = None
        self.room_free_ready = False
        self.course_table_ready = False
        self.lesson_search_ready = False

    def _wait_settled(self, page: Any, timeout_s: float = 10.0, *, target_kind: str | None = None) -> str:
        deadline = self._session._monotonic() + timeout_s
        while self._session._monotonic() < deadline:
            cur = str(getattr(page, "url", "") or "")
            if not self._session._is_ruishu_challenge_page(page):
                if target_kind is None:
                    return self._session._inspect_page_category(page)
                if target_kind == "jwxt_home" and is_jwxt_home_url(cur):
                    return self._session._inspect_page_category(page)
                if target_kind == "room_free" and is_jwxt_room_free_url(cur):
                    return self._session._inspect_page_category(page)
                if target_kind == "course_table" and is_jwxt_course_table_url(cur):
                    return self._session._inspect_page_category(page)
                if target_kind == "lesson_search":
                    cat = self._session._inspect_page_category(page)
                    if is_jwxt_lesson_search_index_url(cur) or cat in ("multi_student_select", "access_denied"):
                        return cat
                if is_uis_cas_login_url(cur) or is_jwxt_login_url(cur):
                    return self._session._inspect_page_category(page)
            time.sleep(0.25)
        return self._session._inspect_page_category(page)

    def _do_cas_sso(self, page: Any, current_cat: str) -> str:
        if self._session.auth_ctx.mode != "token" or not self._session.auth_ctx.token:
            return current_cat
        cas_url = (
            f"{UIS_CAS_LOGIN}?service={urllib.parse.quote(ENTRY_B_SSO_SERVICE, safe='')}"
            f"&idToken={urllib.parse.quote(self._session.auth_ctx.token, safe='')}"
        )
        self._session._safe_goto(page, cas_url, endpoint_template="jwxt:sso-login", stage="cas_sso")
        return self._wait_settled(page, 12.0, target_kind="jwxt_home")

    @staticmethod
    def _click_active_enrollment_card(page: Any) -> bool:
        cleanup_js = (
            "() => document.querySelectorAll('[data-nwpu-enroll-idx]')"
            ".forEach(el => el.removeAttribute('data-nwpu-enroll-idx'))"
        )
        try:
            # Anchor strictly on '查看详情' buttons; never fall back to arbitrary links inside status text.
            candidates = page.evaluate(
                """() => {
                    const detailBtns = Array.from(document.querySelectorAll('a, button')).filter(btn => {
                        const txt = String(btn.innerText || btn.textContent || '').trim();
                        return txt.includes('查看详情');
                    });
                    if (detailBtns.length === 0) return [];
                    const countDetailBtns = (el) => detailBtns.filter(b => el.contains(b)).length;
                    return detailBtns.map((btn, idx) => {
                        btn.setAttribute('data-nwpu-enroll-idx', String(idx));
                        let cur = btn.parentElement;
                        let cardText = null;
                        while (cur && cur !== document.body && cur !== document.documentElement) {
                            if (countDetailBtns(cur) > 1) break;
                            const txt = String(cur.innerText || '');
                            if (txt.includes('在籍在校')) {
                                cardText = txt;
                                break;
                            }
                            cur = cur.parentElement;
                        }
                        return {
                            idx,
                            button_text: String(btn.innerText || btn.textContent || '').trim(),
                            card_text: cardText,
                        };
                    });
                }"""
            )
            if not isinstance(candidates, list):
                return False
            chosen_idx = select_active_enrollment_button(candidates)
            if chosen_idx is None:
                return False
            clicked = bool(
                page.evaluate(
                    """(idx) => {
                        const target = document.querySelector(`[data-nwpu-enroll-idx="${idx}"]`);
                        document.querySelectorAll('[data-nwpu-enroll-idx]').forEach(el => el.removeAttribute('data-nwpu-enroll-idx'));
                        if (!target) return false;
                        target.click();
                        return true;
                    }""",
                    chosen_idx,
                )
            )
            if clicked:
                page.wait_for_load_state("networkidle", timeout=8_000)
            return clicked
        except Exception:
            return False
        finally:
            try:
                page.evaluate(cleanup_js)
            except Exception:
                pass

    def _ensure_page_target(
        self,
        target_url: str,
        *,
        target_kind: str,
        endpoint_template: str,
    ) -> tuple[Any, bool, str]:
        """Warm jwxt session via home/CAS SSO, handle multi-student selector, and land on target page."""
        if self.page is None:
            self.page = self._session._new_page()
        page = self.page

        self._session._safe_goto(page, ENTRY_B_HOME_URL, endpoint_template="jwxt:sso-login", stage="ruishu_challenge")
        cat = self._wait_settled(page, 10.0)

        did_sso = False
        if cat != "known_target":
            cat = self._do_cas_sso(page, cat)
            did_sso = True

        if cat in ("cas_login", "jwxt_local_login", "access_denied"):
            return page, False, cat

        if cat == "multi_student_select":
            if not self._click_active_enrollment_card(page):
                return page, False, "multi_student_select"
            cat = self._wait_settled(page, 10.0, target_kind="jwxt_home")
            if cat in ("multi_student_select", "cas_login", "jwxt_local_login", "access_denied"):
                return page, False, cat

        self._session._safe_goto(page, target_url, endpoint_template=endpoint_template)
        cat = self._wait_settled(page, 10.0, target_kind=target_kind)
        if cat in ("cas_login", "jwxt_local_login") and not did_sso:
            cat = self._do_cas_sso(page, cat)
            if cat == "known_target":
                self._session._safe_goto(page, target_url, endpoint_template=endpoint_template)
                cat = self._wait_settled(page, 10.0, target_kind=target_kind)

        if cat == "multi_student_select":
            if not self._click_active_enrollment_card(page):
                return page, False, "multi_student_select"
            cat = self._wait_settled(page, 10.0, target_kind=target_kind)
            if cat == "multi_student_select":
                return page, False, "multi_student_select"

        if cat != "known_target":
            return page, False, cat
        return page, True, cat

    def ensure_room_free_ready(self) -> tuple[Any, bool, str]:
        """Navigate to jwxt /student/for-std/room-free. Returns (page, jwxt_available, page_category)."""
        if self.room_free_ready and self.page is not None:
            return self.page, True, "known_target"
        page, ok, cat = self._ensure_page_target(
            ENTRY_B_ROOM_FREE_URL,
            target_kind="room_free",
            endpoint_template="jwxt:room-free",
        )
        if ok:
            self.room_free_ready = True
            self.course_table_ready = False
            self.lesson_search_ready = False
        return page, ok, cat

    def ensure_course_table_ready(self) -> tuple[Any, bool, str]:
        """Navigate to jwxt /student/for-std/course-table (auto-selecting active enrollment if prompted)."""
        if self.course_table_ready and self.page is not None:
            return self.page, True, "known_target"
        page, ok, cat = self._ensure_page_target(
            ENTRY_B_COURSE_TABLE_URL,
            target_kind="course_table",
            endpoint_template="jwxt:course-table",
        )
        if ok:
            self.course_table_ready = True
            self.room_free_ready = False
            self.lesson_search_ready = False
        return page, ok, cat

    def ensure_lesson_search_ready(self) -> tuple[Any, bool, str]:
        """Navigate to jwxt /student/for-std/lesson-search/index/{identify} (auto-selecting active enrollment)."""
        if self.lesson_search_ready and self.page is not None:
            return self.page, True, "known_target"
        page, ok, cat = self._ensure_page_target(
            ENTRY_B_LESSON_SEARCH_URL,
            target_kind="lesson_search",
            endpoint_template="jwxt:lesson-search",
        )
        if ok:
            self.lesson_search_ready = True
            self.room_free_ready = False
            self.course_table_ready = False
        return page, ok, cat

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        endpoint_template: str,
    ) -> Any:
        page, ok, cat = self._session.ensure_entry_b_ready()
        if not ok:
            raise UpstreamError(
                "无法访问本科教务空闲教室接口。",
                hint="研究生或教职工账号可能无本科教务权限，将自动使用降级元数据。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )

        status, text = self._session.in_page_fetch(
            page,
            path,
            method="GET",
            params=params,
            headers={"Accept": "application/json"},
            endpoint_template=endpoint_template,
            error_message="教务元数据接口网络请求失败。",
        )
        if status != 200:
            raise UpstreamError(
                f"教务元数据接口返回 HTTP {status}。",
                stage="api_fetch",
                endpoint_template=endpoint_template,
                http_status=status,
                final_page_category="known_target",
            )
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise UpstreamError(
                "教务元数据接口返回非 JSON 响应。",
                stage="schema_parse",
                endpoint_template=endpoint_template,
                http_status=status,
                exception_type="JSONDecodeError",
                final_page_category="known_target",
                schema_diff=build_schema_diff(endpoint_template, [], text),
            ) from None

    def get_json_concurrent(
        self,
        tasks: list[dict[str, Any]],
        *,
        endpoint_template: str,
        concurrency: int = 6,
    ) -> dict[str, Any]:
        """Run bounded-concurrency in-page GET pool on Entry B."""
        if not tasks:
            return {}
        page, ok, cat = self._session.ensure_entry_b_ready()
        if not ok:
            raise UpstreamError(
                "无法访问本科教务空闲教室接口。",
                hint="研究生或教职工账号可能无本科教务权限，将自动使用降级元数据。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )

        try:
            raw_results = self._session._run_in_page_get_pool(
                page,
                tasks,
                headers={"Accept": "application/json"},
                concurrency=concurrency,
            )
        except AppError:
            raise
        except Exception as exc:
            exc_type = type(exc).__name__
            if self._session.debug:
                self._session.debug.emit(
                    "api_fetch",
                    endpoint_template=endpoint_template,
                    error_code="UPSTREAM_ERROR",
                    exception_type=exc_type,
                    final_page_category="known_target",
                )
            raise UpstreamError(
                "教务元数据接口网络请求失败。",
                hint="请检查校园网络连接后重试。",
                stage="api_fetch",
                endpoint_template=endpoint_template,
                exception_type=exc_type,
                final_page_category="known_target",
            ) from None

        parsed_by_key: dict[str, Any] = {}
        non_403_err: UpstreamError | None = None
        first_403_err: UpstreamError | None = None

        for item in raw_results:
            key = str(item["key"])
            status = int(item.get("status") or 0)
            text = str(item.get("text") or "")
            err_type = item.get("error_type")
            if self._session.debug:
                self._session.debug.emit(
                    "api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status or None,
                    exception_type=str(err_type) if err_type else None,
                    final_page_category="known_target",
                )
            if err_type:
                err = UpstreamError(
                    "教务元数据接口请求失败。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status or None,
                    exception_type=str(err_type),
                    final_page_category="known_target",
                )
                if non_403_err is None:
                    non_403_err = err
                continue
            if status != 200:
                err = UpstreamError(
                    f"教务元数据接口返回 HTTP {status}。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                )
                if status == 403:
                    if first_403_err is None:
                        first_403_err = err
                elif non_403_err is None:
                    non_403_err = err
                continue
            try:
                parsed_by_key[key] = json.loads(text)
            except json.JSONDecodeError:
                err = UpstreamError(
                    "教务元数据接口返回非 JSON 响应。",
                    stage="schema_parse",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    exception_type="JSONDecodeError",
                    final_page_category="known_target",
                    schema_diff=build_schema_diff(endpoint_template, [], text),
                )
                if non_403_err is None:
                    non_403_err = err

        # Never let a per-building 403 mask transient 5xx/network/schema errors regardless of task order.
        if non_403_err is not None:
            raise non_403_err
        if first_403_err is not None:
            raise first_403_err
        return parsed_by_key

    def post_json(
        self,
        path: str,
        *,
        payload: dict[str, Any],
        endpoint_template: str,
    ) -> Any:
        page, ok, cat = self._session.ensure_entry_b_ready()
        if not ok:
            raise UpstreamError(
                "无法访问本科教务兜底查询接口。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )

        status, text = self._session.in_page_fetch(
            page,
            path,
            method="POST",
            headers={"Content-Type": "application/json;charset=UTF-8", "Accept": "application/json"},
            body=json.dumps(payload, ensure_ascii=False),
            endpoint_template=endpoint_template,
            error_message="教务单切片兜底接口网络请求失败。",
        )
        if status != 200:
            raise UpstreamError(
                f"教务单切片兜底接口返回 HTTP {status}。",
                stage="api_fetch",
                endpoint_template=endpoint_template,
                http_status=status,
                final_page_category="known_target",
            )
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise UpstreamError(
                "教务单切片兜底接口返回非 JSON 响应。",
                stage="schema_parse",
                endpoint_template=endpoint_template,
                http_status=status,
                exception_type="JSONDecodeError",
                final_page_category="known_target",
                schema_diff=build_schema_diff(endpoint_template, ["roomList"], text),
            ) from None

    def _raise_course_table_not_ready(self, cat: str, *, endpoint_template: str) -> None:
        """Raise AuthRequiredError for QR-mode expired CAS login; preserve UpstreamError for other cases."""
        is_token_mode = getattr(self._session.auth_ctx, "mode", None) == "token" and bool(
            getattr(self._session.auth_ctx, "token", None)
        )
        if cat == "cas_login" and not is_token_mode:
            raise AuthRequiredError(
                "扫码会话在教务站点已失效，无法自动续签。",
                hint="请运行 nwpu-campus auth login --qr 重新扫码登录（或改用账号密码获取 30 天 idToken）。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )
        if cat == "multi_student_select":
            raise UpstreamError(
                "教务多学籍选择页未能唯一确认在读（在籍在校）学籍入口，已中止以防读错学籍课表。",
                hint="请稍后重试，或使用具备 30 天 idToken 的翱翔学堂通道。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )
        if cat in ("access_denied", "jwxt_local_login") and not is_token_mode:
            raise UpstreamError(
                "当前账号无法访问本科教务个人课表（且扫码模式无 idToken，无法降级至翱翔学堂通道）。",
                hint="若为研究生或教职工账号，请改用账号密码运行 nwpu-campus auth login 获取 30 天 idToken 后重试。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )
        raise UpstreamError(
            "无法访问本科教务个人课表接口。",
            hint="研究生或教职工账号可能无本科教务权限，将自动尝试翱翔学堂通道；若持续失败请稍后重试。",
            stage="cas_sso",
            endpoint_template=endpoint_template,
            final_page_category=cat,
        )

    def fetch_course_table_context(self) -> dict[str, Any]:
        """Load `/student/for-std/course-table` and extract flat `semesters`, `semester_id`, and `student_id`."""
        page, ok, cat = self.ensure_course_table_ready()
        if not ok:
            self._raise_course_table_not_ready(cat, endpoint_template="jwxt:course-table")

        try:
            ctx = page.evaluate(
                """() => {
                    const rawSems = Array.isArray(window.semesters) ? window.semesters : [];
                    const semesters = rawSems
                        .filter(s => s && typeof s === 'object' && s.id != null)
                        .map(s => ({
                            id: s.id,
                            nameZh: s.nameZh || s.name || '',
                            code: s.code || '',
                            startDate: typeof s.startDate === 'string' ? s.startDate : '',
                            endDate: typeof s.endDate === 'string' ? s.endDate : '',
                        }));
                    let stdId = '';
                    if (window.dataId != null && String(window.dataId).trim()) {
                        stdId = String(window.dataId).trim();
                    } else if (window.studentId != null && String(window.studentId).trim()) {
                        stdId = String(window.studentId).trim();
                    } else {
                        const hidden = document.querySelector('#studentId');
                        if (hidden && hidden.value) stdId = String(hidden.value).trim();
                    }
                    if (!stdId) {
                        try {
                            for (const entry of performance.getEntriesByType('resource').slice().reverse()) {
                                const m = String((entry && entry.name) || '').match(
                                    /\\/for-std\\/course-table\\/semester\\/[^/]+\\/print-data\\/([^/?#]+)/
                                );
                                if (m && m[1]) { stdId = decodeURIComponent(m[1]); break; }
                            }
                        } catch (_) {}
                    }
                    const semId = window.semesterId != null ? Number(window.semesterId) : null;
                    return {student_id: stdId || null, semester_id: Number.isFinite(semId) ? semId : null, semesters};
                }"""
            )
        except Exception as exc:
            raise UpstreamError(
                "读取教务课表页面上下文失败。",
                stage="api_fetch",
                endpoint_template="jwxt:course-table",
                exception_type=type(exc).__name__,
                final_page_category="known_target",
            ) from None

        if not isinstance(ctx, dict) or not ctx.get("student_id") or not isinstance(ctx.get("semesters"), list):
            raise UpstreamError(
                "教务课表页面缺少学生标识或学期列表，无法拉取课表。",
                stage="schema_parse",
                endpoint_template="jwxt:course-table",
                http_status=200,
                final_page_category="known_target",
                schema_diff=build_schema_diff("jwxt:course-table", ["dataId", "semesters"], ctx),
            )
        return ctx

    def fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]:
        """Fetch `/student/for-std/course-table/semester/{semesterId}/print-data/{studentId}` with sanitized diagnostics."""
        page, ok, cat = self.ensure_course_table_ready()
        if not ok:
            self._raise_course_table_not_ready(cat, endpoint_template="jwxt:course-table/print-data/{studentId}")

        path = f"/student/for-std/course-table/semester/{int(semester_id)}/print-data/{urllib.parse.quote(str(student_id), safe='')}"
        status, text = self._session.in_page_fetch(
            page,
            path,
            method="GET",
            headers={"Accept": "application/json"},
            endpoint_template="jwxt:course-table/print-data/{studentId}",
            error_message="教务个人课表接口网络请求失败。",
        )
        if status != 200:
            raise UpstreamError(
                f"教务个人课表接口返回 HTTP {status}。",
                stage="api_fetch",
                endpoint_template="jwxt:course-table/print-data/{studentId}",
                http_status=status,
                final_page_category="known_target",
            )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            raise UpstreamError(
                "教务个人课表接口返回非 JSON 响应。",
                stage="schema_parse",
                endpoint_template="jwxt:course-table/print-data/{studentId}",
                http_status=status,
                exception_type="JSONDecodeError",
                final_page_category="known_target",
                schema_diff=build_schema_diff("jwxt:course-table/print-data/{studentId}", ["studentTableVm"], text),
            ) from None
        if not isinstance(parsed, dict):
            raise UpstreamError(
                "教务个人课表接口响应结构异常。",
                stage="schema_parse",
                endpoint_template="jwxt:course-table/print-data/{studentId}",
                http_status=status,
                final_page_category="known_target",
                schema_diff=build_schema_diff("jwxt:course-table/print-data/{studentId}", ["studentTableVm"], parsed),
            )
        return parsed

    def _raise_lesson_search_not_ready(self, cat: str, *, endpoint_template: str) -> None:
        is_token_mode = getattr(self._session.auth_ctx, "mode", None) == "token" and bool(
            getattr(self._session.auth_ctx, "token", None)
        )
        if cat == "cas_login" and not is_token_mode:
            raise AuthRequiredError(
                "扫码会话在教务站点已失效，无法自动续签。",
                hint="请运行 nwpu-campus auth login --qr 重新扫码登录（或改用账号密码获取 30 天 idToken）。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )
        if cat == "multi_student_select":
            raise UpstreamError(
                "教务开课查询多学籍选择页未能唯一确认在读（在籍在校）学籍入口，已中止全校开课查询。",
                hint="请稍后重试，或运行 nwpu-campus system reset-browser 后重试。",
                stage="cas_sso",
                endpoint_template=endpoint_template,
                final_page_category=cat,
            )
        raise UpstreamError(
            "无法访问本科教务全校开课查询接口。",
            hint="研究生或教职工账号可能无本科教务权限；若为本科生账号请稍后重试或运行 nwpu-campus status 排查。",
            stage="cas_sso",
            endpoint_template=endpoint_template,
            final_page_category=cat,
        )

    def fetch_lesson_search_context(self) -> dict[str, Any]:
        """Load `/student/for-std/lesson-search/index/{identify}` and extract `identify`, `semester_id`, and `semesters`."""
        page, ok, cat = self.ensure_lesson_search_ready()
        if not ok:
            self._raise_lesson_search_not_ready(cat, endpoint_template="jwxt:lesson-search")

        cur_url = str(getattr(page, "url", "") or "")
        url_match = re.search(r"/for-std/lesson-search/index/([^/?#]+)", cur_url)
        url_identify = urllib.parse.unquote(url_match.group(1)).strip() if url_match else ""

        try:
            ctx = page.evaluate(
                """() => {
                    const sel = document.querySelector('#semester');
                    let semId = null;
                    if (sel && sel.value != null && String(sel.value).trim()) {
                        const n = Number(sel.value);
                        if (Number.isFinite(n) && n > 0) semId = n;
                    }
                    const semesters = [];
                    const seen = new Set();
                    if (sel && sel.selectize && sel.selectize.options && typeof sel.selectize.options === 'object') {
                        for (const opt of Object.values(sel.selectize.options)) {
                            if (!opt || typeof opt !== 'object') continue;
                            const id = Number(opt.value);
                            if (Number.isFinite(id) && id > 0 && !seen.has(id)) {
                                seen.add(id);
                                semesters.push({id, nameZh: String(opt.text || '').trim()});
                            }
                        }
                    }
                    if (sel && sel.options) {
                        for (const opt of Array.from(sel.options)) {
                            const id = Number(opt.value);
                            if (Number.isFinite(id) && id > 0 && !seen.has(id)) {
                                seen.add(id);
                                semesters.push({id, nameZh: String(opt.text || '').trim()});
                            }
                        }
                    }
                    let ident = '';
                    try {
                        for (const entry of performance.getEntriesByType('resource').slice().reverse()) {
                            const m = String((entry && entry.name) || '').match(
                                /\\/for-std\\/lesson-search\\/semester\\/[^/]+\\/search\\/([^/?#]+)/
                            );
                            if (m && m[1]) { ident = decodeURIComponent(m[1]); break; }
                        }
                    } catch (_) {}
                    return {identify: ident || null, semester_id: semId, semesters};
                }"""
            )
        except Exception as exc:
            raise UpstreamError(
                "读取教务全校开课查询页面上下文失败。",
                stage="api_fetch",
                endpoint_template="jwxt:lesson-search",
                exception_type=type(exc).__name__,
                final_page_category="known_target",
            ) from None

        if not isinstance(ctx, dict):
            ctx = {}
        identify = url_identify or (str(ctx.get("identify") or "").strip())
        sem_id = ctx.get("semester_id")
        sems = ctx.get("semesters") if isinstance(ctx.get("semesters"), list) else []
        if not identify or not isinstance(sem_id, int) or isinstance(sem_id, bool) or sem_id <= 0:
            raise UpstreamError(
                "教务全校开课查询页面缺少入口标识或当前学期，无法完成全校开课查询。",
                stage="schema_parse",
                endpoint_template="jwxt:lesson-search",
                http_status=200,
                final_page_category="known_target",
                schema_diff=build_schema_diff("jwxt:lesson-search", ["identify", "semester_id"], ctx),
            )
        return {
            "identify": identify,
            "semester_id": sem_id,
            "semesters": sems,
        }

    def fetch_lesson_search_page(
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
        """Fetch one page of `/student/for-std/lesson-search/semester/{semesterId}/search/{identify}`."""
        path = f"/student/for-std/lesson-search/semester/{int(semester_id)}/search/{urllib.parse.quote(str(identify), safe='')}"
        params: dict[str, Any] = {
            "queryPage__": f"{int(page_num)},{int(page_size)}",
        }
        if campus_id is not None:
            params["campusAssoc"] = int(campus_id)
        if building_id is not None:
            params["buildingAssoc"] = int(building_id)
        if course_name_like is not None and course_name_like.strip():
            params["courseNameZhLike"] = course_name_like.strip()
        if course_code_like is not None and course_code_like.strip():
            params["courseCodeLike"] = course_code_like.strip()
        if section_code_like is not None and section_code_like.strip():
            params["codeLike"] = section_code_like.strip()
        if teacher_name_like is not None and teacher_name_like.strip():
            params["teacherNameLike"] = teacher_name_like.strip()

        for attempt in range(2):
            page, ok, cat = self.ensure_lesson_search_ready()
            if not ok:
                self._raise_lesson_search_not_ready(cat, endpoint_template="jwxt:lesson-search/search/{identify}")

            status, text = self._session.in_page_fetch(
                page,
                path,
                method="GET",
                params=params,
                headers={"Accept": "application/json"},
                endpoint_template="jwxt:lesson-search/search/{identify}",
                error_message="教务全校开课查询接口网络请求失败。",
            )
            if status == 401 and attempt == 0:
                self.lesson_search_ready = False
                continue
            if status == 401:
                raise AuthRequiredError(
                    "教务全校开课查询接口返回 401 未授权，登录会话已失效。",
                    hint="请运行 nwpu-campus auth login 重新登录。",
                    stage="api_fetch",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=status,
                    final_page_category="known_target",
                )
            if status != 200:
                raise UpstreamError(
                    f"教务全校开课查询接口返回 HTTP {status}。",
                    hint="若连续遇到 412/403 请稍后再试或运行 nwpu-campus system reset-browser。",
                    stage="api_fetch",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=status,
                    final_page_category="known_target",
                )
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                low = text.lstrip()[:512].lower()
                # Mid-sync short-cookie expiry can redirect to HTML login page with HTTP 200.
                if attempt == 0 and any(tok in low for tok in ("<!doctype", "<html", "cas/login", "/student/login")):
                    self.lesson_search_ready = False
                    continue
                raise UpstreamError(
                    "教务全校开课查询接口返回非 JSON 响应。",
                    hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                    stage="schema_parse",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=status,
                    exception_type="JSONDecodeError",
                    final_page_category="known_target",
                    schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["data", "_page_"], text),
                ) from None
            if not isinstance(parsed, dict):
                raise UpstreamError(
                    "教务全校开课查询接口响应结构异常。",
                    stage="schema_parse",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=status,
                    final_page_category="known_target",
                    schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["data", "_page_"], parsed),
                )
            return parsed

        raise UpstreamError(
            "教务全校开课查询接口重认证后仍失败。",
            stage="api_fetch",
            endpoint_template="jwxt:lesson-search/search/{identify}",
        )


class HqBusSite:
    """Thin read-only adapter for `hq-bus.nwpu.edu.cn/h5/` (never calls booking/order write APIs)."""

    def __init__(self, session: BrowserSessionProtocol) -> None:
        self._session = session
        self.page: Any = None
        self.user_no: str | None = None

    def reset(self) -> None:
        self.page = None
        self.user_no = None

    @staticmethod
    def _read_local_no(page: Any) -> str | None:
        try:
            val = page.evaluate("() => window.localStorage.getItem('NO') || window.sessionStorage.getItem('NO') || ''")
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass
        return None

    def _resolve_user_no(self, page: Any) -> str:
        ls_no = self._read_local_no(page)
        if ls_no:
            return ls_no
        claims = getattr(self._session.auth_ctx, "claims", None)
        if claims is not None and isinstance(getattr(claims, "sub", None), str) and claims.sub.strip():
            return claims.sub.strip()
        raise AuthRequiredError(
            "校车页面未能读取当前账号标识（localStorage.NO 为空且无 idToken）。",
            hint="请改用账号密码运行 nwpu-campus auth login 获取 30 天 idToken，或在扫码登录后重新访问校车页。",
            stage="cas_sso",
            endpoint_template="hq-bus:h5-login",
            final_page_category="known_target",
        )

    def ensure_ready(self, *, force_reauth: bool = False) -> tuple[Any, str]:
        """Ensure `hq-bus.nwpu.edu.cn/h5/` is logged in via CAS and user identifier is resolved."""
        if not force_reauth and self.page is not None and self.user_no is not None:
            return self.page, self.user_no

        if self.page is None:
            self.page = self._session._new_page()
        page = self.page
        self.user_no = None

        self._session._safe_goto(page, HQ_BUS_H5_URL, endpoint_template="hq-bus:h5-login", stage="ruishu_challenge")
        deadline = self._session._monotonic() + 12.0
        while self._session._monotonic() < deadline:
            cur_url = str(getattr(page, "url", "") or "")
            if is_uis_cas_login_url(cur_url):
                break
            if not force_reauth and is_hq_bus_h5_url(cur_url) and not self._session._is_ruishu_challenge_page(page):
                self.user_no = self._resolve_user_no(page)
                return page, self.user_no
            time.sleep(0.25)

        if not force_reauth:
            cur_url = str(getattr(page, "url", "") or "")
            if is_hq_bus_h5_url(cur_url) and not self._session._is_ruishu_challenge_page(page):
                self.user_no = self._resolve_user_no(page)
                return page, self.user_no

        if self._session.auth_ctx.mode != "token" or not self._session.auth_ctx.token:
            raise AuthRequiredError(
                "扫码会话在校车站点已失效，无法自动续签。",
                hint="请运行 nwpu-campus auth login --qr 重新扫码登录（或改用账号密码获取 30 天 idToken）。",
                stage="cas_sso",
                endpoint_template="hq-bus:h5-login",
                final_page_category="cas_login",
            )

        cur_url = str(getattr(page, "url", "") or "")
        cas_url = build_hq_bus_cas_url(cur_url, self._session.auth_ctx.token)
        self._session._safe_goto(page, cas_url, endpoint_template="hq-bus:h5-login", stage="cas_sso")

        deadline = self._session._monotonic() + 12.0
        landed = False
        while self._session._monotonic() < deadline:
            cur_url = str(getattr(page, "url", "") or "")
            if is_hq_bus_h5_url(cur_url) and not self._session._is_ruishu_challenge_page(page):
                landed = True
                break
            if is_uis_cas_login_url(cur_url):
                break
            time.sleep(0.25)

        if not landed:
            cat = self._session._inspect_page_category(page)
            if cat == "cas_login":
                raise AuthRequiredError(
                    "长效 idToken 在校车统一身份认证（CAS）处未获放行，会话可能已失效。",
                    hint="请运行 nwpu-campus auth login 重新登录。",
                    stage="cas_sso",
                    endpoint_template="hq-bus:h5-login",
                    final_page_category=cat,
                )
            raise UpstreamError(
                "未能进入校车 H5 页面。",
                hint="请稍后重试，或运行 nwpu-campus system reset-browser 后重试。",
                stage="cas_sso",
                endpoint_template="hq-bus:h5-login",
                final_page_category=cat,
            )

        self.user_no = self._resolve_user_no(page)
        return page, self.user_no

    def post_form(
        self,
        path: str,
        form_builder: Any,
        *,
        endpoint_template: str,
        expected_keys: list[str],
    ) -> dict[str, Any]:
        """Issue same-origin POST application/x-www-form-urlencoded inside hq-bus page (with 1 reauth retry)."""
        page, user_no = self.ensure_ready()

        for attempt in range(2):
            form_data = form_builder(user_no) if callable(form_builder) else dict(form_builder)
            body = urllib.parse.urlencode(form_data)
            status, text = self._session.in_page_fetch(
                page,
                path,
                method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Accept": "application/json",
                },
                body=body,
                endpoint_template=endpoint_template,
                error_message="校车接口网络请求失败。",
            )
            if status in (401, 403) and attempt == 0:
                page, user_no = self.ensure_ready(force_reauth=True)
                continue
            if status in (401, 403):
                raise AuthRequiredError(
                    f"校车接口返回 HTTP {status} 未授权，会话可能已失效。",
                    hint="请运行 nwpu-campus auth login 重新登录。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                )
            if status != 200:
                raise UpstreamError(
                    f"校车接口返回非 200 状态码（HTTP {status}）。",
                    hint="请稍后重试。",
                    stage="api_fetch",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                )
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                low = text.lstrip()[:256].lower()
                if attempt == 0 and any(tok in low for tok in ("<!doctype", "<html", "cas/login")):
                    page, user_no = self.ensure_ready(force_reauth=True)
                    continue
                raise UpstreamError(
                    "校车接口返回了非 JSON 响应，无法解析。",
                    hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                    stage="schema_parse",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    exception_type="JSONDecodeError",
                    final_page_category="known_target",
                    schema_diff=build_schema_diff(endpoint_template, expected_keys, text),
                ) from None

            if not isinstance(parsed, dict):
                raise UpstreamError(
                    "校车接口响应结构异常，无法解析。",
                    stage="schema_parse",
                    endpoint_template=endpoint_template,
                    http_status=status,
                    final_page_category="known_target",
                    schema_diff=build_schema_diff(endpoint_template, expected_keys, parsed),
                )
            return parsed

        raise UpstreamError("校车接口重试后仍失败。", stage="api_fetch", endpoint_template=endpoint_template)

    def get_routes(self, *, bus_type: str = "通勤车") -> dict[str, Any]:
        return self.post_form(
            "/api/GetRouteByType",
            lambda no: {"type": bus_type, "no": no},
            endpoint_template="hq-bus:get-route-by-type",
            expected_keys=["isSuccess", "data"],
        )

    def get_reserve_info_list(self, date_slash: str, route_id: str, *, bus_type: str = "通勤车") -> dict[str, Any]:
        return self.post_form(
            "/api/GetReserveInfoList",
            lambda no: {"rq": date_slash, "xllx": bus_type, "xlId": route_id, "gh": no, "no": no},
            endpoint_template="hq-bus:get-reserve-info-list",
            expected_keys=["isSuccess", "data"],
        )

    def get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
        return self.post_form(
            "/api/GetMyAppointment",
            lambda no: {"YYRGH": no, "YYZT": status, "no": no},
            endpoint_template="hq-bus:get-my-appointment",
            expected_keys=["isSuccess", "data"],
        )
