"""Tests for stateless auth protocol API, pure-HTTP axxt client, and site adapters (hq-bus / jwxt course-table)."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import pytest

from nwpu_campus.auth import (
    AuthContext,
    hash_account_id,
    parse_jwt_claims,
    request_idtoken_via_password,
)
from nwpu_campus.axxt import AXXT_HOST, AxxtClient, SameOriginHttpsRedirectHandler
from nwpu_campus.browser import (
    BrowserSession,
    find_browser_executable,
)
from nwpu_campus.errors import (
    EXIT_AUTH,
    EXIT_UPSTREAM_ERROR,
    AuthRequiredError,
    DebugLogger,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.sites import (
    HQ_BUS_H5_URL,
    UIS_CAS_LOGIN,
    JwxtSite,
    build_hq_bus_cas_url,
    classify_page,
    select_active_enrollment_button,
)
from tests.conftest import make_fake_jwt

FUTURE_EXP = 4102444800


class _FakeHTTPResponse:
    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_stateless_auth_public_api_and_axxt_client_endpoints() -> None:
    assert callable(request_idtoken_via_password)

    seen_urls: list[str] = []

    def fake_opener(req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
        assert req.get_header("X-cas-token") == "TOK_VAL"
        seen_urls.append(req.full_url)
        if "/semester/list" in req.full_url:
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "success": True,
                        "data": {
                            "current_semester": "2026-2027学年秋季",
                            "semester_list": ["2026-2027学年秋季"],
                        },
                        "error": None,
                    }
                )
            )
        if "/semester/week/list" in req.full_url:
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "success": True,
                        "data": {
                            "week_list": [
                                {"week": 1, "start_time": "2026-08-31", "end_time": "2026-09-06"},
                                {"week": 2, "start_time": "2026-09-07", "end_time": "2026-09-13"},
                            ]
                        },
                        "error": None,
                    }
                )
            )
        if "/my/course-schedule" in req.full_url:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
            wk = int(qs["week"][0])
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "success": True,
                        "data": [{"course_name": f"Week{wk}Course", "course_begin": f"2026-09-0{wk} 08:30:00", "course_end": f"2026-09-0{wk} 10:10:00"}],
                        "error": None,
                    }
                )
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    client = AxxtClient("TOK_VAL", opener=fake_opener)
    sems = client.get_semesters()
    assert sems["current_semester"] == "2026-2027学年秋季"

    weeks = client.get_semester_weeks("2026-2027学年秋季")
    assert len(weeks) == 2 and weeks[0]["week"] == 1

    sched = client.fetch_weeks_schedule("2026-2027学年秋季", [2, 1, 2])
    assert sorted(sched.keys()) == [1, 2]
    assert sched[1][0]["course_name"] == "Week1Course"
    assert sched[2][0]["course_name"] == "Week2Course"


def test_axxt_client_redirect_guard_auth_rejection_and_canary_schema_diff() -> None:
    handler = SameOriginHttpsRedirectHandler(AXXT_HOST, endpoint_template="axxt:semester-list")
    req = urllib.request.Request("https://axxt.nwpu.edu.cn/third-api/v1/learn-space/semester/list")
    for bad_target in (
        "https://evil.example/steal",
        "http://axxt.nwpu.edu.cn/downgrade",
        "https://axxt.nwpu.edu.cn:8443/alt-port",
    ):
        with pytest.raises(UpstreamError) as exc_info:
            handler.redirect_request(req, None, 302, "Found", {}, bad_target)
        assert exc_info.value.exception_type == "CrossOriginRedirectError"

    # Body-level explicit auth code triggers exit 10 AUTH_REQUIRED
    c_auth = AxxtClient(
        "TOK",
        opener=lambda _r, timeout: _FakeHTTPResponse(
            json.dumps({"success": False, "error": {"code": "00101P401", "message": "expired"}, "data": None})
        ),
    )
    with pytest.raises(AuthRequiredError) as e_auth:
        c_auth.get_semesters()
    assert e_auth.value.exit_code == EXIT_AUTH

    # HTTP 401 -> exit 10 AUTH_REQUIRED; HTTP 503 -> exit 20 UPSTREAM_ERROR
    def _raise_http(code: int) -> Any:
        def _op(req: urllib.request.Request, *, timeout: float) -> Any:
            raise urllib.error.HTTPError(req.full_url, code, "err", email.message.Message(), io.BytesIO(b""))
        return _op

    with pytest.raises(AuthRequiredError):
        AxxtClient("TOK", opener=_raise_http(401)).get_semesters()
    with pytest.raises(UpstreamError) as e_503:
        AxxtClient("TOK", opener=_raise_http(503)).get_semesters()
    assert e_503.value.exit_code == EXIT_UPSTREAM_ERROR

    # Canary unknown key in schema mismatch is counted, never echoed
    c_bad = AxxtClient(
        "TOK",
        opener=lambda _r, timeout: _FakeHTTPResponse(
            json.dumps({"success": True, "data": {"student_2099000001_secret": "x"}, "error": None})
        ),
    )
    with pytest.raises(UpstreamError) as e_schema:
        c_bad.get_semester_weeks("2026-2027学年秋季")
    diff = e_schema.value.schema_diff
    assert diff is not None
    assert diff["unexpected_key_count"] == 1
    assert "student_2099000001_secret" not in json.dumps(diff, ensure_ascii=False)


def test_hq_bus_cas_url_canonicalization_and_page_classification() -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_CAS_SIG")

    valid_cas = f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': HQ_BUS_H5_URL})}"
    built = build_hq_bus_cas_url(valid_cas, tok)
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(built).query)
    assert qs == {"service": [HQ_BUS_H5_URL], "idToken": [tok]}

    reauth = build_hq_bus_cas_url(HQ_BUS_H5_URL, tok)
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(reauth).query) == {"service": [HQ_BUS_H5_URL], "idToken": [tok]}

    for bad in (
        f"{UIS_CAS_LOGIN}?service=https://evil.example/h5/",
        f"{UIS_CAS_LOGIN}?service=http://hq-bus.nwpu.edu.cn/h5/",
        f"{UIS_CAS_LOGIN}?service=" + urllib.parse.quote("https://hq-bus.nwpu.edu.cn/h5/?next=https://evil.example", safe=""),
        f"{UIS_CAS_LOGIN}?service=" + urllib.parse.quote("https://hq-bus.nwpu.edu.cn/h5/#frag", safe=""),
        f"{UIS_CAS_LOGIN}?service=" + urllib.parse.quote("https://hq-bus.nwpu.edu.cn/h5/../evil", safe=""),
        "https://evil.example/h5/",
    ):
        with pytest.raises(UpstreamError):
            build_hq_bus_cas_url(bad, tok)

    assert classify_page("https://hq-bus.nwpu.edu.cn/h5/") == "known_target"
    assert classify_page("https://jwxt.nwpu.edu.cn/student/for-std/course-table") == "known_target"
    assert classify_page("https://jwxt.nwpu.edu.cn/student/for-std/course-table", "学籍信息 在籍在校") == "multi_student_select"
    assert classify_page("https://evil.example/h5/") == "unknown_page"


def test_hq_bus_site_post_form_reauth_and_jwxt_course_table_canary_sanitization(isolated_paths: AppPaths) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_JWT_SIG")
    ctx = AuthContext(
        mode="token",
        account_hash=hash_account_id("2099000001"),
        session_id="s-infra",
        token=tok,
        claims=parse_jwt_claims(tok),
        backend="env",
    )
    debug_buf = io.StringIO()
    sess = BrowserSession(isolated_paths, ctx, debug=DebugLogger(enabled=True, command="bus trips", stream=debug_buf))

    # HqBusSite retries once when first response is CAS HTML login page
    attempts = 0

    class _BusPage:
        url = HQ_BUS_H5_URL

        def evaluate(self, script: str, arg: Any = None) -> Any:
            nonlocal attempts
            if isinstance(arg, dict) and arg.get("path") == "/api/GetRouteByType":
                attempts += 1
                if attempts == 1:
                    return {"status": 200, "text": "<!doctype html><html>cas/login</html>"}
                return {"status": 200, "text": json.dumps({"isSuccess": True, "data": {"filteredBusRoutes": []}})}
            return ""

    bus_page = _BusPage()
    reauth_calls: list[bool] = []
    sess.hq_bus.ensure_ready = lambda force_reauth=False: (reauth_calls.append(force_reauth) or bus_page, "2099000001")  # type: ignore[method-assign]
    out = sess.hq_bus_get_routes()
    assert out["isSuccess"] is True
    assert reauth_calls == [False, True]

    # JwxtSite print-data error never leaks studentId to diagnostic or debug stderr
    class _JwxtFailPage:
        url = "https://jwxt.nwpu.edu.cn/student/for-std/course-table"

        def evaluate(self, _script: str, _arg: Any = None) -> Any:
            return {"status": 500, "text": "error"}

    sess.jwxt.ensure_course_table_ready = lambda: (_JwxtFailPage(), True, "known_target")  # type: ignore[method-assign]
    with pytest.raises(UpstreamError) as e_pd:
        sess.jwxt_fetch_course_table_print_data(362, "99887766")
    assert e_pd.value.endpoint_template == "jwxt:course-table/print-data/{studentId}"
    assert "99887766" not in json.dumps(e_pd.value.to_response("courses mine", 10)[0], ensure_ascii=False)
    assert "99887766" not in debug_buf.getvalue()


def test_axxt_client_rejects_malformed_or_cross_origin_paths_before_send() -> None:
    calls: list[str] = []

    def spy_opener(req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
        calls.append(req.full_url)
        return _FakeHTTPResponse(json.dumps({"success": True, "data": {"ok": True}, "error": None}))

    client = AxxtClient("SECRET_TOK", opener=spy_opener)
    for bad_path in (
        "@evil.com/steal",
        "//evil.com/steal",
        "https://evil.com/steal",
        "third-api/no-leading-slash",
        "/third-api/v1/test\r\nX-Injected: 1",
    ):
        with pytest.raises(UpstreamError):
            client.get_json(bad_path, endpoint_template="axxt:test")
    assert calls == []

    ok = client.get_json("/third-api/v1/learn-space/semester/list", endpoint_template="axxt:semester-list")
    assert ok["data"] == {"ok": True}
    assert len(calls) == 1


def test_jwxt_multi_student_selector_and_ensure_target_verification(isolated_paths: AppPaths) -> None:
    # Single active detail-button anchor
    assert (
        select_active_enrollment_button(
            [{"idx": 0, "button_text": "查看详情", "card_text": "2023级 本科 在籍在校 查看详情"}]
        )
        == 0
    )

    # Inactive + active anchors in either order -> picks ONLY active detail button
    for active_first in (False, True):
        c_inactive = {"idx": 0, "button_text": "查看详情", "card_text": None}
        c_active = {"idx": 1, "button_text": "查看详情", "card_text": "2023级 硕士 在籍在校 查看详情"}
        cards = [c_active, c_inactive] if active_first else [c_inactive, c_active]
        assert select_active_enrollment_button(cards) == 1

    # Mixed card text containing both inactive and active markers -> refuses to click
    assert (
        select_active_enrollment_button(
            [{"idx": 0, "button_text": "查看详情", "card_text": "2019级 已毕业 2023级 在籍在校 查看详情"}]
        )
        is None
    )

    # Two active cards -> ambiguous, returns None
    assert (
        select_active_enrollment_button(
            [
                {"idx": 0, "button_text": "查看详情", "card_text": "学籍A 在籍在校 查看详情"},
                {"idx": 1, "button_text": "查看详情", "card_text": "学籍B 在籍在校 查看详情"},
            ]
        )
        is None
    )

    # Non-detail link button text is never accepted
    assert (
        select_active_enrollment_button(
            [{"idx": 0, "button_text": "状态说明", "card_text": "在籍在校 状态说明"}]
        )
        is None
    )

    # _ensure_page_target fails cleanly if click returns False OR page remains on multi_student_select
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "JWXT_MULTI")
    ctx = AuthContext(
        mode="token",
        account_hash=hash_account_id("2099000001"),
        session_id="s-multi",
        token=tok,
        claims=parse_jwt_claims(tok),
        backend="env",
    )
    sess = BrowserSession(isolated_paths, ctx)

    class _DummyPage:
        url = "https://jwxt.nwpu.edu.cn/student/home"

    gotos: list[str] = []
    sess._new_page = lambda: _DummyPage()  # type: ignore[method-assign]
    sess._safe_goto = lambda _p, u, **_kw: gotos.append(u)  # type: ignore[method-assign]
    sess.jwxt._wait_settled = lambda _p, _t=10.0, **_kw: "multi_student_select"  # type: ignore[method-assign]
    sess.jwxt._do_cas_sso = lambda _p, _c: "multi_student_select"  # type: ignore[method-assign]
    sess.jwxt._click_active_enrollment_card = lambda _p: False  # type: ignore[method-assign]

    _p, ok1, cat1 = sess.jwxt.ensure_course_table_ready()
    assert ok1 is False and cat1 == "multi_student_select"
    assert all("course-table" not in u for u in gotos)

    # Even if click returns True, staying on multi_student_select still fails cleanly
    sess.jwxt._click_active_enrollment_card = lambda _p: True  # type: ignore[method-assign]
    _p, ok2, cat2 = sess.jwxt.ensure_course_table_ready()
    assert ok2 is False and cat2 == "multi_student_select"


def test_jwxt_qr_cas_login_course_table_vs_rooms_meta_degradation(isolated_paths: AppPaths) -> None:
    qr_ctx = AuthContext(
        mode="qr",
        account_hash=hash_account_id("2099000001"),
        session_id="s-qr",
        token=None,
        claims=None,
        backend="qr",
    )
    sess = BrowserSession(isolated_paths, qr_ctx)

    class _CasPage:
        url = "https://uis.nwpu.edu.cn/cas/login"

    # Same cas_login category in QR mode: course-table raises exit 10 AUTH_REQUIRED with re-scan hint
    sess.jwxt.ensure_course_table_ready = lambda: (_CasPage(), False, "cas_login")  # type: ignore[method-assign]
    for fn in (
        lambda: sess.jwxt_fetch_course_table_context(),
        lambda: sess.jwxt_fetch_course_table_print_data(362, "99887766"),
    ):
        with pytest.raises(AuthRequiredError) as e_auth:
            fn()
        assert e_auth.value.exit_code == EXIT_AUTH
        assert "--qr" in (e_auth.value.hint or "")

    # Same cas_login category on rooms metadata path stays UpstreamError so rooms can degrade gracefully
    sess.ensure_entry_b_ready = lambda: (_CasPage(), False, "cas_login")  # type: ignore[method-assign]
    with pytest.raises(UpstreamError) as e_rooms:
        sess.jwxt.get_json("/student/for-std/room-free/get-buildings", endpoint_template="jwxt:get-buildings")
    assert e_rooms.value.exit_code == EXIT_UPSTREAM_ERROR

    # QR mode access_denied & jwxt_local_login stay UpstreamError with actionable login hint
    for cat in ("access_denied", "jwxt_local_login"):
        sess.jwxt.ensure_course_table_ready = lambda c=cat: (_CasPage(), False, c)  # type: ignore[method-assign]
        with pytest.raises(UpstreamError) as e_perm:
            sess.jwxt_fetch_course_table_context()
        assert e_perm.value.exit_code == EXIT_UPSTREAM_ERROR
        assert "nwpu-campus auth login" in (e_perm.value.hint or "")


def test_jwxt_click_active_enrollment_card_real_headless_chrome_dom() -> None:
    """Execute real in-page JS of `_click_active_enrollment_card` in headless Chrome on offline HTML fixtures."""
    chrome = find_browser_executable()
    if chrome is None:
        pytest.skip("No local Chrome/Chromium executable available")

    from playwright.sync_api import sync_playwright

    scenarios = [
        (
            "inner_status_link_counterexample",
            """
            <nav><a href="#home" onclick="window.__clicked='nav';return false;">首页</a></nav>
            <div class="list">
              <div class="card">
                <div class="status">已毕业 <a href="#help1" onclick="window.__clicked='help1';return false;">状态说明</a></div>
                <button onclick="window.__clicked='grad_detail'">查看详情</button>
              </div>
              <div class="card">
                <div class="status">在籍在校 <a href="#help2" onclick="window.__clicked='help2';return false;">状态说明</a></div>
                <button onclick="window.__clicked='active_detail'">查看详情</button>
              </div>
            </div>
            """,
            True,
            "active_detail",
        ),
        (
            "sibling_nodes_active_first_with_nav",
            """
            <div class="page">
              <header><a href="#nav" onclick="window.__clicked='nav';return false;">返回首页</a></header>
              <div class="cards">
                <div class="card"><span>2023级 硕士</span><span>在籍在校</span><a href="#a" onclick="window.__clicked='active_a';return false;">查看详情</a></div>
                <div class="card"><span>2019级 本科</span><span>已毕业</span><a href="#g" onclick="window.__clicked='grad_a';return false;">查看详情</a></div>
              </div>
            </div>
            """,
            True,
            "active_a",
        ),
        (
            "graduated_without_detail_button_same_parent",
            """
            <div class="cards">
              <div class="card"><span>2019级 本科 已毕业</span></div>
              <div class="card"><span>2023级 硕士 在籍在校</span><button onclick="window.__clicked='active_only_btn'">查看详情</button></div>
            </div>
            """,
            True,
            "active_only_btn",
        ),
        (
            "mixed_single_wrapper_one_button_refused",
            """
            <div class="mixed">
              <span>2019级 已毕业</span>
              <button onclick="window.__clicked='wrong'">查看详情</button>
              <span>2023级 在籍在校</span>
            </div>
            """,
            False,
            None,
        ),
        (
            "mixed_single_wrapper_two_buttons_refused",
            """
            <div class="mixed">
              <span>已毕业</span><button onclick="window.__clicked='b1'">查看详情</button>
              <span>在籍在校</span><button onclick="window.__clicked='b2'">查看详情</button>
            </div>
            """,
            False,
            None,
        ),
        (
            "two_active_cards_refused",
            """
            <div class="cards">
              <div class="card"><span>学籍1 在籍在校</span><button onclick="window.__clicked='a1'">查看详情</button></div>
              <div class="card"><span>学籍2 在籍在校</span><button onclick="window.__clicked='a2'">查看详情</button></div>
            </div>
            """,
            False,
            None,
        ),
        (
            "no_detail_button_never_falls_back_to_arbitrary_link",
            """
            <div class="card">
              <span>在籍在校</span>
              <a href="#help" onclick="window.__clicked='help_link';return false;">状态说明</a>
            </div>
            """,
            False,
            None,
        ),
    ]

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome), headless=True)
        try:
            page = browser.new_page()
            # These static fragments share a document so set_content doesn't restart networkidle per case.
            page.set_content("<!doctype html><html><body></body></html>")
            for name, html, expected_ok, expected_click in scenarios:
                page.evaluate("(html) => { window.__clicked = null; document.body.innerHTML = html; }", html)
                ok = JwxtSite._click_active_enrollment_card(page)
                clicked = page.evaluate("() => window.__clicked")
                leftover = page.evaluate("() => document.querySelectorAll('[data-nwpu-enroll-idx]').length")
                assert ok is expected_ok, f"{name}: expected ok={expected_ok}, got {ok}"
                assert clicked == expected_click, f"{name}: expected clicked={expected_click}, got {clicked}"
                assert leftover == 0, f"{name}: leftover data-nwpu-enroll-idx={leftover}"
        finally:
            browser.close()
