"""Tests for personal courses module: jwxt primary, axxt pure-HTTP fallback, catalog isolation, and CLI."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nwpu_campus.auth import commit_account_switch, hash_account_id, perform_logout
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_AUTH,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_UPSTREAM_ERROR,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.store import (
    COURSES_SCHEMA_VERSION,
    FORBIDDEN_DERIVED_COURSE_KEYS,
    atomic_write_json,
    load_courses_cache,
    load_sync_state,
    validate_raw_courses,
    validate_raw_my_courses,
)
from tests.conftest import FakeCredentialBackend, collect_all_dict_keys, dt_campus, make_fake_jwt, make_sample_meta

FUTURE_EXP = 4102444800

SAMPLE_CATALOG_FIXTURE: dict[str, Any] = {
    "362": {
        "semester": {
            "id": 362,
            "code": "2026-20271",
            "nameZh": "2026-2027秋",
            "startDate": "2026-08-31",
            "endDate": "2027-01-17",
        },
        "changan": {
            "教学西楼D座": {
                "complete": True,
                "synced_at": "2026-12-01T10:00:00+08:00",
                "total_rows": 0,
                "rows": [],
            }
        },
    }
}


SAMPLE_JWXT_CTX: dict[str, Any] = {
    "student_id": "99887766",
    "semester_id": 362,
    "semesters": [
        {"id": 381, "nameZh": "2026-2027春", "code": "2026-20272", "startDate": "2027-02-22", "endDate": "2027-06-27"},
        {"id": 362, "nameZh": "2026-2027秋", "code": "2026-20271", "startDate": "2026-08-31", "endDate": "2027-01-17"},
    ],
}

# 2026-08-31 (Mon) = Week 1 -> 2026-12-02 (Wed) = Week 14, weekday=3
SAMPLE_JWXT_PRINT_DATA: dict[str, Any] = {
    "studentTableVm": {
        "activities": [
            {
                "courseName": "高等数学A",
                "courseCode": "MATH101",
                "weekday": 3,
                "startUnit": 1,
                "endUnit": 2,
                "weekIndexes": [1, 14, 15],
                "campus": "长安校区",
                "building": "教西",
                "room": "B3-101",
                "teachers": [{"nameZh": "张老师"}, "李老师"],
            },
            {
                "courseName": "计算机网络",
                "courseCode": "CS301",
                "weekday": 3,
                "startUnit": 7,
                "endUnit": 8,
                "weekIndexes": [14],
                "campus": "长安校区",
                "building": "教学西楼D座",
                "room": "教西D-301",
                "teachers": ["王老师"],
            },
            {
                "courseName": "形式与政策（线上）",
                "courseCode": "POL101",
                "weekday": 3,
                "startUnit": 11,
                "endUnit": 12,
                "weekIndexes": [14],
                "campus": "长安校区",
                "building": "",
                "room": "雨课堂线上",
                "teachers": ["赵老师"],
            },
            {
                "courseName": "航空工程导论",
                "courseCode": "AERO201",
                "weekday": 5,
                "startUnit": 3,
                "endUnit": 4,
                "weekIndexes": [14],
                "campus": "友谊校区",
                "building": "诚字楼",
                "room": "诚字楼202",
                "teachers": ["刘老师"],
            },
        ]
    }
}


class FakeCourseTransport:
    def __init__(
        self,
        *,
        ctx: Any = None,
        print_data: Any = None,
        on_fetch_hook: Any = None,
    ) -> None:
        self.warnings: list[str] = []
        self._ctx = SAMPLE_JWXT_CTX if ctx is None else ctx
        self._print_data = SAMPLE_JWXT_PRINT_DATA if print_data is None else print_data
        self._on_fetch_hook = on_fetch_hook
        self.calls: list[str] = []

    def __enter__(self) -> FakeCourseTransport:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
        self.calls.append("ctx")
        if isinstance(self._ctx, Exception):
            raise self._ctx
        return self._ctx

    def jwxt_fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]:
        self.calls.append(f"print:{semester_id}")
        if self._on_fetch_hook is not None:
            self._on_fetch_hook(semester_id, student_id)
        if isinstance(self._print_data, Exception):
            raise self._print_data
        return self._print_data


class FakeAxxtClient:
    def __init__(
        self,
        *,
        current_semester: str = "2026-2027学年秋季",
        weeks: list[dict[str, Any]] | None = None,
        items_by_week: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._sem = current_semester
        self._weeks = weeks or [
            {"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"},
            {"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"},
        ]
        self._items_by_week = items_by_week or {}
        self.calls: list[tuple[str, Any]] = []

    def get_semesters(self) -> dict[str, Any]:
        self.calls.append(("semesters", None))
        return {"current_semester": self._sem, "semester_list": [self._sem]}

    def get_semester_weeks(self, semester: str) -> list[dict[str, Any]]:
        self.calls.append(("weeks", semester))
        return list(self._weeks)

    def get_week_schedule(self, semester: str, week: int) -> list[dict[str, Any]]:
        self.calls.append(("schedule", (semester, week)))
        return list(self._items_by_week.get(week, []))


def test_courses_jwxt_primary_day_week_projection_and_raw_disk_contract(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_JWXT")
    backend = FakeCredentialBackend(tok)

    # Pre-seed Phase 3 catalog stub in courses.json to confirm my_courses merge preserves catalog!
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": None,
            "catalog": SAMPLE_CATALOG_FIXTURE,
        },
        compact=True,
    )

    # Query today = 2026-12-02 09:00 (Week 14, Wed; during unit 1-2 高等数学A 08:30-10:10)
    tr = FakeCourseTransport()
    rc = run_cli(
        ["courses", "mine", "--date", "today"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 9, 0),
    )
    assert rc == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["from_cache"] is False
    assert out["source"] == "jwxt"
    data = out["data"]
    assert data["query"]["week"] == 14
    assert data["query"]["in_semester"] is True
    assert data["total_count"] == 3

    c1, c2, c3 = data["courses"]
    assert c1["course_name"] == "高等数学A"
    assert c1["teachers"] == ["张老师", "李老师"]
    assert c1["start_time"] == "08:30" and c1["end_time"] == "10:10"
    assert c1["campus_key"] == "changan"
    assert c1["room"] == "教西B3-101"
    assert c1["room_join_key"] == "changan:教西B3101"
    assert c1["is_online"] is False

    assert c2["room"] == "教西D301"
    assert c2["room_join_key"] == "changan:教西D301"
    assert c2["start_time"] == "14:00" and c2["end_time"] == "15:40"

    assert c3["is_online"] is True
    assert c3["room_join_key"] is None

    assert data["ongoing_course"]["course_name"] == "高等数学A"
    assert data["next_course"]["course_name"] == "计算机网络"

    # Disk courses.json is compact (1 line), preserves catalog, and has ZERO derived keys
    raw_text = isolated_paths.courses_file.read_text(encoding="utf-8")
    assert raw_text.count("\n") == 1
    disk = json.loads(raw_text)
    assert validate_raw_courses(disk) is True
    assert disk["catalog"] == SAMPLE_CATALOG_FIXTURE
    assert not (collect_all_dict_keys(disk["my_courses"]["jwxt_activities"]) & FORBIDDEN_DERIVED_COURSE_KEYS)

    # Query --week current hits cached full-semester jwxt data with 0 network calls!
    rc_wk = run_cli(
        ["courses", "mine", "--week", "current"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit cache")),
        now_dt=dt_campus(2026, 12, 2, 9, 5),
    )
    assert rc_wk == EXIT_OK
    wk_out = json.loads(capsys.readouterr().out)
    assert wk_out["from_cache"] is True
    assert wk_out["data"]["total_count"] == 4
    fri = wk_out["data"]["courses"][3]
    assert fri["date"] == "2026-12-04"
    assert fri["campus_key"] == "youyi"
    assert fri["room_join_key"] == "youyi:诚字楼202"
    assert fri["start_time"] == "10:10" and fri["end_time"] == "12:00"  # Youyi winter schedule!

    # Invalid arg combinations -> exit 2
    assert run_cli(["courses", "mine", "--date", "today", "--week", "current"], paths=isolated_paths, credential_backend=backend) == EXIT_INVALID_ARGS
    _ = capsys.readouterr()
    assert run_cli(["courses", "mine", "--week", "0"], paths=isolated_paths, credential_backend=backend) == EXIT_INVALID_ARGS
    _ = capsys.readouterr()


def test_courses_axxt_fallback_and_zero_browser_fast_path_for_grad_accounts(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000002", FUTURE_EXP, "CRS_GRAD")
    backend = FakeCredentialBackend(tok)

    fake_axxt = FakeAxxtClient(
        items_by_week={
            14: [
                {
                    "course_name": "机器学习进阶",
                    "course_number": "GRAD501",
                    "course_begin": "2026-12-02 14:00:00",
                    "course_end": "2026-12-02 15:40:00",
                    "section": "7-8",
                    "teacher": "陈教授",
                    "area": "长安校区 教西D201",
                }
            ],
            15: [
                {
                    "course_name": "学术前沿讲座",
                    "course_number": "GRAD502",
                    "course_begin": "2026-12-09 19:00:00",
                    "course_end": "2026-12-09 20:40:00",
                    "teacher": "周教授",
                    "area": "友谊校区 诚字楼305",
                }
            ],
        }
    )

    # Case 1: jwxt returns access_denied -> falls back seamlessly to axxt pure HTTP
    tr_denied = FakeCourseTransport(
        ctx=UpstreamError("access denied", stage="cas_sso", endpoint_template="jwxt:course-table", final_page_category="access_denied")
    )
    rc1 = run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_denied,
        axxt_client_factory_override=lambda _tok: fake_axxt,
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    )
    assert rc1 == EXIT_OK
    res1 = json.loads(capsys.readouterr().out)
    assert res1["source"] == "axxt"
    assert any("axxt" in w for w in res1["warnings"])
    assert res1["data"]["total_count"] == 1
    c = res1["data"]["courses"][0]
    assert c["course_name"] == "机器学习进阶"
    assert c["start_unit"] == 7 and c["end_unit"] == 8
    assert c["campus_key"] == "changan" and c["room_join_key"] == "changan:教西D201"

    # Case 2: meta.json marks jwxt_permission_denied=True -> querying week 15 skips browser completely (0 browser calls)!
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(jwxt_available=False, jwxt_permission_denied=True),
    )
    rc2 = run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("browser must NOT start when jwxt denied")),
        axxt_client_factory_override=lambda _tok: fake_axxt,
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    )
    assert rc2 == EXIT_OK
    res2 = json.loads(capsys.readouterr().out)
    assert res2["source"] == "axxt"
    assert res2["data"]["total_count"] == 1
    c15 = res2["data"]["courses"][0]
    assert c15["room_join_key"] == "youyi:诚字楼305"
    assert c15["start_unit"] == 11 and c15["end_unit"] == 12  # inferred from 19:00-20:40!

    # Both week 14 & week 15 are now preserved in courses.json!
    disk = load_courses_cache(isolated_paths)
    assert disk is not None
    assert sorted(disk["my_courses"]["axxt_items_by_week"].keys()) == ["14", "15"]


def test_courses_logout_preserves_catalog_midflight_guard_and_status_zero_leak(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_ACC_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "CRS_ACC_B")
    backend_a = FakeCredentialBackend(tok_a)

    # Seed catalog + fetch my_courses for Account A
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": None,
            "catalog": SAMPLE_CATALOG_FIXTURE,
        },
        compact=True,
    )
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Offline status reports courses freshness cleanly with ZERO personal course titles!
    assert run_cli(["status"], paths=isolated_paths, credential_backend=backend_a) == EXIT_OK
    st_raw = capsys.readouterr().out
    assert "高等数学A" not in st_raw and "99887766" not in st_raw
    st_courses = json.loads(st_raw)["data"]["caches"]["courses"]
    assert st_courses["exists"] is True
    assert st_courses["schema_compatible"] is True
    assert st_courses["has_my_courses"] is True
    assert st_courses["source"] == "jwxt"
    assert st_courses["catalog_semesters"] == 1

    # Logout clears my_courses to None while PRESERVING public catalog!
    perform_logout(isolated_paths, credential_backend=backend_a, env={})
    after_logout = load_courses_cache(isolated_paths)
    assert after_logout is not None
    assert after_logout["my_courses"] is None
    assert after_logout["catalog"] == SAMPLE_CATALOG_FIXTURE

    # Account B logs in; mid-flight logout during fetch discards result with exit 10 AUTH_REQUIRED
    backend_b = FakeCredentialBackend(tok_b)
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000002"),
        token=tok_b,
        credential_backend=backend_b,
    )
    tr_mid = FakeCourseTransport(
        on_fetch_hook=lambda _sid, _std: perform_logout(isolated_paths, credential_backend=backend_b, env={})
    )
    rc_mid = run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_b,
        transport_factory_override=lambda: tr_mid,
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    )
    assert rc_mid == EXIT_AUTH
    err_mid = json.loads(capsys.readouterr().out)
    assert err_mid["error_code"] == "AUTH_REQUIRED"
    assert load_courses_cache(isolated_paths)["my_courses"] is None


def test_courses_fallback_respects_midflight_logout_and_account_switch(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_FB_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "CRS_FB_B")
    backend_a = FakeCredentialBackend(tok_a)

    # Seed jwxt cache at 2026-12-02
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 9, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Expired refresh fails after mid-flight logout -> exit 10 AUTH_REQUIRED (no old courses leaked)
    class _LogoutFailTransport(FakeCourseTransport):
        def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
            perform_logout(isolated_paths, credential_backend=backend_a, env={})
            raise UpstreamError("503", stage="api_fetch", http_status=503)

    rc_lo = run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _LogoutFailTransport(),
        axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(UpstreamError("axxt 503", stage="api_fetch", http_status=503)),
        now_dt=dt_campus(2026, 12, 12, 9, 0),
    )
    assert rc_lo == EXIT_AUTH
    out_lo = json.loads(capsys.readouterr().out)
    assert out_lo["error_code"] == "AUTH_REQUIRED"
    assert "高等数学A" not in json.dumps(out_lo, ensure_ascii=False)

    # Re-login Account A and re-seed; mid-flight switch to Account B during failed refresh -> ACCOUNT_CHANGED
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000001"),
        token=tok_a,
        credential_backend=backend_a,
    )
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 9, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    backend_b = FakeCredentialBackend(tok_b)

    class _SwitchFailTransport(FakeCourseTransport):
        def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
            commit_account_switch(
                isolated_paths,
                auth_mode="token",
                account_hash=hash_account_id("2099000002"),
                token=tok_b,
                credential_backend=backend_b,
            )
            raise UpstreamError("503", stage="api_fetch", http_status=503)

    rc_sw = run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _SwitchFailTransport(),
        axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(UpstreamError("axxt 503", stage="api_fetch", http_status=503)),
        now_dt=dt_campus(2026, 12, 12, 9, 0),
    )
    assert rc_sw == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"

    # Same-account re-login (session_id rotation) during failed refresh -> ACCOUNT_CHANGED
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000001"),
        token=tok_a,
        credential_backend=backend_a,
    )
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 9, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    class _RotateFailTransport(FakeCourseTransport):
        def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
            commit_account_switch(
                isolated_paths,
                auth_mode="token",
                account_hash=hash_account_id("2099000001"),
                token=tok_a,
                credential_backend=backend_a,
            )
            raise UpstreamError("503", stage="api_fetch", http_status=503)

    rc_rot = run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _RotateFailTransport(),
        axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(UpstreamError("axxt 503", stage="api_fetch", http_status=503)),
        now_dt=dt_campus(2026, 12, 12, 9, 0),
    )
    assert rc_rot == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"


def test_courses_cross_semester_week_cache_isolation(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_SEM")
    backend = FakeCredentialBackend(tok)

    spring_print_data = {
        "studentTableVm": {
            "activities": [
                {
                    "courseName": "春季编译原理",
                    "courseCode": "CS401",
                    "weekday": 1,
                    "startUnit": 1,
                    "endUnit": 2,
                    "weekIndexes": [1, 14],
                    "campus": "长安校区",
                    "building": "教学西楼D座",
                    "room": "教西D101",
                }
            ]
        }
    }

    class _PerSemTransport(FakeCourseTransport):
        def jwxt_fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]:
            self.calls.append(f"print:{semester_id}")
            return spring_print_data if semester_id == 381 else SAMPLE_JWXT_PRINT_DATA

    # On 2026-12-02 (autumn 362), query future spring date 2027-02-22 -> caches semester 381
    tr1 = _PerSemTransport()
    assert run_cli(
        ["courses", "mine", "--date", "2027-02-22"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr1,
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    out_sp = json.loads(capsys.readouterr().out)
    assert out_sp["data"]["semester"]["id"] == 381
    assert out_sp["data"]["courses"][0]["course_name"] == "春季编译原理"

    # If refresh fails while 381 is cached, --week current MUST NOT fall back to spring 381
    rc_fail = run_cli(
        ["courses", "mine", "--week", "current"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=UpstreamError("503", stage="api_fetch", http_status=503)),
        axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(UpstreamError("axxt 503", stage="api_fetch", http_status=503)),
        now_dt=dt_campus(2026, 12, 2, 10, 1),
    )
    assert rc_fail == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()

    # Query --week current and --week 14 both re-fetch autumn 362 (not spring 381)
    tr2 = _PerSemTransport()
    assert run_cli(
        ["courses", "mine", "--week", "current"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr2,
        now_dt=dt_campus(2026, 12, 2, 10, 2),
    ) == EXIT_OK
    out_cur = json.loads(capsys.readouterr().out)
    assert out_cur["from_cache"] is False
    assert out_cur["data"]["semester"]["id"] == 362
    assert tr2.calls == ["ctx", "print:362"]

    # Re-seed 381 then query --week 14 -> also re-fetches autumn 362
    assert run_cli(
        ["courses", "mine", "--date", "2027-02-22"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: _PerSemTransport(),
        now_dt=dt_campus(2026, 12, 2, 10, 3),
    ) == EXIT_OK
    _ = capsys.readouterr()
    tr3 = _PerSemTransport()
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr3,
        now_dt=dt_campus(2026, 12, 2, 10, 4),
    ) == EXIT_OK
    out_w14 = json.loads(capsys.readouterr().out)
    assert out_w14["from_cache"] is False
    assert out_w14["data"]["semester"]["id"] == 362

    # axxt: stale autumn snapshot containing week 14 queried with --week 14 in spring -> re-fetches spring
    atomic_write_json(isolated_paths.meta_file, make_sample_meta(jwxt_available=False, jwxt_permission_denied=True))
    autumn_axxt = FakeAxxtClient(
        current_semester="2026-2027学年秋季",
        weeks=[{"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"}],
        items_by_week={14: [{"course_name": "秋季课", "course_begin": "2026-12-02 08:30:00", "course_end": "2026-12-02 10:10:00"}]},
    )
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: autumn_axxt,
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    ) == EXIT_OK
    _ = capsys.readouterr()

    spring_axxt = FakeAxxtClient(
        current_semester="2026-2027学年春季",
        weeks=[
            {"week": 1, "start_time": "2027-02-22", "end_time": "2027-02-28"},
            {"week": 14, "start_time": "2027-05-24", "end_time": "2027-05-30"},
        ],
        items_by_week={14: [{"course_name": "春季第14周课", "course_begin": "2027-05-26 08:30:00", "course_end": "2027-05-26 10:10:00"}]},
    )
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: spring_axxt,
        now_dt=dt_campus(2027, 2, 24, 10, 0),
    ) == EXIT_OK
    out_sp_axxt = json.loads(capsys.readouterr().out)
    assert out_sp_axxt["from_cache"] is False
    assert out_sp_axxt["data"]["semester"]["name"] == "2026-2027学年春季"
    assert out_sp_axxt["data"]["courses"][0]["course_name"] == "春季第14周课"


def _bind_grad_account(paths: AppPaths, account_id: str, token: str, backend: FakeCredentialBackend) -> None:
    commit_account_switch(
        paths,
        auth_mode="token",
        account_hash=hash_account_id(account_id),
        token=token,
        credential_backend=backend,
    )
    atomic_write_json(paths.meta_file, make_sample_meta(jwxt_available=False, jwxt_permission_denied=True))


def test_courses_axxt_uncached_week_failure_and_empty_week_distinction(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_UNCACHED")
    backend = FakeCredentialBackend(tok)
    _bind_grad_account(isolated_paths, "2099000001", tok, backend)

    weeks = [
        {"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"},
        {"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"},
        {"week": 16, "start_time": "2026-12-14", "end_time": "2026-12-20"},
    ]
    fake_axxt = FakeAxxtClient(
        weeks=weeks,
        items_by_week={
            14: [{"course_name": "第14周算法", "course_begin": "2026-12-02 08:30:00", "course_end": "2026-12-02 10:10:00"}],
            16: [],
        },
    )
    # Cache week 14 (non-empty) and week 16 (cached empty); leave week 15 uncached
    for wk in ("14", "16"):
        assert run_cli(
            ["courses", "mine", "--week", wk],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: FakeCourseTransport(),
            axxt_client_factory_override=lambda _t: fake_axxt,
            now_dt=dt_campus(2026, 12, 2, 10, 0),
        ) == EXIT_OK
        _ = capsys.readouterr()

    class _FailAxxt(FakeAxxtClient):
        def get_semesters(self) -> dict[str, Any]:
            raise UpstreamError("axxt down", stage="api_fetch", http_status=503)

    # Uncached week 15 with network failure -> exit 20 UPSTREAM_ERROR (NEVER ok=True with 0 courses)
    rc_w15 = run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _FailAxxt(),
        now_dt=dt_campus(2026, 12, 10, 10, 0),
    )
    assert rc_w15 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()

    # Cached empty week 16 (expired past 7d) with network failure -> stale fallback with 0 courses
    rc_w16 = run_cli(
        ["courses", "mine", "--week", "16"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _FailAxxt(),
        now_dt=dt_campus(2026, 12, 10, 10, 0),
    )
    assert rc_w16 == EXIT_OK
    out_w16 = json.loads(capsys.readouterr().out)
    assert out_w16["from_cache"] is True and out_w16["data"]["stale"] is True
    assert out_w16["data"]["total_count"] == 0

    # Cached non-empty week 14 (expired past 7d) with network failure -> stale fallback with old courses
    rc_w14 = run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _FailAxxt(),
        now_dt=dt_campus(2026, 12, 10, 10, 0),
    )
    assert rc_w14 == EXIT_OK
    out_w14 = json.loads(capsys.readouterr().out)
    assert out_w14["from_cache"] is True and out_w14["data"]["stale"] is True
    assert out_w14["data"]["courses"][0]["course_name"] == "第14周算法"


def test_courses_axxt_per_week_ttl_and_legacy_cache_migration(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_TTL")
    backend = FakeCredentialBackend(tok)
    _bind_grad_account(isolated_paths, "2099000001", tok, backend)

    weeks = [
        {"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"},
        {"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"},
    ]
    axxt_v1 = FakeAxxtClient(
        weeks=weeks,
        items_by_week={
            14: [{"course_name": "旧14周", "course_begin": "2026-12-02 08:30:00", "course_end": "2026-12-02 10:10:00"}],
            15: [{"course_name": "第15周", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}],
        },
    )
    # Fetch week 14 on Dec 2
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: axxt_v1,
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Fetch week 15 on Dec 10 -> must NOT renew week 14's Dec 2 TTL
    assert run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: axxt_v1,
        now_dt=dt_campus(2026, 12, 10, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Query week 14 on Dec 10 -> expired (>7d since Dec 2) and refreshes live
    axxt_v2 = FakeAxxtClient(
        weeks=weeks,
        items_by_week={
            14: [{"course_name": "新14周", "course_begin": "2026-12-02 08:30:00", "course_end": "2026-12-02 10:10:00"}],
        },
    )
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: axxt_v2,
        now_dt=dt_campus(2026, 12, 10, 10, 5),
    ) == EXIT_OK
    out_new = json.loads(capsys.readouterr().out)
    assert out_new["from_cache"] is False
    assert out_new["fetched_at"] == "2026-12-10T10:05:00+08:00"
    assert out_new["data"]["courses"][0]["course_name"] == "新14周"

    # Cache hit for week 15 still reports week 15's own fetched_at (10:00, not 10:05)
    assert run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(AssertionError("should hit cache")),
        now_dt=dt_campus(2026, 12, 10, 11, 0),
    ) == EXIT_OK
    out_w15_hit = json.loads(capsys.readouterr().out)
    assert out_w15_hit["from_cache"] is True
    assert out_w15_hit["fetched_at"] == "2026-12-10T10:00:00+08:00"

    # Legacy list-valued axxt_items_by_week triggers rebuild while preserving catalog
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": {
                "account_hash": hash_account_id("2099000001"),
                "fetched_at": "2026-12-10T10:00:00+08:00",
                "source": "axxt",
                "semester": {"id": None, "name": "2026-2027学年秋季", "code": None, "startDate": "2026-11-30", "endDate": "2026-12-13"},
                "semesters": ["2026-2027学年秋季"],
                "jwxt_activities": None,
                "axxt_weeks": weeks,
                "axxt_items_by_week": {"14": [{"course_name": "旧格式"}]},
            },
            "catalog": SAMPLE_CATALOG_FIXTURE,
        },
        compact=True,
    )
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: axxt_v2,
        now_dt=dt_campus(2026, 12, 10, 11, 5),
    ) == EXIT_OK
    out_mig = json.loads(capsys.readouterr().out)
    assert out_mig["from_cache"] is False
    assert out_mig["data"]["courses"][0]["course_name"] == "新14周"
    disk = load_courses_cache(isolated_paths)
    assert disk is not None
    assert disk["catalog"] == SAMPLE_CATALOG_FIXTURE
    assert disk["my_courses"]["axxt_items_by_week"]["14"]["fetched_at"] == "2026-12-10T11:05:00+08:00"


def test_courses_axxt_concurrent_week_merge_fresh_and_corrupt_my_courses_preserves_catalog(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_MERGE")
    backend = FakeCredentialBackend(tok)
    _bind_grad_account(isolated_paths, "2099000001", tok, backend)

    weeks = [
        {"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"},
        {"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"},
        {"week": 16, "start_time": "2026-12-14", "end_time": "2026-12-20"},
    ]
    base_items = {
        14: [{"course_name": "W14", "course_begin": "2026-12-02 08:30:00", "course_end": "2026-12-02 10:10:00"}],
        15: [{"course_name": "W15", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}],
        16: [{"course_name": "W16", "course_begin": "2026-12-16 08:30:00", "course_end": "2026-12-16 10:10:00"}],
    }
    # Seed week 14
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week=base_items),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Interleaved fetch: while week 15 is in-flight, week 16 finishes and commits first
    class _InterleavedWeek15Client(FakeAxxtClient):
        def get_week_schedule(self, semester: str, week: int) -> list[dict[str, Any]]:
            if week == 15:
                assert run_cli(
                    ["courses", "mine", "--week", "16"],
                    paths=isolated_paths,
                    credential_backend=backend,
                    transport_factory_override=lambda: FakeCourseTransport(),
                    axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week=base_items),
                    now_dt=dt_campus(2026, 12, 2, 10, 1),
                ) == EXIT_OK
                _ = capsys.readouterr()
            return super().get_week_schedule(semester, week)

    assert run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _InterleavedWeek15Client(weeks=weeks, items_by_week=base_items),
        now_dt=dt_campus(2026, 12, 2, 10, 2),
    ) == EXIT_OK
    _ = capsys.readouterr()

    disk = load_courses_cache(isolated_paths)
    assert disk is not None
    assert sorted(disk["my_courses"]["axxt_items_by_week"].keys()) == ["14", "15", "16"]

    # --fresh on week 15 replaces only week 15 while keeping weeks 14 and 16
    updated_w15 = dict(base_items)
    updated_w15[15] = [{"course_name": "W15_NEW", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}]
    assert run_cli(
        ["courses", "mine", "--week", "15", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week=updated_w15),
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    ) == EXIT_OK
    _ = capsys.readouterr()
    disk_fresh = load_courses_cache(isolated_paths)
    assert disk_fresh is not None
    assert sorted(disk_fresh["my_courses"]["axxt_items_by_week"].keys()) == ["14", "15", "16"]
    assert disk_fresh["my_courses"]["axxt_items_by_week"]["15"]["items"][0]["course_name"] == "W15_NEW"

    # Corrupt my_courses alongside valid catalog -> refresh rebuilds my_courses and preserves catalog verbatim
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": {"source": "bogus_corrupt", "account_hash": ""},
            "catalog": SAMPLE_CATALOG_FIXTURE,
        },
        compact=True,
    )
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week=base_items),
        now_dt=dt_campus(2026, 12, 2, 10, 10),
    ) == EXIT_OK
    _ = capsys.readouterr()
    rebuilt = load_courses_cache(isolated_paths)
    assert rebuilt is not None
    assert rebuilt["catalog"] == SAMPLE_CATALOG_FIXTURE
    assert rebuilt["my_courses"]["source"] == "axxt"


def test_courses_axxt_out_of_semester_honest_scope_and_building_inference(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_SCOPE")
    backend = FakeCredentialBackend(tok)
    _bind_grad_account(isolated_paths, "2099000001", tok, backend)

    class _TwoSemAxxt(FakeAxxtClient):
        def get_semesters(self) -> dict[str, Any]:
            self.calls.append(("semesters", None))
            return {
                "current_semester": "2026-2027学年秋季",
                "semester_list": ["2026-2027学年秋季", "2026-2027学年春季"],
            }

    two_sem = _TwoSemAxxt(
        items_by_week={
            14: [
                {
                    "course_name": "友谊课",
                    "course_begin": "2026-12-02 08:30:00",
                    "course_end": "2026-12-02 10:10:00",
                    "area": "友谊校区 诚字楼305",
                },
                {
                    "course_name": "教西D课",
                    "course_begin": "2026-12-02 10:30:00",
                    "course_end": "2026-12-02 12:10:00",
                    "area": "长安校区 教西D201",
                },
                {
                    "course_name": "教西B3课",
                    "course_begin": "2026-12-02 14:00:00",
                    "course_end": "2026-12-02 15:40:00",
                    "area": "长安校区 教西B3-101",
                },
                {
                    "course_name": "模糊群组课",
                    "course_begin": "2026-12-02 16:00:00",
                    "course_end": "2026-12-02 17:40:00",
                    "area": "长安校区 教西101",
                },
                {
                    "course_name": "未知校区课",
                    "course_begin": "2026-12-02 19:00:00",
                    "course_end": "2026-12-02 20:40:00",
                    "area": "某实验楼101",
                },
                {
                    "course_name": "线上课",
                    "course_begin": "2026-12-02 21:00:00",
                    "course_end": "2026-12-02 21:45:00",
                    "area": "雨课堂线上",
                },
            ]
        }
    )

    # Verify building inference from single-string axxt area
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: two_sem,
        now_dt=dt_campus(2026, 12, 2, 8, 0),
    ) == EXIT_OK
    by_name = {c["course_name"]: c for c in json.loads(capsys.readouterr().out)["data"]["courses"]}
    assert by_name["友谊课"]["building"] == "诚字楼" and by_name["友谊课"]["room_join_key"] == "youyi:诚字楼305"
    assert by_name["教西D课"]["building"] == "教学西楼D座" and by_name["教西D课"]["room_join_key"] == "changan:教西D201"
    assert by_name["教西B3课"]["building"] == "教学西楼B座"
    assert by_name["模糊群组课"]["building"] is None
    assert by_name["未知校区课"]["building"] is None
    assert by_name["线上课"]["building"] is None and by_name["线上课"]["is_online"] is True

    # Out-of-semester date on axxt -> does not hit cache, states scope limitation without claiming no classes
    two_sem.calls.clear()
    assert run_cli(
        ["courses", "mine", "--date", "2027-03-01"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: two_sem,
        now_dt=dt_campus(2026, 12, 2, 8, 5),
    ) == EXIT_OK
    out_oos = json.loads(capsys.readouterr().out)
    assert out_oos["from_cache"] is False
    assert out_oos["data"]["query"]["in_semester"] is False
    assert any("当前仅检查了该学期" in w and "无法确认" in w for w in out_oos["warnings"])
    assert not any("当日无排课记录" in w for w in out_oos["warnings"])
    assert ("semesters", None) in two_sem.calls


def test_courses_jwxt_expired_calendar_boundary_and_winter_break_coverage(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_BOUND")
    backend = FakeCredentialBackend(tok)

    autumn_only_ctx = {
        "student_id": "99887766",
        "semester_id": 362,
        "semesters": [
            {"id": 362, "nameZh": "2026-2027秋", "code": "2026-20271", "startDate": "2026-08-31", "endDate": "2027-01-17"},
        ],
    }
    spring_print = {
        "studentTableVm": {
            "activities": [
                {
                    "courseName": "春季新课",
                    "courseCode": "SP101",
                    "weekday": 3,
                    "startUnit": 1,
                    "endUnit": 2,
                    "weekIndexes": [1, 14],
                    "campus": "长安校区",
                    "building": "教学西楼D座",
                    "room": "教西D201",
                }
            ]
        }
    }

    # Seed autumn-only jwxt cache on 2026-12-02
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=autumn_only_ctx),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # On 2027-02-24 (beyond autumn endDate 2027-01-17), refresh failure MUST NOT fall back to autumn 362
    for flag_args in (["--week", "14"], ["--week", "current"]):
        rc_fail = run_cli(
            ["courses", "mine", *flag_args],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: FakeCourseTransport(ctx=UpstreamError("503", stage="api_fetch", http_status=503)),
            axxt_client_factory_override=lambda _t: (_ for _ in ()).throw(UpstreamError("axxt 503", stage="api_fetch", http_status=503)),
            now_dt=dt_campus(2027, 2, 24, 10, 0),
        )
        assert rc_fail == EXIT_UPSTREAM_ERROR
        _ = capsys.readouterr()

    # Live jwxt still only lists ended autumn 362 on 2027-02-24 -> --week 14 MUST return in_semester=False with scope warning, 0 old courses
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=autumn_only_ctx),
        now_dt=dt_campus(2027, 2, 24, 10, 2),
    ) == EXIT_OK
    out_live_ended = json.loads(capsys.readouterr().out)
    assert out_live_ended["from_cache"] is False
    assert out_live_ended["data"]["query"]["in_semester"] is False
    assert out_live_ended["data"]["total_count"] == 0
    assert out_live_ended["data"]["courses"] == []
    assert any("教务尚未发布覆盖今天" in w and "第 14 周无法定位" in w for w in out_live_ended["warnings"])

    # Normal query on 2027-02-24 refreshes to newly published spring 381
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=SAMPLE_JWXT_CTX, print_data=spring_print),
        now_dt=dt_campus(2027, 2, 24, 10, 5),
    ) == EXIT_OK
    out_sp = json.loads(capsys.readouterr().out)
    assert out_sp["from_cache"] is False
    assert out_sp["data"]["semester"]["id"] == 381
    assert out_sp["data"]["courses"][0]["course_name"] == "春季新课"

    # Winter break (2027-02-01, between autumn 362 and spring 381):
    # - When cache already holds upcoming spring 381 (within TTL) -> cache hit
    assert run_cli(
        ["courses", "mine", "--date", "2027-02-01"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=SAMPLE_JWXT_CTX, print_data=spring_print),
        now_dt=dt_campus(2027, 2, 1, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()
    assert run_cli(
        ["courses", "mine", "--date", "2027-02-01"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit spring 381 cache")),
        now_dt=dt_campus(2027, 2, 1, 10, 5),
    ) == EXIT_OK
    out_wb_hit = json.loads(capsys.readouterr().out)
    assert out_wb_hit["from_cache"] is True and out_wb_hit["data"]["semester"]["id"] == 381

    # - When cache still holds autumn 362 (even with both semesters in list) -> cache miss on 2027-02-01, re-fetches spring 381
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(ctx=SAMPLE_JWXT_CTX),
        now_dt=dt_campus(2027, 2, 1, 9, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()
    tr_wb = FakeCourseTransport(ctx=SAMPLE_JWXT_CTX, print_data=spring_print)
    assert run_cli(
        ["courses", "mine", "--date", "2027-02-01"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_wb,
        now_dt=dt_campus(2027, 2, 1, 10, 10),
    ) == EXIT_OK
    out_wb_miss = json.loads(capsys.readouterr().out)
    assert out_wb_miss["from_cache"] is False and out_wb_miss["data"]["semester"]["id"] == 381
    assert tr_wb.calls == ["ctx", "print:381"]

    # - Winter break --week 14 with upcoming spring 381 still resolves against spring 381
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit spring 381 cache")),
        now_dt=dt_campus(2027, 2, 1, 10, 12),
    ) == EXIT_OK
    out_wb_wk14 = json.loads(capsys.readouterr().out)
    assert out_wb_wk14["from_cache"] is True
    assert out_wb_wk14["data"]["query"]["in_semester"] is True
    assert out_wb_wk14["data"]["semester"]["id"] == 381
    assert out_wb_wk14["data"]["courses"][0]["course_name"] == "春季新课"


def test_courses_uncached_week_midflight_session_change_precedes_upstream_error(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_NC_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "CRS_NC_B")
    backend_a = FakeCredentialBackend(tok_a)
    backend_b = FakeCredentialBackend(tok_b)
    _bind_grad_account(isolated_paths, "2099000001", tok_a, backend_a)

    weeks = [
        {"week": 14, "start_time": "2026-11-30", "end_time": "2026-12-06"},
        {"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"},
    ]
    assert run_cli(
        ["courses", "mine", "--week", "14"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week={14: []}),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Query uncached week 15; mid-flight logout + UpstreamError -> exit 10 AUTH_REQUIRED, recent_errors untouched
    class _LogoutAxxt(FakeAxxtClient):
        def get_semesters(self) -> dict[str, Any]:
            perform_logout(isolated_paths, credential_backend=backend_a, env={})
            raise UpstreamError("axxt 503", stage="api_fetch", http_status=503)

    rc_lo = run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _LogoutAxxt(),
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    )
    assert rc_lo == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # Mid-flight account switch + UpstreamError on uncached week 15 -> exit 10 ACCOUNT_CHANGED, recent_errors untouched
    _bind_grad_account(isolated_paths, "2099000001", tok_a, backend_a)

    class _SwitchAxxt(FakeAxxtClient):
        def get_semesters(self) -> dict[str, Any]:
            commit_account_switch(
                isolated_paths,
                auth_mode="token",
                account_hash=hash_account_id("2099000002"),
                token=tok_b,
                credential_backend=backend_b,
            )
            raise UpstreamError("axxt 503", stage="api_fetch", http_status=503)

    rc_sw = run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _SwitchAxxt(),
        now_dt=dt_campus(2026, 12, 2, 10, 6),
    )
    assert rc_sw == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []


def test_courses_axxt_same_week_out_of_order_commit_keeps_newer_snapshot(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_OOO")
    backend = FakeCredentialBackend(tok)
    _bind_grad_account(isolated_paths, "2099000001", tok, backend)

    weeks = [{"week": 15, "start_time": "2026-12-07", "end_time": "2026-12-13"}]
    before_item = [{"course_name": "调整前课程", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}]
    after_item = [{"course_name": "调整后课程", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}]
    fresh_item = [{"course_name": "最新刷新课程", "course_begin": "2026-12-09 08:30:00", "course_end": "2026-12-09 10:10:00"}]

    # Slower request fetches "调整前" at 10:00 while newer request at 10:01 commits "调整后" first
    class _SlowOlderWeek15Client(FakeAxxtClient):
        def get_week_schedule(self, semester: str, week: int) -> list[dict[str, Any]]:
            assert run_cli(
                ["courses", "mine", "--week", "15"],
                paths=isolated_paths,
                credential_backend=backend,
                transport_factory_override=lambda: FakeCourseTransport(),
                axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week={15: after_item}),
                now_dt=dt_campus(2026, 12, 2, 10, 1),
            ) == EXIT_OK
            _ = capsys.readouterr()
            return list(before_item)

    rc_slow = run_cli(
        ["courses", "mine", "--week", "15"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: _SlowOlderWeek15Client(weeks=weeks),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    )
    assert rc_slow == EXIT_OK
    out_slow = json.loads(capsys.readouterr().out)
    assert out_slow["fetched_at"] == "2026-12-02T10:01:00+08:00"
    assert out_slow["data"]["courses"][0]["course_name"] == "调整后课程"

    disk = load_courses_cache(isolated_paths)
    assert disk is not None
    w15 = disk["my_courses"]["axxt_items_by_week"]["15"]
    assert w15["fetched_at"] == "2026-12-02T10:01:00+08:00"
    assert w15["items"][0]["course_name"] == "调整后课程"

    # Newer --fresh at 10:05 replaces week 15 normally
    assert run_cli(
        ["courses", "mine", "--week", "15", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        axxt_client_factory_override=lambda _t: FakeAxxtClient(weeks=weeks, items_by_week={15: fresh_item}),
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    ) == EXIT_OK
    _ = capsys.readouterr()
    disk_fresh = load_courses_cache(isolated_paths)
    assert disk_fresh is not None
    assert disk_fresh["my_courses"]["axxt_items_by_week"]["15"]["fetched_at"] == "2026-12-02T10:05:00+08:00"
    assert disk_fresh["my_courses"]["axxt_items_by_week"]["15"]["items"][0]["course_name"] == "最新刷新课程"


def test_courses_source_aware_validation_and_independent_status_diagnostics(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_VAL")
    backend = FakeCredentialBackend(tok)
    acc_hash = hash_account_id("2099000001")

    # Valid empty lists/dicts remain valid per source
    assert validate_raw_my_courses(
        {
            "account_hash": acc_hash,
            "fetched_at": "2026-12-02T10:00:00+08:00",
            "source": "jwxt",
            "semester": {"id": 362},
            "semesters": [],
            "jwxt_activities": [],
            "axxt_weeks": None,
            "axxt_items_by_week": None,
        }
    ) is True
    assert validate_raw_my_courses(
        {
            "account_hash": acc_hash,
            "fetched_at": "2026-12-02T10:00:00+08:00",
            "source": "axxt",
            "semester": {"name": "2026-2027秋"},
            "semesters": [],
            "jwxt_activities": None,
            "axxt_weeks": [],
            "axxt_items_by_week": {},
        }
    ) is True

    # Seed valid catalog + valid jwxt my_courses first
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": None,
            "catalog": SAMPLE_CATALOG_FIXTURE,
        },
        compact=True,
    )
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Case 1: jwxt_activities=null -> rejected as corrupt, auto-refetches (never returns 0 from cache) and keeps catalog
    doc_null_acts = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    doc_null_acts["my_courses"]["jwxt_activities"] = None
    atomic_write_json(isolated_paths.courses_file, doc_null_acts, compact=True)
    tr1 = FakeCourseTransport()
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr1,
        now_dt=dt_campus(2026, 12, 2, 10, 5),
    ) == EXIT_OK
    out1 = json.loads(capsys.readouterr().out)
    assert out1["from_cache"] is False and out1["data"]["total_count"] == 3 and len(tr1.calls) == 2
    assert load_courses_cache(isolated_paths)["catalog"] == SAMPLE_CATALOG_FIXTURE

    # Case 2: jwxt semesters=[str] -> rejected as corrupt, auto-refetches (never crashes exit 1, even with --fresh)
    doc_bad_sems = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    doc_bad_sems["my_courses"]["semesters"] = ["2026-2027秋"]
    atomic_write_json(isolated_paths.courses_file, doc_bad_sems, compact=True)
    tr2 = FakeCourseTransport()
    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr2,
        now_dt=dt_campus(2026, 12, 2, 10, 10),
    ) == EXIT_OK
    out2 = json.loads(capsys.readouterr().out)
    assert out2["from_cache"] is False and out2["data"]["total_count"] == 3
    assert load_courses_cache(isolated_paths)["catalog"] == SAMPLE_CATALOG_FIXTURE

    # Case 3: status independently diagnoses valid catalog alongside corrupt my_courses before and after refresh
    doc_bad_src = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    doc_bad_src["my_courses"]["source"] = "invalid_source"
    atomic_write_json(isolated_paths.courses_file, doc_bad_src, compact=True)

    assert run_cli(["status"], paths=isolated_paths, credential_backend=backend) == EXIT_OK
    st_before = json.loads(capsys.readouterr().out)["data"]["caches"]["courses"]
    assert st_before["exists"] is True
    assert st_before["schema_compatible"] is False
    assert st_before["my_courses_compatible"] is False
    assert st_before["catalog_compatible"] is True
    assert st_before["catalog_semesters"] == 1
    assert st_before["has_my_courses"] is False

    assert run_cli(
        ["courses", "mine", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeCourseTransport(),
        now_dt=dt_campus(2026, 12, 2, 10, 15),
    ) == EXIT_OK
    _ = capsys.readouterr()

    assert run_cli(["status"], paths=isolated_paths, credential_backend=backend) == EXIT_OK
    st_after = json.loads(capsys.readouterr().out)["data"]["caches"]["courses"]
    assert st_after["schema_compatible"] is True
    assert st_after["my_courses_compatible"] is True
    assert st_after["catalog_compatible"] is True
    assert st_after["catalog_semesters"] == 1
    assert st_after["has_my_courses"] is True


def test_courses_mine_fresh_debounce(isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]) -> None:
    """`courses mine --fresh` within 15s debounce returns cached schedule with warning and zero network calls."""
    from datetime import datetime
    from nwpu_campus.errors import CAMPUS_TZ

    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CRS_DEBOUNCE")
    backend = FakeCredentialBackend(initial_token=tok)

    assert (
        run_cli(
            ["courses", "mine", "--date", "2026-12-02"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: FakeCourseTransport(),
            now_dt=datetime(2026, 12, 2, 14, 0, 0, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    _ = capsys.readouterr()

    # Within 15s debounce -> zero network calls, cached response + debounce warning
    assert (
        run_cli(
            ["courses", "mine", "--date", "2026-12-02", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit debounce")),
            now_dt=datetime(2026, 12, 2, 14, 0, 10, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_deb = json.loads(capsys.readouterr().out)
    assert out_deb["from_cache"] is True
    assert any("防抖" in w for w in out_deb["warnings"])

    # Past 15s debounce -> live refresh runs
    t_live = FakeCourseTransport()
    assert (
        run_cli(
            ["courses", "mine", "--date", "2026-12-02", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: t_live,
            now_dt=datetime(2026, 12, 2, 14, 0, 20, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_live = json.loads(capsys.readouterr().out)
    assert out_live["from_cache"] is False
    assert len(t_live.calls) == 2
