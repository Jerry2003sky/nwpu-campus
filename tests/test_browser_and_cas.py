"""Tests for CAS URL canonicalization, lazy BrowserSession locks, concurrent --fresh, and Entry B get-rooms concurrency."""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from nwpu_campus.auth import AuthContext, hash_account_id, parse_jwt_claims, resolve_auth
from nwpu_campus.browser import BrowserSession
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import EXIT_AUTH, EXIT_OK, EXIT_UPSTREAM_ERROR, AuthRequiredError, UpstreamError
from nwpu_campus.paths import AppPaths, FileLock
from nwpu_campus.rooms import query_free_rooms
from nwpu_campus.sites import (
    ENTRY_A_CAS_REDIRECT,
    ENTRY_A_UI_URL,
    UIS_CAS_LOGIN,
    build_entry_a_cas_url,
    classify_page,
)
from nwpu_campus.store import (
    SCHEMA_VERSION,
    atomic_write_json,
    load_config,
    load_meta,
    load_sync_state,
    merge_rooms_building_week,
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


def test_cas_url_validation_and_zero_token_navigations_on_spoof(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CAS_SECRET_SIG")

    # Allowed canonical Entry A CAS callback branches and inner query encoding
    allowed_services = [
        (
            "https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom",
            "/login/cas",
            "https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom",
        ),
        (
            "https://idle-classroom.nwpu.edu.cn/cas/login?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/",
            "/cas/login",
            "https://idle-classroom.nwpu.edu.cn/ui/",
        ),
        (
            "https://idle-classroom.nwpu.edu.cn/login/cas",
            "/login/cas",
            None,
        ),
        (
            "https://idle-classroom.nwpu.edu.cn:443/cas/login",
            "/cas/login",
            None,
        ),
        # Valid path containing `&` and `=` MUST remain a single `redirect_uri` inner param after re-parsing!
        (
            "https://idle-classroom.nwpu.edu.cn/login/cas?"
            + urllib.parse.urlencode({"redirect_uri": "https://idle-classroom.nwpu.edu.cn/ui/room&x=1"}),
            "/login/cas",
            "https://idle-classroom.nwpu.edu.cn/ui/room&x=1",
        ),
    ]
    for raw_service, expected_path, expected_redirect in allowed_services:
        valid_cas = f"{UIS_CAS_LOGIN}?{urllib.parse.urlencode({'service': raw_service, 'extra': 'ignored'})}"
        built_cas = build_entry_a_cas_url(valid_cas, tok)
        outer = urllib.parse.urlsplit(built_cas)
        assert f"{outer.scheme}://{outer.netloc}{outer.path}" == UIS_CAS_LOGIN
        outer_qs = urllib.parse.parse_qs(outer.query, keep_blank_values=True)
        assert set(outer_qs.keys()) == {"service", "idToken"}
        assert outer_qs["idToken"] == [tok]
        assert len(outer_qs["service"]) == 1

        inner = urllib.parse.urlsplit(outer_qs["service"][0])
        assert f"{inner.scheme}://{inner.netloc}{inner.path}" == f"https://idle-classroom.nwpu.edu.cn{expected_path}"
        inner_qs = urllib.parse.parse_qs(inner.query, keep_blank_values=True)
        if expected_redirect is None:
            assert inner_qs == {}
        else:
            assert list(inner_qs.keys()) == ["redirect_uri"]
            assert inner_qs["redirect_uri"] == [expected_redirect]

    # Entry A business page and shared QR constant use the same encoded structure
    built_reauth = build_entry_a_cas_url(ENTRY_A_UI_URL, tok)
    reauth_outer = urllib.parse.parse_qs(urllib.parse.urlsplit(built_reauth).query, keep_blank_values=True)
    assert reauth_outer == {"service": [ENTRY_A_CAS_REDIRECT], "idToken": [tok]}
    qr_inner_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(ENTRY_A_CAS_REDIRECT).query, keep_blank_values=True)
    assert list(qr_inner_qs.keys()) == ["redirect_uri"]
    assert qr_inner_qs["redirect_uri"] == [ENTRY_A_UI_URL]

    # Reject spoofed hosts, raw /ui service, extra params, fragments, userinfo, bad ports, non-HTTPS, evil redirect_uri
    bad_urls = [
        "https://evil.example/x?next=https://uis.nwpu.edu.cn/cas/login",
        "https://evil@uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas", safe=""),
        "http://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas", safe=""),
        "https://uis.nwpu.edu.cn:8443/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service=https://evil.example/steal",
        "https://uis.nwpu.edu.cn/cas/login?service=http://idle-classroom.nwpu.edu.cn/login/cas",
        # Raw /ui subtree must not be accepted as CAS `service`
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom?redirect_uri=https://evil.example/steal", safe=""),
        # Extra unexpected query params / fragment / traversal on callback or redirect_uri
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/a&next=https://evil.example", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas#frag", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom?next=https://evil.example", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/../evil", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote("https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://evil.example/steal", safe=""),
        "https://uis.nwpu.edu.cn/cas/login?service="
        + urllib.parse.quote(
            "https://idle-classroom.nwpu.edu.cn/login/cas?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/a&redirect_uri=https://evil.example/b",
            safe="",
        ),
        "https://uis.nwpu.edu.cn/cas/login?service=https://idle-classroom.nwpu.edu.cn/login/cas&service=https://evil.example/b",
        "https://uis.nwpu.edu.cn/cas/login",  # missing service
        "https://evil.example/ui/leisureClassroom",
    ]
    for bad in bad_urls:
        with pytest.raises(UpstreamError) as exc_info:
            build_entry_a_cas_url(bad, tok)
        assert exc_info.value.exit_code == EXIT_UPSTREAM_ERROR

    assert classify_page("https://evil.example/x?next=https://uis.nwpu.edu.cn/cas/login") == "unknown_page"
    assert classify_page("https://evil.example/ui/leisureClassroom") == "unknown_page"
    assert classify_page("https://uis.nwpu.edu.cn/cas/login?service=x") == "cas_login"
    assert classify_page("https://idle-classroom.nwpu.edu.cn/ui/leisureClassroom") == "known_target"

    # End-to-end ensure_entry_a_ready with hostile spoofed host redirect: 0 token navigations
    navigated_urls: list[str] = []

    class FakeSpoofPage:
        url = "https://evil.example/x?next=https://uis.nwpu.edu.cn/cas/login"

        def goto(self, url: str, **_kwargs: Any) -> None:
            navigated_urls.append(url)
            # Simulate hostile redirect to spoofed host
            self.url = "https://evil.example/x?next=https://uis.nwpu.edu.cn/cas/login"

        def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def evaluate(self, _script: str, *_args: Any) -> Any:
            return ""

    import nwpu_campus.sites as sites_mod

    ctx = AuthContext(mode="token", account_hash="acc1", session_id="s1", token=tok, claims=parse_jwt_claims(tok), backend="env")
    session = BrowserSession(isolated_paths, ctx)
    session.entry_a.page = FakeSpoofPage()
    ticks = iter([0.0, 0.0, 20.0])
    sleeps: list[float] = []
    monkeypatch.setattr(session, "_monotonic", lambda: next(ticks, 100.0))
    monkeypatch.setattr(sites_mod, "time", SimpleNamespace(sleep=sleeps.append))
    with pytest.raises(UpstreamError, match="非预期的来源域名"):
        session.ensure_entry_a_ready(force_reauth=True)

    assert sleeps
    assert navigated_urls == [ENTRY_A_UI_URL]



def test_concurrent_fresh_executes_single_browser_start_and_single_fetch(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    cfg, _ = load_config(isolated_paths, create_if_missing=True, allow_write=True)

    clock_lock = threading.Lock()
    current_time = [dt_campus(2026, 11, 28, 14, 0)]

    def now_fn() -> datetime:
        with clock_lock:
            return current_time[0]

    def advance_seconds(sec: int) -> None:
        with clock_lock:
            current_time[0] = current_time[0] + timedelta(seconds=sec)

    first_entered_fetch = threading.Event()
    allow_first_finish = threading.Event()
    browser_starts = 0
    matrix_fetches = 0
    profile_wipes = 0
    counters_lock = threading.Lock()

    class LockHoldingLazyTransport:
        """Simulates real BrowserSession: __enter__ acquires browser.lock ONLY; browser starts lazily on fetch."""

        def __init__(self, *, should_fail: bool = False) -> None:
            self._lock = FileLock(isolated_paths.browser_lock_file, secure_parent=True)
            self._should_fail = should_fail
            self.warnings: list[str] = []

        def __enter__(self) -> LockHoldingLazyTransport:
            self._lock.__enter__()
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            self._lock.__exit__(exc_type, exc, tb)

        def _lazy_start_browser(self) -> None:
            nonlocal browser_starts, profile_wipes
            with counters_lock:
                browser_starts += 1
                profile_wipes += 1

        def entry_b_post_json(
            self, path: str, *, payload: dict[str, Any], endpoint_template: str
        ) -> Any:
            raise UpstreamError("simulated Entry B outage", stage="api_fetch", http_status=503)

        def entry_a_fetch_classrooms_concurrent(
            self, tasks: list[dict[str, Any]], *, concurrency: int = 6
        ) -> dict[str, dict[str, Any]]:
            nonlocal matrix_fetches
            self._lazy_start_browser()
            with counters_lock:
                matrix_fetches += 1
            if self._should_fail:
                raise UpstreamError("simulated crash during fetch", stage="api_fetch", http_status=503)
            first_entered_fetch.set()
            assert allow_first_finish.wait(timeout=5.0)
            # Simulate 2-second network fetch so completed_now is 14:00:02 (within 15s debounce!)
            advance_seconds(2)
            return {
                t["building"]: {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {"countMap": {"6": [{"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True}]}},
                    },
                }
                for t in tasks
            }

    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            res = query_free_rooms(
                isolated_paths,
                cfg,
                building_arg="教西D",
                units_arg="7-8",
                date_arg="2026-11-28",
                fresh=True,
                transport_factory=lambda: LockHoldingLazyTransport(),
                now_fn=now_fn,
            )
            results.append(res)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(1,))
    t1.start()
    assert first_entered_fetch.wait(timeout=5.0)

    # Start 2nd concurrent `--fresh` while 1st holds browser.lock
    t2 = threading.Thread(target=worker, args=(2,))
    t2.start()
    # Give thread 2 a moment to block on browser.lock before releasing thread 1
    threading.Event().wait(0.1)
    allow_first_finish.set()

    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not errors
    assert len(results) == 2
    assert browser_starts == 1
    assert matrix_fetches == 1
    assert profile_wipes == 1
    from_cache_flags = sorted(r["from_cache"] for r in results)
    assert from_cache_flags == [False, True]
    cached_res = next(r for r in results if r["from_cache"] is True)
    assert any("防抖" in w for w in cached_res["warnings"])

    # Verify exception during fetch releases lock cleanly (remove cache so UpstreamError surfaces directly!)
    advance_seconds(20)
    isolated_paths.rooms_file.unlink(missing_ok=True)
    with pytest.raises(UpstreamError):
        query_free_rooms(
            isolated_paths,
            cfg,
            building_arg="教西D",
            units_arg="7-8",
            date_arg="2026-11-28",
            fresh=True,
            transport_factory=lambda: LockHoldingLazyTransport(should_fail=True),
            now_fn=now_fn,
        )
    with FileLock(isolated_paths.browser_lock_file, blocking=False):
        pass

    # Also verify real BrowserSession.__enter__ does NOT touch chrome-profile or launch Chrome until a network method runs!
    import nwpu_campus.browser as browser_mod

    tok = make_fake_jwt("2099000001", FUTURE_EXP, "LAZY_SIG")
    ctx, _ = resolve_auth(isolated_paths, credential_backend=FakeCredentialBackend(tok), env={}, now=now_fn())
    prep_calls = 0
    popen_calls = 0

    def _forbid_prep(*_args: Any, **_kwargs: Any) -> list[str]:
        nonlocal prep_calls
        prep_calls += 1
        raise AssertionError("prepare_profile_before_launch must NOT run inside BrowserSession.__enter__!")

    def _forbid_popen(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal popen_calls
        popen_calls += 1
        raise AssertionError("subprocess.Popen must NOT run inside BrowserSession.__enter__!")

    monkeypatch.setattr(browser_mod, "prepare_profile_before_launch", _forbid_prep)
    monkeypatch.setattr(browser_mod.subprocess, "Popen", _forbid_popen)
    with BrowserSession(isolated_paths, ctx) as sess:
        assert sess._context is None
    assert prep_calls == 0
    assert popen_calls == 0



def test_entry_b_get_json_concurrent_pool_and_error_precedence(isolated_paths: AppPaths) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "B_POOL")
    ctx = AuthContext(
        mode="token",
        token=tok,
        claims=parse_jwt_claims(tok),
        account_hash=hash_account_id("2099000001"),
        session_id="sess-b-pool",
        backend="fake",
    )
    sess = BrowserSession(isolated_paths, ctx)
    sess.ensure_entry_b_ready = lambda: (object(), True, "known_target")  # type: ignore[method-assign]

    # Happy path: parses all concurrent building JSON payloads
    seen_calls: list[tuple[list[dict[str, Any]], int]] = []

    def _fake_pool_ok(
        _page: Any, tasks: list[dict[str, Any]], *, headers: dict[str, str], concurrency: int = 6
    ) -> list[dict[str, Any]]:
        assert headers == {"Accept": "application/json"}
        seen_calls.append((list(tasks), concurrency))
        return [
            {"key": t["key"], "status": 200, "text": json.dumps([{"nameZh": f"{t['key']}-101"}]), "error_type": None}
            for t in tasks
        ]

    sess._run_in_page_get_pool = _fake_pool_ok  # type: ignore[method-assign]
    out = sess.entry_b_get_json_concurrent(
        [
            {"key": "教学东楼B座", "path": "/student/ws/room/get-rooms", "params": {"buildingId": 147}},
            {"key": "教学西楼D座", "path": "/student/ws/room/get-rooms", "params": {"buildingId": 133}},
        ],
        endpoint_template="jwxt:get-rooms",
        concurrency=6,
    )
    assert seen_calls and seen_calls[0][1] == 6
    assert out["教学东楼B座"] == [{"nameZh": "教学东楼B座-101"}]
    assert out["教学西楼D座"] == [{"nameZh": "教学西楼D座-101"}]

    # Non-403 errors (503 / schema_parse) take precedence over sibling 403 regardless of order
    three_tasks = [
        {"key": "教学东楼B座", "path": "/student/ws/room/get-rooms", "params": {"buildingId": 147}},
        {"key": "教学西楼D座", "path": "/student/ws/room/get-rooms", "params": {"buildingId": 133}},
        {"key": "教学西楼B座", "path": "/student/ws/room/get-rooms", "params": {"buildingId": 131}},
    ]
    for status_order in ([503, 403, 200], [403, 503, 200]):
        sess._run_in_page_get_pool = lambda _p, tasks, statuses=status_order, **_kw: [  # type: ignore[method-assign]
            {
                "key": t["key"],
                "status": st,
                "text": json.dumps([{"nameZh": f"{t['key']}-101"}]) if st == 200 else "err",
                "error_type": None,
            }
            for t, st in zip(tasks, statuses)
        ]
        with pytest.raises(UpstreamError) as exc_503:
            sess.entry_b_get_json_concurrent(three_tasks, endpoint_template="jwxt:get-rooms")
        assert exc_503.value.http_status == 503

    # Malformed JSON (schema_parse) beats sibling 403 and preserves static schema_diff
    sess._run_in_page_get_pool = lambda _p, tasks, **_kw: [  # type: ignore[method-assign]
        {"key": tasks[0]["key"], "status": 403, "text": "forbidden", "error_type": None},
        {"key": tasks[1]["key"], "status": 200, "text": "<html>broken</html>", "error_type": None},
    ]
    with pytest.raises(UpstreamError) as exc_parse:
        sess.entry_b_get_json_concurrent(three_tasks[:2], endpoint_template="jwxt:get-rooms")
    assert exc_parse.value.stage == "schema_parse"
    assert exc_parse.value.exception_type == "JSONDecodeError"
    assert exc_parse.value.schema_diff is not None

    # Pure-403 failure surfaces HTTP 403 honestly
    sess._run_in_page_get_pool = lambda _p, tasks, **_kw: [  # type: ignore[method-assign]
        {"key": tasks[0]["key"], "status": 200, "text": json.dumps([{"nameZh": "教东B101"}]), "error_type": None},
        {"key": tasks[1]["key"], "status": 403, "text": "forbidden", "error_type": None},
        {"key": tasks[2]["key"], "status": 200, "text": json.dumps([{"nameZh": "教西B101"}]), "error_type": None},
    ]
    with pytest.raises(UpstreamError) as exc_403:
        sess.entry_b_get_json_concurrent(three_tasks, endpoint_template="jwxt:get-rooms")
    assert exc_403.value.http_status == 403


def test_sync_metadata_uses_concurrent_entry_b_get_rooms_large_first_and_preserves_503_guard(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded_batches: list[tuple[list[str], int]] = []

    class ConcurrentRoomsTransport(FakeTransport):
        def __init__(self, *, fail_503: bool = False) -> None:
            super().__init__(
                entry_a_get={
                    "idle-classroom:building/{campus}": lambda path, _p: {
                        "success": True,
                        "code": 200,
                        "data": (
                            ["诚字楼", "研究生西馆"]
                            if "%E5%8F%8B%E8%B0%8A" in path
                            else ["教学东楼A座", "教学东楼B座", "教学西楼D座", "教学西楼B座"]
                        ),
                    },
                    "idle-classroom:week/{campus}": {
                        "success": True,
                        "code": 200,
                        "data": [
                            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                            {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
                        ],
                    },
                },
                entry_b_get={
                    "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
                    "jwxt:get-buildings": lambda _p, params: (
                        [{"id": 125, "nameZh": "诚字楼"}, {"id": 123, "nameZh": "研究生西馆"}]
                        if (params or {}).get("campusId") == 2
                        else [
                            {"id": 560, "nameZh": "教学东楼A座"},
                            {"id": 147, "nameZh": "教学东楼B座"},
                            {"id": 131, "nameZh": "教学西楼B座"},
                            {"id": 133, "nameZh": "教学西楼D座"},
                        ]
                    ),
                },
            )
            self._fail_503 = fail_503

        def entry_b_get_json_concurrent(
            self,
            tasks: list[dict[str, Any]],
            *,
            endpoint_template: str,
            concurrency: int = 6,
        ) -> dict[str, Any]:
            assert endpoint_template == "jwxt:get-rooms"
            recorded_batches.append(([t["key"] for t in tasks], concurrency))
            if self._fail_503:
                raise UpstreamError("503 during concurrent get-rooms", stage="api_fetch", http_status=503)
            return {
                t["key"]: [
                    {"nameZh": f"{t['key']}-201", "seatsForLesson": 120, "enabled": True, "virtual": False, "experiment": False}
                ]
                for t in tasks
            }

    # Concurrent get-rooms uses large-building-first order (size_hint: 64 > 46 > 12 > 9)
    rc_ok = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: ConcurrentRoomsTransport(fail_503=False),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_ok == EXIT_OK
    _ = capsys.readouterr()
    assert len(recorded_batches) == 2
    assert set(recorded_batches[0][0]) == {"教学东楼B座", "教学西楼B座", "教学西楼D座", "教学东楼A座"}
    assert recorded_batches[0][1] == 6
    assert set(recorded_batches[1][0]) == {"诚字楼", "研究生西馆"}
    assert recorded_batches[1][1] == 6
    m_ok = load_meta(isolated_paths)
    assert m_ok is not None
    assert sum(len(v) for v in m_ok["campuses"]["changan"]["rooms_by_building"].values()) == 4
    saved_bytes = isolated_paths.meta_file.read_bytes()

    # Transient 503 aborts exit 20 and preserves verified meta.json byte-for-byte
    rc_503 = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: ConcurrentRoomsTransport(fail_503=True),
        now_dt=dt_campus(2026, 11, 28, 10, 5),
    )
    assert rc_503 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_bytes() == saved_bytes


def test_get_rooms_mixed_and_per_building_403_preserve_cache_and_retry(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mixed or per-building 403/503 get-rooms errors preserve verified meta.json without poisoning jwxt_permission_denied; cold-cache 403 auto-recovers."""
    changan_3 = ["教学东楼B座", "教学西楼B座", "教学西楼D座"]
    changan_ids = {"教学东楼B座": 147, "教学西楼B座": 131, "教学西楼D座": 133}
    weeks_2026 = [
        {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
        {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
    ]
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_403")
    ctx = AuthContext(
        mode="token",
        token=tok,
        claims=parse_jwt_claims(tok),
        account_hash=hash_account_id("2099000001"),
        session_id="sess-403",
        backend="fake",
    )

    class RealPoolCliTransport(FakeTransport):
        def __init__(
            self,
            *,
            changan_statuses: dict[str, int],
            seats: int = 120,
            youyi_layout_403: bool = False,
        ) -> None:
            def _layout(_p: str, params: dict[str, Any] | None) -> dict[str, Any]:
                if youyi_layout_403 and (params or {}).get("campusId") == 2:
                    raise UpstreamError("youyi campus 403", stage="api_fetch", http_status=403)
                return make_changan_layout("2026-08-31")

            super().__init__(
                entry_a_get={
                    "idle-classroom:building/{campus}": lambda path, _p: {
                        "success": True,
                        "code": 200,
                        "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else list(changan_3),
                    },
                    "idle-classroom:week/{campus}": {"success": True, "code": 200, "data": list(weeks_2026)},
                },
                entry_b_get={
                    "jwxt:get-table-layout-campus": _layout,
                    "jwxt:get-buildings": lambda _p, params: (
                        [{"id": 125, "nameZh": "诚字楼"}]
                        if (params or {}).get("campusId") == 2
                        else [{"id": bid, "nameZh": name} for name, bid in changan_ids.items()]
                    ),
                },
            )
            self._changan_statuses = dict(changan_statuses)
            self._seats = seats

        def entry_b_get_json_concurrent(
            self,
            tasks: list[dict[str, Any]],
            *,
            endpoint_template: str,
            concurrency: int = 6,
        ) -> dict[str, Any]:
            # Delegate directly to real BrowserSession.entry_b_get_json_concurrent aggregation!
            sess = BrowserSession(isolated_paths, ctx)
            sess.ensure_entry_b_ready = lambda: (object(), True, "known_target")  # type: ignore[method-assign]

            def _pool(_page: Any, wire: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
                rows: list[dict[str, Any]] = []
                for t in wire:
                    bname = str(t["key"])
                    st = self._changan_statuses.get(bname, 200)
                    if st == 200:
                        payload = [
                            {
                                "nameZh": f"{bname}-201",
                                "seatsForLesson": self._seats,
                                "enabled": True,
                                "virtual": False,
                                "experiment": False,
                            }
                        ]
                        rows.append({"key": bname, "status": 200, "text": json.dumps(payload), "error_type": None})
                    else:
                        rows.append({"key": bname, "status": st, "text": f"http-{st}", "error_type": None})
                return rows

            sess._run_in_page_get_pool = _pool  # type: ignore[method-assign]
            return sess.entry_b_get_json_concurrent(tasks, endpoint_template=endpoint_template, concurrency=concurrency)

    # Seed verified meta.json with 3 Changan buildings & 3 rooms
    rc_seed = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: RealPoolCliTransport(changan_statuses={b: 200 for b in changan_3}, seats=120),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_seed == EXIT_OK
    _ = capsys.readouterr()
    seeded_meta = load_meta(isolated_paths)
    assert seeded_meta is not None
    assert sum(len(v) for v in seeded_meta["campuses"]["changan"]["rooms_by_building"].values()) == 3
    assert seeded_meta["campuses"]["changan"]["schedule_verified"] is True
    assert seeded_meta["campuses"]["changan"]["jwxt_permission_denied"] is False
    saved_bytes = isolated_paths.meta_file.read_bytes()

    # Mixed/403 errors on verified cache exit 20 and preserve meta.json byte-for-byte
    cases = [
        ({"教学东楼B座": 503, "教学西楼B座": 403, "教学西楼D座": 200}, 503),
        ({"教学东楼B座": 403, "教学西楼B座": 503, "教学西楼D座": 200}, 503),
        ({"教学东楼B座": 200, "教学西楼B座": 403, "教学西楼D座": 200}, 403),
        ({"教学东楼B座": 403, "教学西楼B座": 403, "教学西楼D座": 403}, 403),
    ]
    for status_map, expected_http in cases:
        rc = run_cli(
            ["rooms", "sync-meta"],
            paths=isolated_paths,
            transport_factory_override=lambda sm=status_map: RealPoolCliTransport(changan_statuses=sm),
            now_dt=dt_campus(2026, 11, 28, 10, 5),
        )
        assert rc == EXIT_UPSTREAM_ERROR
        err_doc = json.loads(capsys.readouterr().out)
        assert err_doc["ok"] is False
        assert err_doc["diagnostic"]["http_status"] == expected_http
        assert isolated_paths.meta_file.read_bytes() == saved_bytes

    # Recovery [200, 200, 200] persists updated 3-room archive
    rc_rec = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: RealPoolCliTransport(changan_statuses={b: 200 for b in changan_3}, seats=180),
        now_dt=dt_campus(2026, 11, 28, 10, 10),
    )
    assert rc_rec == EXIT_OK
    _ = capsys.readouterr()
    rec_meta = load_meta(isolated_paths)
    assert rec_meta is not None
    assert rec_meta["campuses"]["changan"]["schedule_verified"] is True
    assert rec_meta["campuses"]["changan"]["jwxt_permission_denied"] is False
    rec_rooms = [r for rlist in rec_meta["campuses"]["changan"]["rooms_by_building"].values() for r in rlist]
    assert len(rec_rooms) == 3
    assert all(r["seatsForLesson"] == 180 for r in rec_rooms)

    # Campus-level 403 on Youyi layout degrades only Youyi
    rc_perm = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: RealPoolCliTransport(
            changan_statuses={b: 200 for b in changan_3}, seats=180, youyi_layout_403=True
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 15),
    )
    assert rc_perm == EXIT_OK
    _ = capsys.readouterr()
    perm_meta = load_meta(isolated_paths)
    assert perm_meta is not None
    assert perm_meta["campuses"]["changan"]["schedule_verified"] is True
    assert perm_meta["campuses"]["changan"]["jwxt_permission_denied"] is False
    assert sum(len(v) for v in perm_meta["campuses"]["changan"]["rooms_by_building"].values()) == 3
    assert perm_meta["campuses"]["youyi"]["schedule_verified"] is False
    assert perm_meta["campuses"]["youyi"]["jwxt_permission_denied"] is True
    assert perm_meta["campuses"]["youyi"]["schedule"] is None
    assert perm_meta["campuses"]["youyi"]["rooms_by_building"] == {}

    # Cold cache + single-building 403 keeps builtin schedule and auto-recovers on next query
    isolated_paths.meta_file.unlink()
    if isolated_paths.rooms_file.exists():
        isolated_paths.rooms_file.unlink()

    def _make_seq_transport(*, single_bldg_403: bool) -> FakeTransport:
        def _get_rooms(_p: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
            bid = (params or {}).get("buildingId")
            if bid == 133:
                if single_bldg_403:
                    raise UpstreamError("single building 403", stage="api_fetch", http_status=403)
                return [{"nameZh": "教西D301", "seatsForLesson": 150, "enabled": True, "virtual": False, "experiment": False}]
            return [{"nameZh": "诚字楼101", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]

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
                        "data": {
                            "countMap": {
                                "6": [{"classroomName": "教西D-301", "unitList": ["3", "4"], "isIdle": True}]
                            }
                        },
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
                "jwxt:get-rooms": _get_rooms,
            },
        )

    rc_cold = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_seq_transport(single_bldg_403=True),
        now_dt=dt_campus(2026, 11, 28, 10, 20),
    )
    assert rc_cold == EXIT_OK
    _ = capsys.readouterr()
    cold_meta = load_meta(isolated_paths)
    assert cold_meta is not None
    assert cold_meta["campuses"]["changan"]["schedule_verified"] is False
    assert cold_meta["campuses"]["changan"]["jwxt_permission_denied"] is False
    assert cold_meta["campuses"]["changan"]["schedule"] is None
    assert cold_meta["campuses"]["changan"]["rooms_by_building"] == {}
    assert cold_meta["campuses"]["youyi"]["schedule_verified"] is True

    # Follow-up normal query after upstream recovers MUST automatically reverify & restore room archive!
    rc_free = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "3-4"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_seq_transport(single_bldg_403=False),
        now_dt=dt_campus(2026, 11, 28, 10, 25),
    )
    assert rc_free == EXIT_OK
    free_doc = json.loads(capsys.readouterr().out)
    assert free_doc["ok"] is True
    assert free_doc["data"]["schedule_verified"] is True
    assert free_doc["data"]["metadata_degraded"] is False
    assert len(free_doc["data"]["rooms"]) == 1
    assert free_doc["data"]["rooms"][0]["seats_for_lesson"] == 150

    healed_meta = load_meta(isolated_paths)
    assert healed_meta is not None
    assert healed_meta["campuses"]["changan"]["schedule_verified"] is True
    assert healed_meta["campuses"]["changan"]["jwxt_permission_denied"] is False
    assert healed_meta["campuses"]["changan"]["schedule"]["startDate"] == "2026-08-31"
    assert healed_meta["campuses"]["changan"]["rooms_by_building"]["教学西楼D座"][0]["seatsForLesson"] == 150

    # Verified cache + sequential fallback [403, 503] preserves verified cache
    healed_bytes = isolated_paths.meta_file.read_bytes()

    def _seq_403_then_503(_p: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        bid = (params or {}).get("buildingId")
        if bid == 147:  # 教学东楼B座 (larger size_hint -> requested first!)
            raise UpstreamError("first building 403", stage="api_fetch", http_status=403)
        if bid == 133:
            raise UpstreamError("second building 503", stage="api_fetch", http_status=503)
        return [{"nameZh": "诚字楼101", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]

    seq_two_bldg = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda path, _p: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else ["教学东楼B座", "教学西楼D座"],
            },
            "idle-classroom:week/{campus}": {"success": True, "code": 200, "data": list(weeks_2026)},
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
            "jwxt:get-buildings": lambda _p, params: (
                [{"id": 125, "nameZh": "诚字楼"}]
                if (params or {}).get("campusId") == 2
                else [{"id": 147, "nameZh": "教学东楼B座"}, {"id": 133, "nameZh": "教学西楼D座"}]
            ),
            "jwxt:get-rooms": _seq_403_then_503,
        },
    )
    rc_seq_err = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: seq_two_bldg,
        now_dt=dt_campus(2026, 11, 28, 10, 30),
    )
    assert rc_seq_err == EXIT_UPSTREAM_ERROR
    seq_err_doc = json.loads(capsys.readouterr().out)
    assert seq_err_doc["diagnostic"]["http_status"] == 403
    assert isolated_paths.meta_file.read_bytes() == healed_bytes


def test_get_rooms_and_get_buildings_non_list_schema_error_preserves_verified_meta(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """HTTP 200 non-list JSON from get-rooms or get-buildings raises schema_parse (exit 20) and preserves verified meta.json; empty [] succeeds."""
    weeks_2026 = [
        {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
        {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
    ]

    def _make_t(*, rooms_payload: Any, bldgs_payload: Any = None) -> FakeTransport:
        return FakeTransport(
            entry_a_get={
                "idle-classroom:building/{campus}": lambda path, _p: {
                    "success": True,
                    "code": 200,
                    "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else ["教学西楼D座"],
                },
                "idle-classroom:week/{campus}": {"success": True, "code": 200, "data": list(weeks_2026)},
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
                "jwxt:get-buildings": lambda _p, params: (
                    bldgs_payload
                    if bldgs_payload is not None and (params or {}).get("campusId") == 3
                    else (
                        [{"id": 125, "nameZh": "诚字楼"}]
                        if (params or {}).get("campusId") == 2
                        else [{"id": 133, "nameZh": "教学西楼D座"}]
                    )
                ),
                "jwxt:get-rooms": lambda _p, params: (
                    rooms_payload
                    if (params or {}).get("buildingId") == 133
                    else [{"nameZh": "诚字楼101", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]
                ),
            },
        )

    # Seed verified meta.json with 1 room
    rc_seed = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_t(
            rooms_payload=[{"nameZh": "教西D301", "seatsForLesson": 120, "enabled": True, "virtual": False, "experiment": False}]
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_seed == EXIT_OK
    _ = capsys.readouterr()
    saved_bytes = isolated_paths.meta_file.read_bytes()

    # Non-list dict from get-rooms -> exit 20 schema_parse, meta untouched
    rc_dict = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_t(rooms_payload={"code": 500, "msg": "busy"}),
        now_dt=dt_campus(2026, 11, 28, 10, 5),
    )
    assert rc_dict == EXIT_UPSTREAM_ERROR
    err_dict = json.loads(capsys.readouterr().out)
    assert err_dict["diagnostic"]["stage"] == "schema_parse"
    assert err_dict["diagnostic"]["endpoint_template"] == "jwxt:get-rooms"
    assert err_dict["diagnostic"]["schema_diff"]["actual_type"] == "dict"
    assert isolated_paths.meta_file.read_bytes() == saved_bytes

    # Non-list from get-buildings -> exit 20 schema_parse, meta untouched
    rc_bldgs_dict = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_t(rooms_payload=[], bldgs_payload={"code": 500}),
        now_dt=dt_campus(2026, 11, 28, 10, 6),
    )
    assert rc_bldgs_dict == EXIT_UPSTREAM_ERROR
    err_bldgs = json.loads(capsys.readouterr().out)
    assert err_bldgs["diagnostic"]["stage"] == "schema_parse"
    assert err_bldgs["diagnostic"]["endpoint_template"] == "jwxt:get-buildings"
    assert isolated_paths.meta_file.read_bytes() == saved_bytes

    # Empty list [] succeeds
    rc_empty = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_t(rooms_payload=[]),
        now_dt=dt_campus(2026, 11, 28, 10, 10),
    )
    assert rc_empty == EXIT_OK
    _ = capsys.readouterr()
    empty_meta = load_meta(isolated_paths)
    assert empty_meta is not None
    assert empty_meta["campuses"]["changan"]["schedule_verified"] is True
    assert empty_meta["campuses"]["changan"]["rooms_by_building"] == {"教学西楼D座": []}

    # Recovery with updated room list persists new seats
    rc_rec = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_t(
            rooms_payload=[{"nameZh": "教西D301", "seatsForLesson": 160, "enabled": True, "virtual": False, "experiment": False}]
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 15),
    )
    assert rc_rec == EXIT_OK
    _ = capsys.readouterr()
    rec_meta = load_meta(isolated_paths)
    assert rec_meta is not None
    assert rec_meta["campuses"]["changan"]["rooms_by_building"]["教学西楼D座"][0]["seatsForLesson"] == 160


def test_browser_evaluate_network_errors_map_to_upstream_error_with_fallback_and_no_leak(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Raw Playwright/JS fetch exceptions in BrowserSession convert to sanitized UpstreamError (exit 20) preserving fallback paths and AppError exit codes."""
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "SIG_NET")
    ctx = AuthContext(
        mode="token",
        token=tok,
        claims=parse_jwt_claims(tok),
        account_hash=hash_account_id("2099000001"),
        session_id="sess-net",
        backend="fake",
    )

    class _ExplodingPage:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def evaluate(self, _script: str, _arg: Any = None) -> Any:
            raise self._exc

    class _NoLockBrowserSession(BrowserSession):
        def __enter__(self) -> BrowserSession:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def _make_session_with_eval_exc(exc: Exception) -> BrowserSession:
        sess = _NoLockBrowserSession(isolated_paths, ctx)
        page = _ExplodingPage(exc)
        sess.ensure_entry_a_ready = lambda force_reauth=False: (page, "tok")  # type: ignore[method-assign]
        sess.ensure_entry_b_ready = lambda: (page, True, "known_target")  # type: ignore[method-assign]
        return sess

    canary_exc = RuntimeError("net::ERR_NAME_NOT_RESOLVED https://idle-classroom.nwpu.edu.cn/api?token=CANARY_NET_SECRET")

    # `rooms sync-meta` with Entry A evaluate failure -> exit 20 UPSTREAM_ERROR, zero leak
    rc_a = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_session_with_eval_exc(canary_exc),
        now_dt=dt_campus(2026, 11, 28, 12, 0),
    )
    assert rc_a == EXIT_UPSTREAM_ERROR
    io_a = capsys.readouterr()
    doc_a = json.loads(io_a.out)
    assert doc_a["error_code"] == "UPSTREAM_ERROR"
    assert doc_a["diagnostic"]["stage"] == "api_fetch"
    assert doc_a["diagnostic"]["endpoint_template"] == "idle-classroom:building/{campus}"
    assert doc_a["diagnostic"]["exception_type"] == "RuntimeError"
    assert "CANARY_NET_SECRET" not in io_a.out and "CANARY_NET_SECRET" not in io_a.err
    assert "CANARY_NET_SECRET" not in isolated_paths.sync_state_file.read_text(encoding="utf-8")

    # Entry B GET & POST evaluate failures convert to UpstreamError
    sess_b = _make_session_with_eval_exc(canary_exc)
    with pytest.raises(UpstreamError) as e_b_get:
        sess_b.entry_b_get_json("/student/ws/room/get-buildings", endpoint_template="jwxt:get-buildings")
    assert e_b_get.value.stage == "api_fetch"
    assert e_b_get.value.endpoint_template == "jwxt:get-buildings"
    assert e_b_get.value.exception_type == "RuntimeError"

    with pytest.raises(UpstreamError) as e_b_post:
        sess_b.entry_b_post_json("/student/ws/room-borrow/free-list", payload={}, endpoint_template="jwxt:free-list")
    assert e_b_post.value.stage == "api_fetch"
    assert e_b_post.value.endpoint_template == "jwxt:free-list"
    assert e_b_post.value.exception_type == "RuntimeError"

    # AppError raised inside evaluate preserves its exit code (10)
    sess_auth = _make_session_with_eval_exc(AuthRequiredError("session expired", stage="api_fetch"))
    with pytest.raises(AuthRequiredError) as e_auth:
        sess_auth.entry_a_get_json("/api/idleclassroom/campus", endpoint_template="idle-classroom:campus")
    assert e_auth.value.exit_code == EXIT_AUTH

    # Pool evaluate crash triggers same-day cache fallback
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-301", seats=120)]}
        ),
    )
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼D座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-28T08:00:00+08:00",  # Same day, expired TTL
            "source": "idle-classroom",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T08:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西D-301", "isIdle": True, "unitList": ["7", "8"]}],
                }
            },
        },
    )
    rc_fb = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: _make_session_with_eval_exc(canary_exc),
        now_dt=dt_campus(2026, 11, 28, 12, 0),
    )
    assert rc_fb == EXIT_OK
    fb_doc = json.loads(capsys.readouterr().out)
    assert fb_doc["data"]["rooms"][0]["room"] == "教西D301"
    assert fb_doc["data"]["rooms"][0]["stale"] is True


def test_reset_browser_invalidates_qr_session_and_preserves_token_mode(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """`system reset-browser` invalidates QR login state while keeping token-mode logged_in=True."""
    # QR mode reset invalidates QR identity and private caches
    qr_hash = hash_account_id("qr-user-1")
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("qr-cookie", encoding="utf-8")
    atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": qr_hash})
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": qr_hash,
            "qr_account_hash": qr_hash,
            "profile_account_hash": qr_hash,
            "auth_mode": "qr",
            "logged_out": False,
            "session_id": "qr-sess-before-reset",
            "verified_token_hash": None,
            "vacation_probe": {"rooms": {}},
            "youyi_season_checked_date": None,
            "recent_errors": [],
        },
    )

    rc_reset_qr = run_cli(["system", "reset-browser"], paths=isolated_paths)
    assert rc_reset_qr == EXIT_OK
    reset_qr_doc = json.loads(capsys.readouterr().out)
    assert any("auth login --qr" in w for w in reset_qr_doc["warnings"])
    assert not isolated_paths.chrome_profile_dir.exists()
    assert not isolated_paths.bus_file.exists()

    st_qr, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_qr["logged_out"] is True
    assert st_qr["auth_mode"] is None
    assert st_qr["qr_account_hash"] is None
    assert st_qr["active_account_hash"] is None
    assert st_qr["session_id"] != "qr-sess-before-reset"

    rc_status_qr = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_status_qr == EXIT_OK
    status_qr_doc = json.loads(capsys.readouterr().out)
    assert status_qr_doc["data"]["auth"]["logged_in"] is False

    rc_auth_qr = run_cli(["rooms", "sync-meta"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_auth_qr == EXIT_AUTH
    _ = capsys.readouterr()

    # Token mode reset wipes chrome-profile only and keeps token login intact
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "RESET_TOK")
    tok_hash = hash_account_id("2099000001")
    kr_backend = FakeCredentialBackend(initial_token=tok)
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("tok-cookie", encoding="utf-8")
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": tok_hash,
            "qr_account_hash": None,
            "profile_account_hash": tok_hash,
            "auth_mode": "token",
            "logged_out": False,
            "session_id": "tok-sess-1",
            "verified_token_hash": None,
            "vacation_probe": {"rooms": {}},
            "youyi_season_checked_date": None,
            "recent_errors": [],
        },
    )

    rc_reset_tok = run_cli(["system", "reset-browser"], paths=isolated_paths)
    assert rc_reset_tok == EXIT_OK
    _ = capsys.readouterr()
    assert not isolated_paths.chrome_profile_dir.exists()

    st_tok, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_tok["logged_out"] is False
    assert st_tok["profile_account_hash"] is None
    assert st_tok["active_account_hash"] == tok_hash

    rc_status_tok = run_cli(["status"], paths=isolated_paths, credential_backend=kr_backend)
    assert rc_status_tok == EXIT_OK
    status_tok_doc = json.loads(capsys.readouterr().out)
    assert status_tok_doc["data"]["auth"]["logged_in"] is True
    assert status_tok_doc["data"]["auth"]["mode"] == "idtoken"


def test_qr_login_clears_old_profile_and_handles_qr_vs_token_timeout(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """interactive_qr_login clears old chrome-profile before launching Chrome and avoids ghost QR login on timeout."""
    import nwpu_campus.browser as browser_mod
    from pathlib import Path
    from nwpu_campus.browser import interactive_qr_login
    from nwpu_campus.errors import AuthRequiredError
    from nwpu_campus.store import default_sync_state

    observed_stale_cookie_at_launch: list[bool] = []

    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 0) -> int:
            return 0

        def kill(self) -> None:
            pass

    class _FakePage:
        url = "https://uis.nwpu.edu.cn/cas/login"

        def goto(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def evaluate(self, *_args: Any, **_kwargs: Any) -> str:
            return ""

    class _FakeContext:
        def new_page(self) -> _FakePage:
            return _FakePage()

    class _FakeBrowser:
        contexts = [_FakeContext()]

        def close(self) -> None:
            pass

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(_url: str) -> _FakeBrowser:
                return _FakeBrowser()

        def stop(self) -> None:
            pass

    class _FakeSyncPlaywright:
        def start(self) -> _FakePw:
            return _FakePw()

    def _fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProc:
        # Must already be wiped BEFORE Chrome spawns!
        observed_stale_cookie_at_launch.append((isolated_paths.chrome_profile_dir / "Cookies").exists())
        return _FakeProc()

    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(browser_mod, "_wait_for_cdp", lambda _port, timeout=15.0: "http://127.0.0.1:9222")
    monkeypatch.setattr(browser_mod.subprocess, "Popen", _fake_popen)
    import playwright.sync_api as pw_sync_api

    monkeypatch.setattr(pw_sync_api, "sync_playwright", lambda: _FakeSyncPlaywright())

    # QR mode timeout clears stale profile and invalidates prior QR session
    qr_hash = hash_account_id("2099000011")
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("old-qr-cookie", encoding="utf-8")
    atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": qr_hash, "trips": []})
    st_qr_init = {
        **default_sync_state(logged_out=False, session_id="qr-old-sess"),
        "active_account_hash": qr_hash,
        "qr_account_hash": qr_hash,
        "profile_account_hash": qr_hash,
        "auth_mode": "qr",
    }
    atomic_write_json(isolated_paths.sync_state_file, st_qr_init)

    with pytest.raises(AuthRequiredError):
        interactive_qr_login(isolated_paths, timeout_seconds=0)
    _ = capsys.readouterr()

    assert observed_stale_cookie_at_launch == [False]
    assert not isolated_paths.bus_file.exists()
    st_after_qr, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after_qr["logged_out"] is True
    assert st_after_qr["auth_mode"] is None
    assert st_after_qr["profile_account_hash"] is None
    assert st_after_qr["session_id"] != "qr-old-sess"

    rc_st_qr = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_st_qr == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["auth"]["logged_in"] is False

    # Token mode timeout clears stale profile while preserving token login
    observed_stale_cookie_at_launch.clear()
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "QR_TOK")
    tok_hash = hash_account_id("2099000001")
    kr_backend = FakeCredentialBackend(initial_token=tok)
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("old-tok-cookie", encoding="utf-8")
    st_tok_init = {
        **default_sync_state(logged_out=False, session_id="tok-old-sess"),
        "active_account_hash": tok_hash,
        "profile_account_hash": tok_hash,
        "auth_mode": "token",
    }
    atomic_write_json(isolated_paths.sync_state_file, st_tok_init)

    with pytest.raises(AuthRequiredError):
        interactive_qr_login(isolated_paths, timeout_seconds=0)
    _ = capsys.readouterr()

    assert observed_stale_cookie_at_launch == [False]
    st_after_tok, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after_tok["logged_out"] is False
    assert st_after_tok["profile_account_hash"] is None
    assert st_after_tok["active_account_hash"] == tok_hash

    rc_st_tok = run_cli(["status"], paths=isolated_paths, credential_backend=kr_backend)
    assert rc_st_tok == EXIT_OK
    tok_doc = json.loads(capsys.readouterr().out)["data"]["auth"]
    assert tok_doc["logged_in"] is True
    assert tok_doc["mode"] == "idtoken"


def _spawn_sleep_process(extra_args: list[str]) -> Any:
    """Spawn a sleeping Python decoy and wait until execve completes so /proc/<pid>/cmdline reflects extra_args."""
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)", *extra_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == b"ready"
    proc.stdout.close()
    return proc


@pytest.mark.skipif(os.name != "posix", reason="POSIX SingletonLock / SIGTERM semantics")
def test_reap_orphan_chrome_dual_flag_boundaries_and_failure_modes(
    isolated_paths: AppPaths, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dual-flag orphan identification, space-containing paths, Linux argv vs macOS/BSD ps text, unreadable cmdline, and termination failure."""
    import os
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path

    import nwpu_campus.paths as paths_mod
    from nwpu_campus.paths import _classify_process_ownership, reap_orphan_chrome

    host = socket.gethostname()
    profile_dir = isolated_paths.chrome_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    real_kill = os.kill
    sent_signals: list[tuple[int, int]] = []

    def _spy_kill(pid: int, sig: int) -> None:
        if sig != 0:
            sent_signals.append((pid, sig))
        real_kill(pid, sig)

    def _spawn(extra_args: list[str]) -> subprocess.Popen[bytes]:
        return _spawn_sleep_process(extra_args)

    # Unit-check Linux NUL-split argv and macOS/BSD joined-text classification
    p_norm = Path("/tmp/nwpu-prof/chrome-profile")
    p_space = Path("/tmp/nwpu prof dir/chrome-profile")
    assert _classify_process_ownership(["chrome", f"--user-data-dir={p_norm}", "--remote-debugging-port=54321"], None, p_norm) == "orphan"
    assert _classify_process_ownership(["chrome", f"--user-data-dir={p_space}", "--remote-debugging-port=54321"], None, p_space) == "orphan"
    assert _classify_process_ownership(["python", f"--user-data-dir={p_norm}"], None, p_norm) == "uncertain"
    assert _classify_process_ownership(["python", f"--user-data-dir={p_norm}", "--remote-debugging-port=0"], None, p_norm) == "uncertain"
    assert _classify_process_ownership(["python", f"--user-data-dir={p_norm}", "--remote-debugging-port=70000"], None, p_norm) == "uncertain"
    assert _classify_process_ownership(["stat", f"{p_norm}/Default"], None, p_norm) == "unrelated"
    assert _classify_process_ownership(["chrome", f"--user-data-dir={p_norm}-other", "--remote-debugging-port=54321"], None, p_norm) == "unrelated"
    assert _classify_process_ownership(["chrome", f"--user-data-dir={p_norm}/sub", "--remote-debugging-port=54321"], None, p_norm) == "unrelated"
    assert _classify_process_ownership(["chrome", f"--user-data-dir={p_norm} backup", "--remote-debugging-port=54321"], None, p_norm) == "unrelated"

    assert _classify_process_ownership(None, f"Chrome --user-data-dir={p_norm} --remote-debugging-port=54321 --no-first-run", p_norm) == "orphan"
    assert _classify_process_ownership(None, f"Chrome --user-data-dir={p_space} --remote-debugging-port=54321 --no-first-run", p_space) == "orphan"
    assert _classify_process_ownership(None, f"Chrome --remote-debugging-port=54321 --user-data-dir={p_norm}", p_norm) == "orphan"
    assert _classify_process_ownership(None, f"python --user-data-dir={p_norm}", p_norm) == "uncertain"
    assert _classify_process_ownership(None, f"python --user-data-dir={p_norm} --remote-debugging-port=0", p_norm) == "uncertain"
    assert _classify_process_ownership(None, f"stat {p_norm}/Default", p_norm) == "unrelated"
    assert _classify_process_ownership(None, f"Chrome --user-data-dir={p_norm}-other --remote-debugging-port=54321", p_norm) == "unrelated"
    assert _classify_process_ownership(None, f"Chrome --user-data-dir={p_norm}/sub --remote-debugging-port=54321", p_norm) == "unrelated"
    assert _classify_process_ownership(None, f"Chrome --user-data-dir={p_norm} backup --remote-debugging-port=54321", p_norm) == "uncertain"

    # Positive: dual-flag decoy terminated and Singleton* cleaned
    orphan = _spawn([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54321"])
    try:
        os.symlink(f"{host}-{orphan.pid}", profile_dir / "SingletonLock")
        (profile_dir / "SingletonSocket").write_text("", encoding="utf-8")
        (profile_dir / "SingletonCookie").write_text("", encoding="utf-8")
        assert reap_orphan_chrome(profile_dir, terminate_timeout=2.0) is True
        assert orphan.wait(timeout=3.0) != 0
        assert not os.path.islink(profile_dir / "SingletonLock")
        assert not (profile_dir / "SingletonSocket").exists()
        assert not (profile_dir / "SingletonCookie").exists()
    finally:
        if orphan.poll() is None:
            orphan.kill()
            orphan.wait(timeout=2.0)

    # Positive: profile path containing spaces
    spaced_profile = tmp_path / "chrome profile with space" / "chrome-profile"
    spaced_profile.mkdir(parents=True, exist_ok=True)
    spaced_orphan = _spawn([f"--user-data-dir={spaced_profile}", "--remote-debugging-port=54322", "--no-first-run"])
    try:
        os.symlink(f"{host}-{spaced_orphan.pid}", spaced_profile / "SingletonLock")
        assert reap_orphan_chrome(spaced_profile, terminate_timeout=2.0) is True
        assert spaced_orphan.wait(timeout=3.0) != 0
        assert not os.path.islink(spaced_profile / "SingletonLock")
    finally:
        if spaced_orphan.poll() is None:
            spaced_orphan.kill()
            spaced_orphan.wait(timeout=2.0)

    # Positive: different hostname (DHCP rename) with both flags still reaped
    renamed_orphan = _spawn([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54323"])
    try:
        os.symlink(f"other-host.invalid-{renamed_orphan.pid}", profile_dir / "SingletonLock")
        assert reap_orphan_chrome(profile_dir, terminate_timeout=2.0) is True
        assert renamed_orphan.wait(timeout=3.0) != 0
        assert not os.path.islink(profile_dir / "SingletonLock")
    finally:
        if renamed_orphan.poll() is None:
            renamed_orphan.kill()
            renamed_orphan.wait(timeout=2.0)

    # Negative (unrelated): sibling/sub paths -> no signal, lock cleaned
    monkeypatch.setattr(paths_mod.os, "kill", _spy_kill)
    for unrelated_args in (
        [f"{profile_dir}/Default"],
        [f"--user-data-dir={profile_dir}-other", "--remote-debugging-port=54324"],
        [f"--user-data-dir={profile_dir}/sub", "--remote-debugging-port=54325"],
    ):
        sent_signals.clear()
        proc = _spawn(unrelated_args)
        try:
            os.symlink(f"{host}-{proc.pid}", profile_dir / "SingletonLock")
            assert reap_orphan_chrome(profile_dir, terminate_timeout=1.0) is False
            assert sent_signals == []
            assert proc.poll() is None
            assert not os.path.islink(profile_dir / "SingletonLock")
        finally:
            proc.terminate()
            proc.wait(timeout=3.0)

    # Negative (uncertain): missing debug port or space-ambiguous path -> no signal, raises UpstreamError
    for uncertain_args in (
        [f"--user-data-dir={profile_dir}"],
        [f"--user-data-dir={profile_dir} backup", "--remote-debugging-port=54326"],
    ):
        sent_signals.clear()
        proc = _spawn(uncertain_args)
        try:
            os.symlink(f"{host}-{proc.pid}", profile_dir / "SingletonLock")
            if os.path.isdir("/proc") and "backup" in uncertain_args[0]:
                # On Linux /proc NUL-split unambiguously distinguishes `<profile> backup` as unrelated -> still NO signal
                assert reap_orphan_chrome(profile_dir, terminate_timeout=1.0) is False
            else:
                with pytest.raises(UpstreamError) as exc_info:
                    reap_orphan_chrome(profile_dir, terminate_timeout=1.0)
                assert exc_info.value.stage == "browser_launch"
                assert "reset-browser" not in (exc_info.value.hint or "")
                assert os.path.islink(profile_dir / "SingletonLock")
            assert sent_signals == []
            assert proc.poll() is None
        finally:
            (profile_dir / "SingletonLock").unlink(missing_ok=True)
            proc.terminate()
            proc.wait(timeout=3.0)

    # Negative: dead PID -> stale lock cleaned
    sent_signals.clear()
    short = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = short.pid
    short.wait(timeout=3.0)
    os.symlink(f"{host}-{dead_pid}", profile_dir / "SingletonLock")
    assert reap_orphan_chrome(profile_dir, terminate_timeout=1.0) is False
    assert sent_signals == []
    assert not os.path.islink(profile_dir / "SingletonLock")

    # Negative: unreadable cmdline on live PID -> no signal, raises UpstreamError
    sent_signals.clear()
    alive = _spawn(["--opaque-proc"])
    try:
        os.symlink(f"{host}-{alive.pid}", profile_dir / "SingletonLock")
        with monkeypatch.context() as m:
            m.setattr(paths_mod, "_read_process_cmdline_info", lambda _pid: (None, None))
            with pytest.raises(UpstreamError) as unreadable_exc:
                reap_orphan_chrome(profile_dir, terminate_timeout=1.0)
        assert unreadable_exc.value.stage == "browser_launch"
        assert "reset-browser" not in (unreadable_exc.value.hint or "")
        assert sent_signals == []
        assert alive.poll() is None
        assert os.path.islink(profile_dir / "SingletonLock")
    finally:
        (profile_dir / "SingletonLock").unlink(missing_ok=True)
        alive.terminate()
        alive.wait(timeout=3.0)

    # Termination ineffective -> lock preserved, raises UpstreamError
    stubborn = _spawn([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54327"])
    try:
        os.symlink(f"{host}-{stubborn.pid}", profile_dir / "SingletonLock")
        with monkeypatch.context() as m:
            m.setattr(paths_mod.os, "kill", lambda _pid, _sig: None)
            m.setattr(paths_mod, "_is_pid_running", lambda _pid: True)
            m.setattr(paths_mod.time, "sleep", lambda _s: None)
            t_vals = iter([0.0, 10.0, 10.0, 20.0])
            m.setattr(paths_mod.time, "monotonic", lambda: next(t_vals, 30.0))
            with pytest.raises(UpstreamError) as fail_exc:
                reap_orphan_chrome(profile_dir, terminate_timeout=0.1)
        assert fail_exc.value.stage == "browser_launch"
        assert "reset-browser" not in (fail_exc.value.hint or "")
        assert os.path.islink(profile_dir / "SingletonLock")
        assert stubborn.poll() is None
    finally:
        (profile_dir / "SingletonLock").unlink(missing_ok=True)
        stubborn.terminate()
        stubborn.wait(timeout=3.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX SingletonLock fallback scan")
def test_malformed_singleton_lock_fallback_scan(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed SingletonLock triggers dual-flag process scan; kills orphan, raises on uncertain, cleans lock only if none found."""
    import os
    import socket
    import subprocess
    import sys

    import nwpu_campus.paths as paths_mod
    from nwpu_campus.browser import reset_browser_profile
    from nwpu_campus.paths import reap_orphan_chrome

    host = socket.gethostname()
    profile_dir = isolated_paths.chrome_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    # Malformed lock with no matching process -> lock cleaned, returns False
    sent_signals: list[tuple[int, int]] = []
    real_kill = os.kill

    def _spy_kill(pid: int, sig: int) -> None:
        if sig != 0:
            sent_signals.append((pid, sig))
        real_kill(pid, sig)

    monkeypatch.setattr(paths_mod.os, "kill", _spy_kill)
    for bad_target in ("garbage-no-pid", f"{host}-1", f"{host}-{os.getpid()}"):
        sent_signals.clear()
        os.symlink(bad_target, profile_dir / "SingletonLock")
        assert reap_orphan_chrome(profile_dir, terminate_timeout=1.0) is False
        assert sent_signals == []
        assert not os.path.islink(profile_dir / "SingletonLock")
    monkeypatch.setattr(paths_mod.os, "kill", real_kill)

    # Corrupt lock with live dual-flag decoy -> reaps decoy then wipes profile
    decoy = _spawn_sleep_process([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54330"])
    try:
        os.symlink("garbage-corrupt-lock", profile_dir / "SingletonLock")
        (profile_dir / "Cookies").write_text("dummy", encoding="utf-8")
        reset_browser_profile(isolated_paths)
        assert decoy.wait(timeout=3.0) != 0
        assert not profile_dir.exists()
    finally:
        if decoy.poll() is None:
            decoy.kill()
            decoy.wait(timeout=2.0)

    # Corrupt lock with live uncertain process -> no signal, raises UpstreamError, preserves dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    uncertain = _spawn_sleep_process([f"--user-data-dir={profile_dir}"])
    try:
        os.symlink("garbage-corrupt-lock", profile_dir / "SingletonLock")
        (profile_dir / "Cookies").write_text("keep-me", encoding="utf-8")
        with pytest.raises(UpstreamError) as exc_info:
            reset_browser_profile(isolated_paths)
        assert exc_info.value.stage == "browser_launch"
        assert "reset-browser" not in (exc_info.value.hint or "")
        assert uncertain.poll() is None
        assert os.path.islink(profile_dir / "SingletonLock")
        assert (profile_dir / "Cookies").exists()
    finally:
        (profile_dir / "SingletonLock").unlink(missing_ok=True)
        uncertain.terminate()
        uncertain.wait(timeout=3.0)

    # Corrupt lock with both orphan and uncertain process -> reaps orphan, leaves uncertain, raises UpstreamError
    decoy2 = _spawn_sleep_process([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54332"])
    uncertain2 = _spawn_sleep_process([f"--user-data-dir={profile_dir}"])
    try:
        os.symlink("garbage-corrupt-lock", profile_dir / "SingletonLock")
        with pytest.raises(UpstreamError) as mixed_exc:
            reset_browser_profile(isolated_paths)
        assert mixed_exc.value.stage == "browser_launch"
        assert decoy2.wait(timeout=3.0) != 0
        assert uncertain2.poll() is None
        assert os.path.islink(profile_dir / "SingletonLock")
        assert (profile_dir / "Cookies").exists()
    finally:
        (profile_dir / "SingletonLock").unlink(missing_ok=True)
        if decoy2.poll() is None:
            decoy2.kill()
            decoy2.wait(timeout=2.0)
        uncertain2.terminate()
        uncertain2.wait(timeout=3.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphan reaping across entry points")
def test_entry_points_reap_orphan_on_logout_switch_and_fail_closed(
    isolated_paths: AppPaths,
) -> None:
    """Live dual-flag orphan is reaped before wiping chrome-profile on logout, token login switch, and corrupt sync_state recovery."""
    import os
    import socket
    import subprocess
    import sys

    from nwpu_campus.auth import commit_account_switch, perform_logout
    from nwpu_campus.store import default_sync_state

    host = socket.gethostname()
    profile_dir = isolated_paths.chrome_profile_dir

    def _setup_live_orphan() -> subprocess.Popen[bytes]:
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "Cookies").write_text("active-cookie", encoding="utf-8")
        proc = _spawn_sleep_process([f"--user-data-dir={profile_dir}", "--remote-debugging-port=54331"])
        os.symlink(f"{host}-{proc.pid}", profile_dir / "SingletonLock")
        return proc

    # perform_logout: reaps orphan, deletes profile, deletes token
    old_tok = make_fake_jwt("2099000001", FUTURE_EXP, "LOGOUT_TOK")
    old_hash = hash_account_id("2099000001")
    backend = FakeCredentialBackend(initial_token=old_tok)
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="logout-sess"),
            "active_account_hash": old_hash,
            "profile_account_hash": old_hash,
            "auth_mode": "token",
        },
    )
    orphan_logout = _setup_live_orphan()
    try:
        res, warns = perform_logout(isolated_paths, credential_backend=backend, env={})
        assert res["logged_out"] is True
        assert warns == []
        assert orphan_logout.wait(timeout=3.0) != 0
        assert not profile_dir.exists()
        assert backend.get_token() is None
    finally:
        if orphan_logout.poll() is None:
            orphan_logout.kill()
            orphan_logout.wait(timeout=2.0)

    # Token login account switch: reaps orphan, wipes old profile, saves new identity
    new_tok = make_fake_jwt("2099000002", FUTURE_EXP, "NEW_LOGIN_TOK")
    new_hash = hash_account_id("2099000002")
    backend2 = FakeCredentialBackend(initial_token=old_tok)
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="switch-sess"),
            "active_account_hash": old_hash,
            "profile_account_hash": old_hash,
            "auth_mode": "token",
        },
    )
    orphan_switch = _setup_live_orphan()
    try:
        final_st = commit_account_switch(
            isolated_paths,
            account_hash=new_hash,
            auth_mode="token",
            token=new_tok,
            credential_backend=backend2,
        )
        assert orphan_switch.wait(timeout=3.0) != 0
        assert not profile_dir.exists()
        assert backend2.get_token() == new_tok
        assert final_st["active_account_hash"] == new_hash
        assert final_st["logged_out"] is False
    finally:
        if orphan_switch.poll() is None:
            orphan_switch.kill()
            orphan_switch.wait(timeout=2.0)

    # Corrupt sync_state fail-closed recovery: reaps orphan, invalidates identity, wipes profile
    isolated_paths.sync_state_file.write_text("{corrupt-json", encoding="utf-8")
    orphan_fc = _setup_live_orphan()
    try:
        st_fc, warns_fc = load_sync_state(isolated_paths, allow_write=True)
        assert orphan_fc.wait(timeout=3.0) != 0
        assert not profile_dir.exists()
        assert st_fc["logged_out"] is True
        assert st_fc["active_account_hash"] is None
        assert warns_fc
    finally:
        if orphan_fc.poll() is None:
            orphan_fc.kill()
            orphan_fc.wait(timeout=2.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX orphan failure paths across entry points")
def test_entry_points_failure_paths_preserve_state_and_logout_deletes_token(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When an orphan is uncertain/unkillable, reset/launch/QR/switches abort before destructive steps; logout still invalidates state, deletes token, and warns."""
    import os
    import socket
    import subprocess
    import sys
    from pathlib import Path

    import nwpu_campus.browser as browser_mod
    from nwpu_campus.auth import commit_account_switch, perform_logout
    from nwpu_campus.browser import interactive_qr_login, reset_browser_profile
    from nwpu_campus.store import default_sync_state

    host = socket.gethostname()
    profile_dir = isolated_paths.chrome_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "Cookies").write_text("still-in-use", encoding="utf-8")

    # Controlled uncertain process (profile flag only, NO debugging port) -> never signaled, always raises UpstreamError
    uncertain = _spawn_sleep_process([f"--user-data-dir={profile_dir}"])
    popen_calls: list[Any] = []
    real_popen = subprocess.Popen

    def _spy_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and "fake-chrome" in str(cmd[0]):
            popen_calls.append(list(cmd))
            raise AssertionError("Chrome Popen must not be invoked when orphan cleanup fails")
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(subprocess, "Popen", _spy_popen)

    try:
        os.symlink(f"{host}-{uncertain.pid}", profile_dir / "SingletonLock")

        old_tok = make_fake_jwt("2099000001", FUTURE_EXP, "OLD_TOK")
        new_tok = make_fake_jwt("2099000002", FUTURE_EXP, "NEW_TOK")
        old_hash = hash_account_id("2099000001")
        new_hash = hash_account_id("2099000002")

        def _seed_old_account(mode: str = "token") -> None:
            atomic_write_json(
                isolated_paths.bus_file,
                {"schema_version": SCHEMA_VERSION, "account_hash": old_hash, "trips": ["keep"]},
            )
            atomic_write_json(
                isolated_paths.sync_state_file,
                {
                    **default_sync_state(logged_out=False, session_id="old-sess"),
                    "active_account_hash": old_hash,
                    "qr_account_hash": old_hash if mode == "qr" else None,
                    "profile_account_hash": old_hash,
                    "auth_mode": mode,
                },
            )

        # reset_browser_profile keeps profile and lock
        _seed_old_account("token")
        with pytest.raises(UpstreamError) as reset_exc:
            reset_browser_profile(isolated_paths)
        assert reset_exc.value.stage == "browser_launch"
        assert "reset-browser" not in (reset_exc.value.hint or "")
        assert (profile_dir / "Cookies").exists()
        assert os.path.islink(profile_dir / "SingletonLock")

        # BrowserSession._ensure_browser_started fails before Popen
        auth_ctx = AuthContext(mode="token", account_hash=old_hash, session_id="old-sess", token=old_tok, claims=parse_jwt_claims(old_tok), backend="fake")
        with pytest.raises(UpstreamError) as sess_exc:
            with BrowserSession(isolated_paths, auth_ctx) as sess:
                sess._ensure_browser_started()
        assert sess_exc.value.stage == "browser_launch"
        assert popen_calls == []
        assert os.path.islink(profile_dir / "SingletonLock")

        # interactive_qr_login fails before invalidating prior QR session or cache
        _seed_old_account("qr")
        with pytest.raises(UpstreamError) as qr_exc:
            interactive_qr_login(isolated_paths, timeout_seconds=1)
        assert qr_exc.value.stage == "browser_launch"
        assert popen_calls == []
        st_qr, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_qr["logged_out"] is False
        assert st_qr["auth_mode"] == "qr"
        assert st_qr["qr_account_hash"] == old_hash
        assert isolated_paths.bus_file.exists() and json.loads(isolated_paths.bus_file.read_text(encoding="utf-8"))["trips"] == ["keep"]

        # commit_account_switch fails before touching sync_state, cache, or token
        _seed_old_account("token")
        kr_commit = FakeCredentialBackend(initial_token=old_tok)
        with pytest.raises(UpstreamError) as commit_exc:
            commit_account_switch(
                isolated_paths,
                account_hash=new_hash,
                auth_mode="token",
                token=new_tok,
                credential_backend=kr_commit,
            )
        assert commit_exc.value.stage == "browser_launch"
        st_commit, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_commit["active_account_hash"] == old_hash
        assert st_commit["session_id"] == "old-sess"
        assert kr_commit.get_token() == old_tok
        assert isolated_paths.bus_file.exists() and json.loads(isolated_paths.bus_file.read_text(encoding="utf-8"))["trips"] == ["keep"]

        # Env-token account switch fails before clearing caches or writing identity
        _seed_old_account("token")
        with pytest.raises(UpstreamError) as env_exc:
            resolve_auth(
                isolated_paths,
                credential_backend=FakeCredentialBackend(initial_token=old_tok),
                verifier=lambda _t: new_hash,
                env={"NWPU_CAMPUS_IDTOKEN": new_tok},
                now=dt_campus(2026, 12, 1, 12, 0),
            )
        assert env_exc.value.stage == "browser_launch"
        st_env, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_env["active_account_hash"] == old_hash
        assert st_env["session_id"] == "old-sess"
        bus_env = json.loads(isolated_paths.bus_file.read_text(encoding="utf-8"))
        assert bus_env["trips"] == ["keep"]

        # Keychain re-bind account switch fails before clearing caches or writing identity
        _seed_old_account("token")
        with pytest.raises(UpstreamError) as kr_exc:
            resolve_auth(
                isolated_paths,
                credential_backend=FakeCredentialBackend(initial_token=new_tok),
                env={},
                now=dt_campus(2026, 12, 1, 12, 0),
            )
        assert kr_exc.value.stage == "browser_launch"
        st_kr, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_kr["active_account_hash"] == old_hash
        assert st_kr["session_id"] == "old-sess"
        bus_kr = json.loads(isolated_paths.bus_file.read_text(encoding="utf-8"))
        assert bus_kr["trips"] == ["keep"]

        # perform_logout still persists logged_out, deletes token, and warns
        _seed_old_account("token")
        kr_logout = FakeCredentialBackend(initial_token=old_tok)
        res_out, warns_out = perform_logout(isolated_paths, credential_backend=kr_logout, env={})
        assert res_out["logged_out"] is True
        assert kr_logout.get_token() is None
        st_out, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_out["logged_out"] is True
        assert st_out["active_account_hash"] is None
        assert any("后台" in w or "浏览器" in w for w in warns_out)
        assert all("reset-browser" not in w for w in warns_out)
        assert (profile_dir / "Cookies").exists()
        assert os.path.islink(profile_dir / "SingletonLock")

        # Corrupt sync_state persists logged_out=True before raising browser_launch
        isolated_paths.sync_state_file.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(UpstreamError) as fc_exc:
            load_sync_state(isolated_paths, allow_write=True)
        assert fc_exc.value.stage == "browser_launch"
        st_fc_after, _ = load_sync_state(isolated_paths, allow_write=False)
        assert st_fc_after["logged_out"] is True
        assert st_fc_after["active_account_hash"] is None
        assert (profile_dir / "Cookies").exists()
        assert os.path.islink(profile_dir / "SingletonLock")
        assert uncertain.poll() is None
    finally:
        (profile_dir / "SingletonLock").unlink(missing_ok=True)
        uncertain.terminate()
        uncertain.wait(timeout=3.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGTERM handling")
def test_cli_main_sigterm_runs_cleanup_and_exits_143_without_json_or_errors(
    isolated_paths: AppPaths, tmp_path: Any
) -> None:
    """cli.main() translates SIGTERM to SystemExit(143) with cleanup and no JSON/errors; run_cli() leaves caller signal handlers intact."""
    import os
    import signal
    import subprocess
    import sys
    import time

    # run_cli() must not alter the caller's SIGTERM handler
    before_handler = signal.getsignal(signal.SIGTERM)
    rc_status = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_status == EXIT_OK
    assert signal.getsignal(signal.SIGTERM) is before_handler

    # Subprocess cli.main() handles SIGTERM inside `with BrowserSession:`
    ready_marker = tmp_path / "ready.txt"
    cleanup_marker = tmp_path / "cleaned.txt"
    script = f"""
import sys, time
from pathlib import Path
import nwpu_campus.cli as cli_mod
from nwpu_campus.auth import AuthContext, hash_account_id

class _FakeSession:
    def __init__(self, *_a, **_kw):
        pass
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        Path({str(cleanup_marker)!r}).write_text("cleaned", encoding="utf-8")
    def entry_a_get_json(self, *_a, **_kw):
        Path({str(ready_marker)!r}).write_text("ready", encoding="utf-8")
        time.sleep(30)
        return {{}}

cli_mod.resolve_auth = lambda *_a, **_kw: (
    AuthContext(
        mode="token",
        account_hash=hash_account_id("2099000001"),
        session_id="sig-sess",
        token=None,
        claims=None,
        backend="keyring",
    ),
    [],
)
cli_mod.BrowserSession = _FakeSession
sys.argv = ["nwpu-campus", "rooms", "sync-meta"]
sys.exit(cli_mod.main())
"""
    env = {
        **os.environ,
        "NWPU_CAMPUS_DATA_DIR": str(isolated_paths.data_dir),
        "NWPU_CAMPUS_CACHE_DIR": str(isolated_paths.cache_dir),
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if ready_marker.exists():
                break
            time.sleep(0.05)
        assert ready_marker.exists(), "child did not enter BrowserSession in time"

        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 128 + signal.SIGTERM
        assert cleanup_marker.exists() and cleanup_marker.read_text(encoding="utf-8") == "cleaned"
        assert out == ""
        assert err == ""
        assert not isolated_paths.sync_state_file.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


def test_browser_launch_uses_nonzero_port_without_automation_controlled_flag(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BrowserSession and interactive_qr_login reap orphans before Popen, use a non-zero debugging port, and omit AutomationControlled."""
    from pathlib import Path

    import nwpu_campus.browser as browser_mod
    from nwpu_campus.store import default_sync_state

    assert not hasattr(browser_mod, "DEVTOOLS_ACTIVE_PORT_FILE")
    picked = browser_mod._pick_free_port()
    assert 1 <= picked <= 65535

    acc_hash = hash_account_id("2099000001")
    st = {
        **default_sync_state(logged_out=False, session_id="port-sess"),
        "active_account_hash": acc_hash,
        "profile_account_hash": acc_hash,
        "auth_mode": "token",
    }
    atomic_write_json(isolated_paths.sync_state_file, st)

    events: list[str] = []
    captured_cmds: list[list[str]] = []
    waited_ports: list[int] = []

    class _DummyProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 0) -> int:
            return 0

        def kill(self) -> None:
            pass

    def _fake_reap(_p: Path, **_kw: Any) -> bool:
        events.append("reap")
        return False

    def _fake_popen(cmd: list[str], **_kw: Any) -> _DummyProc:
        events.append("popen")
        captured_cmds.append(list(cmd))
        return _DummyProc()

    def _fail_wait(port: int, timeout: float = 15.0) -> str:
        waited_ports.append(port)
        raise UpstreamError("timeout", stage="browser_launch", exception_type="TimeoutError")

    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(browser_mod, "reap_orphan_chrome", _fake_reap)
    import nwpu_campus.store as store_mod

    monkeypatch.setattr(store_mod, "reap_orphan_chrome", _fake_reap)
    monkeypatch.setattr(browser_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(browser_mod, "_wait_for_cdp", _fail_wait)

    def _assert_clean_port_flags(cmd: list[str], expected_port: int) -> None:
        assert f"--remote-debugging-port={expected_port}" in cmd
        assert expected_port > 0
        assert "--remote-debugging-port=0" not in cmd
        assert "--disable-blink-features=AutomationControlled" not in cmd

    # BrowserSession._ensure_browser_started
    auth_ctx = AuthContext(
        mode="token",
        account_hash=acc_hash,
        session_id="port-sess",
        token=None,
        claims=None,
        backend="keyring",
    )
    with pytest.raises(UpstreamError) as launch_exc:
        with BrowserSession(isolated_paths, auth_ctx) as sess:
            sess._ensure_browser_started()
    assert launch_exc.value.stage == "browser_launch"
    assert events == ["reap", "popen"]
    assert len(waited_ports) == 1
    _assert_clean_port_flags(captured_cmds[0], waited_ports[0])

    # interactive_qr_login
    events.clear()
    captured_cmds.clear()
    waited_ports.clear()
    with pytest.raises(UpstreamError) as qr_exc:
        browser_mod.interactive_qr_login(isolated_paths, timeout_seconds=1)
    assert qr_exc.value.stage == "browser_launch"
    assert "popen" in events and "reap" in events[: events.index("popen")]
    assert len(waited_ports) == 1
    _assert_clean_port_flags(captured_cmds[0], waited_ports[0])


def test_wait_for_cdp_bypasses_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """_wait_for_cdp probes 127.0.0.1 directly even when HTTP_PROXY/ALL_PROXY point to a dead proxy."""
    import http.server
    import threading
    import urllib.request

    import nwpu_campus.browser as browser_mod

    version_requested = threading.Event()

    class _CdpVersionHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/json/version":
                version_requested.set()
                body = b'{"Browser":"Chrome/Test","webSocketDebuggerUrl":"ws://127.0.0.1/devtools/browser/test"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _CdpVersionHandler)
    port = int(server.server_address[1])
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    try:
        monkeypatch.setattr(urllib.request, "_opener", None)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("all_proxy", "http://127.0.0.1:1")
        assert browser_mod._wait_for_cdp(port, timeout=3.0) == f"http://127.0.0.1:{port}"
        assert version_requested.is_set()
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3.0)
    assert not th.is_alive()


def test_token_mode_clears_unowned_profile_after_qr_timeout_and_preserves_owned_sessions(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Token mode clears unowned/stale chrome-profile before launch while matching token and QR sessions reuse it."""
    from pathlib import Path

    import nwpu_campus.browser as browser_mod
    import nwpu_campus.store as store_mod
    from nwpu_campus.browser import interactive_qr_login, prepare_profile_before_launch
    from nwpu_campus.errors import AuthRequiredError
    from nwpu_campus.store import default_sync_state

    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "TOK_QR_A")
    hash_a = hash_account_id("2099000001")
    hash_q = hash_account_id("2099000099")
    qr_marker = isolated_paths.chrome_profile_dir / "qr_scan_marker"

    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 0) -> int:
            return 0

        def kill(self) -> None:
            pass

    class _FakePage:
        url = "https://uis.nwpu.edu.cn/cas/login"

        def goto(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def evaluate(self, *_args: Any, **_kwargs: Any) -> str:
            return ""

    class _FakeContext:
        def new_page(self) -> _FakePage:
            return _FakePage()

    class _FakeBrowser:
        contexts = [_FakeContext()]

        def close(self) -> None:
            pass

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(_url: str) -> _FakeBrowser:
                return _FakeBrowser()

        def stop(self) -> None:
            pass

    class _FakeSyncPlaywright:
        def start(self) -> _FakePw:
            return _FakePw()

    def _popen_writes_marker(*_args: Any, **_kwargs: Any) -> _FakeProc:
        isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        qr_marker.write_text("scan-leftover", encoding="utf-8")
        return _FakeProc()

    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(browser_mod, "_wait_for_cdp", lambda _port, timeout=15.0: "http://127.0.0.1:9222")
    monkeypatch.setattr(browser_mod.subprocess, "Popen", _popen_writes_marker)
    import playwright.sync_api as pw_sync_api

    monkeypatch.setattr(pw_sync_api, "sync_playwright", lambda: _FakeSyncPlaywright())

    # Token A active -> QR timeout preserves token A and cleans marker on exit
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    with pytest.raises(AuthRequiredError):
        interactive_qr_login(isolated_paths, timeout_seconds=0)
    _ = capsys.readouterr()
    st_after, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after["logged_out"] is False
    assert st_after["active_account_hash"] == hash_a
    assert st_after["profile_account_hash"] is None
    assert not qr_marker.exists()

    # Even if timeout cleanup failed or process was killed leaving marker with profile_account_hash=None, next token launch wipes it
    real_rmtree = store_mod.shutil.rmtree
    block_cleanup = [True]

    def _fail_once_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        if block_cleanup[0]:
            raise PermissionError("busy during qr exit")
        real_rmtree(path, *args, **kwargs)

    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    with monkeypatch.context() as mp:
        # Allow initial pre-scan clear, fail post-timeout cleanup so marker remains on disk
        calls = [0]

        def _fail_second_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
            calls[0] += 1
            if calls[0] >= 2:
                _fail_once_rmtree(path, *args, **kwargs)
                return
            real_rmtree(path, *args, **kwargs)

        mp.setattr(store_mod.shutil, "rmtree", _fail_second_rmtree)
        isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        with pytest.raises(AuthRequiredError):
            interactive_qr_login(isolated_paths, timeout_seconds=0)
    _ = capsys.readouterr()
    assert qr_marker.exists()

    ctx_a = AuthContext(mode="token", account_hash=hash_a, session_id="sess-a", token=tok_a, claims=parse_jwt_claims(tok_a), backend="keyring")
    prepare_profile_before_launch(isolated_paths, ctx_a)
    assert not qr_marker.exists()

    # Matching token session reuses existing profile
    tok_marker = isolated_paths.chrome_profile_dir / "tok_owned_marker"
    tok_marker.write_text("keep-tok", encoding="utf-8")
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    prepare_profile_before_launch(isolated_paths, ctx_a)
    assert tok_marker.exists()

    # Matching QR session reuses existing profile
    qr_owned = isolated_paths.chrome_profile_dir / "qr_owned_marker"
    qr_owned.write_text("keep-qr", encoding="utf-8")
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-q"),
            "active_account_hash": hash_q,
            "qr_account_hash": hash_q,
            "profile_account_hash": hash_q,
            "auth_mode": "qr",
        },
    )
    ctx_q = AuthContext(mode="qr", account_hash=hash_q, session_id="sess-q", token=None, claims=None, backend="qr")
    prepare_profile_before_launch(isolated_paths, ctx_q)
    assert qr_owned.exists()


def test_profile_deletion_failure_warns_on_logout_and_blocks_switch_or_launch(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Busy or partially-deleted chrome-profile warns on logout, still deletes token, and blocks claiming profile for a new account."""
    from pathlib import Path

    import nwpu_campus.browser as browser_mod
    import nwpu_campus.store as store_mod
    from nwpu_campus.auth import perform_logout, resolve_auth
    from nwpu_campus.browser import prepare_profile_before_launch, reset_browser_profile
    from nwpu_campus.store import default_sync_state

    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "DEL_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "DEL_B")
    hash_a = hash_account_id("2099000001")
    hash_b = hash_account_id("2099000002")
    now = dt_campus(2026, 12, 1, 12, 0)

    profile_dir = isolated_paths.chrome_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    cookie_a = profile_dir / "Cookies"
    temp_a = profile_dir / "TempCache"
    cookie_a.write_text("cookie-a", encoding="utf-8")
    temp_a.write_text("temp-a", encoding="utf-8")
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    kr = FakeCredentialBackend(initial_token=tok_a)

    def _partial_rmtree(_path: Any, *_args: Any, **_kwargs: Any) -> None:
        temp_a.unlink(missing_ok=True)
        raise PermissionError("file in use")

    monkeypatch.setattr(store_mod.shutil, "rmtree", _partial_rmtree)

    # Logout persists logged_out, deletes keyring token, and warns about residual profile dir
    res_out, warns_out = perform_logout(isolated_paths, credential_backend=kr, env={})
    assert res_out["logged_out"] is True
    assert kr.get_token() is None
    st_out, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_out["logged_out"] is True and st_out["profile_account_hash"] is None
    assert any("残留" in w and "浏览器目录" in w for w in warns_out)
    assert all("reset-browser" not in w for w in warns_out)
    assert cookie_a.exists()

    # Env-token bind for B fails closed while A's residual directory cannot be deleted
    with pytest.raises(UpstreamError) as env_exc:
        resolve_auth(
            isolated_paths,
            credential_backend=kr,
            verifier=lambda _t: hash_b,
            env={"NWPU_CAMPUS_IDTOKEN": tok_b},
            now=now,
        )
    assert env_exc.value.stage == "browser_launch"
    st_after_env, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_after_env["active_account_hash"] is None
    assert st_after_env["profile_account_hash"] is None

    # Direct BrowserSession launch for B with profile_account_hash=None stops before Popen and never stamps B
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-b"),
            "active_account_hash": hash_b,
            "profile_account_hash": None,
            "auth_mode": "token",
        },
    )
    popen_calls: list[Any] = []
    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(browser_mod.subprocess, "Popen", lambda *a, **k: popen_calls.append((a, k)))
    ctx_b = AuthContext(mode="token", account_hash=hash_b, session_id="sess-b", token=tok_b, claims=parse_jwt_claims(tok_b), backend="env")
    with pytest.raises(UpstreamError) as launch_exc:
        with BrowserSession(isolated_paths, ctx_b) as sess:
            sess._ensure_browser_started()
    assert launch_exc.value.stage == "browser_launch"
    assert popen_calls == []
    st_b, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_b["profile_account_hash"] is None

    # Partial deletion during A -> B switch clears stale profile_account_hash=A so half-deleted dir is never trusted
    temp_a.write_text("temp-a", encoding="utf-8")
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a2"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    with pytest.raises(UpstreamError):
        resolve_auth(
            isolated_paths,
            credential_backend=FakeCredentialBackend(initial_token=tok_a),
            verifier=lambda _t: hash_b,
            env={"NWPU_CAMPUS_IDTOKEN": tok_b},
            now=now,
        )
    st_partial, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_partial["active_account_hash"] == hash_a
    assert st_partial["profile_account_hash"] is None

    # reset_browser_profile also fails closed instead of reporting success
    with pytest.raises(UpstreamError):
        reset_browser_profile(isolated_paths)
    # prepare_profile_before_launch fails closed when unowned dir still cannot be deleted
    ctx_a2 = AuthContext(mode="token", account_hash=hash_a, session_id="sess-a2", token=tok_a, claims=parse_jwt_claims(tok_a), backend="keyring")
    with pytest.raises(UpstreamError):
        prepare_profile_before_launch(isolated_paths, ctx_a2)


def test_qr_login_holds_browser_lock_until_commit_blocking_stale_session(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """perform_login(qr=True) keeps browser.lock across QR scan and commit (releasing store.lock during wait) so a stale A session cannot overwrite B's profile."""
    import threading
    import time
    from pathlib import Path

    import nwpu_campus.browser as browser_mod
    from nwpu_campus.auth import perform_login
    from nwpu_campus.browser import interactive_qr_login_unlocked, prepare_profile_before_launch
    from nwpu_campus.errors import AccountChangedError
    from nwpu_campus.paths import FileLock, LockBusyError
    from nwpu_campus.store import default_sync_state

    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "CONC_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "CONC_B")
    hash_a = hash_account_id("2099000001")
    hash_b = hash_account_id("2099000002")

    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            **default_sync_state(logged_out=False, session_id="sess-a"),
            "active_account_hash": hash_a,
            "profile_account_hash": hash_a,
            "auth_mode": "token",
        },
    )
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "old_a").write_text("a", encoding="utf-8")

    qr_b_marker = isolated_paths.chrome_profile_dir / "qr_b_cookie"
    in_scan = threading.Event()
    allow_scan_finish = threading.Event()
    store_lock_free_during_wait: list[bool] = []
    stale_a_error: list[BaseException] = []

    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 0) -> int:
            return 0

        def kill(self) -> None:
            pass

    class _FakePage:
        url = "https://idle-classroom.nwpu.edu.cn/ui/"

        def goto(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def evaluate(self, *_args: Any, **_kwargs: Any) -> str:
            # Verify store.lock is NOT held while waiting for QR scan
            with FileLock(isolated_paths.store_lock_file, blocking=False):
                store_lock_free_during_wait.append(True)
            qr_b_marker.write_text("cookie-b", encoding="utf-8")
            in_scan.set()
            assert allow_scan_finish.wait(timeout=5.0)
            return tok_b

    class _FakeContext:
        def new_page(self) -> _FakePage:
            return _FakePage()

    class _FakeBrowser:
        contexts = [_FakeContext()]

        def close(self) -> None:
            pass

    class _FakePw:
        class chromium:
            @staticmethod
            def connect_over_cdp(_url: str) -> _FakeBrowser:
                return _FakeBrowser()

        def stop(self) -> None:
            pass

    class _FakeSyncPlaywright:
        def start(self) -> _FakePw:
            return _FakePw()

    monkeypatch.setattr(browser_mod, "find_browser_executable", lambda: Path("/usr/bin/fake-chrome"))
    monkeypatch.setattr(browser_mod, "_wait_for_cdp", lambda _port, timeout=15.0: "http://127.0.0.1:9222")
    monkeypatch.setattr(browser_mod.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    import playwright.sync_api as pw_sync_api

    monkeypatch.setattr(pw_sync_api, "sync_playwright", lambda: _FakeSyncPlaywright())

    ctx_a = AuthContext(mode="token", account_hash=hash_a, session_id="sess-a", token=tok_a, claims=parse_jwt_claims(tok_a), backend="keyring")

    def _run_stale_a() -> None:
        try:
            with BrowserSession(isolated_paths, ctx_a):
                pass
        except BaseException as exc:
            stale_a_error.append(exc)

    login_result: list[dict[str, Any]] = []
    login_error: list[BaseException] = []

    lock_held_after_scan: list[bool] = []

    def _qr_and_verify_lock(p: AppPaths) -> str:
        qr_hash = interactive_qr_login_unlocked(p, timeout_seconds=5)
        with pytest.raises(LockBusyError):
            with FileLock(p.browser_lock_file, blocking=False):
                pass
        lock_held_after_scan.append(True)
        return qr_hash

    def _run_qr_login() -> None:
        try:
            res, _ = perform_login(
                isolated_paths,
                qr=True,
                credential_backend=FakeCredentialBackend(initial_token=tok_a),
                qr_login_fn=_qr_and_verify_lock,
            )
            login_result.append(res)
        except BaseException as exc:
            login_error.append(exc)

    t_qr = threading.Thread(target=_run_qr_login)
    t_qr.start()
    assert in_scan.wait(timeout=5.0)

    # Launch stale A session while QR scan is finishing; it must wait on browser.lock until B commits
    t_a = threading.Thread(target=_run_stale_a)
    t_a.start()
    time.sleep(0.1)
    assert stale_a_error == []
    allow_scan_finish.set()

    t_qr.join(timeout=5.0)
    t_a.join(timeout=5.0)
    _ = capsys.readouterr()

    assert login_error == []
    assert login_result and login_result[0]["mode"] == "qr"
    assert store_lock_free_during_wait == [True]
    assert lock_held_after_scan == [True]
    assert len(stale_a_error) == 1 and isinstance(stale_a_error[0], AccountChangedError)
    assert qr_b_marker.exists() and qr_b_marker.read_text(encoding="utf-8") == "cookie-b"
    assert not (isolated_paths.chrome_profile_dir / "old_a").exists()

    st_b, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_b["auth_mode"] == "qr"
    assert st_b["active_account_hash"] == hash_b
    assert st_b["qr_account_hash"] == hash_b
    assert st_b["profile_account_hash"] == hash_b

    # B's QR session reuses its own profile marker
    ctx_b = AuthContext(mode="qr", account_hash=hash_b, session_id=st_b["session_id"], token=None, claims=None, backend="qr")
    prepare_profile_before_launch(isolated_paths, ctx_b)
    assert qr_b_marker.exists()



