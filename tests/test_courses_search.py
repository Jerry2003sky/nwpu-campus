"""Isolated tests for Phase 3 school-wide single-course & teacher search (`courses search`)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from nwpu_campus.auth import perform_logout
from nwpu_campus.campus import BUILTIN_SCHEDULES
from nwpu_campus.cli import run_cli
from nwpu_campus.catalog import (
    SEARCH_CACHE_MAX_ROWS,
    SEARCH_MAX_FETCH_ROWS,
    search_courses,
    sync_course_catalog,
)
from nwpu_campus.catalog_core import (
    classify_course_query,
    extract_raw_lesson_search_page,
    format_weeks_compact,
    is_broad_single_cjk_search,
    parse_weekday_arg,
    search_course_rows,
)
from nwpu_campus.errors import (
    EXIT_AUTH,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_UPSTREAM_ERROR,
    AccountChangedError,
    AuthRequiredError,
    InvalidArgsError,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.sites import JwxtSite
from nwpu_campus.store import (
    atomic_write_json,
    cache_freshness_summary,
    load_courses_all_parts,
    load_courses_cache,
    load_courses_parts,
    merge_catalog_building,
    merge_my_courses_unlocked,
    merge_search_cache,
    validate_raw_courses,
)
from tests.conftest import (
    FakeCredentialBackend,
    FakeTransport,
    dt_campus,
    make_fake_jwt,
    make_raw_b_room,
    make_sample_meta,
)

SEM_362 = {
    "id": 362,
    "code": "2026-20271",
    "nameZh": "2026-2027秋",
    "startDate": "2026-08-31",
    "endDate": "2027-01-17",
}
SEM_363 = {
    "id": 363,
    "code": "2026-20272",
    "nameZh": "2026-2027春",
    "startDate": "2027-02-22",
    "endDate": "2027-07-11",
}


def _make_upstream_row(
    *,
    code: str = "U01M10001.01",
    course_code: str = "U01M10001",
    course_name: str = "机器学习",
    teachers: list[str] | None = None,
    dtp_text: str | None = "1~16周 周三 第七节~第八节 长安校区 教西D-301",
    campus: str = "长安校区",
    open_dept: str = "计算机学院",
    course_type: str = "专业核心课",
    credits: int | float | None = 3,
    total_hours: int | None = 48,
    exam_mode: str = "考试",
    teach_lang: str = "汉语教学课",
    std_count: int | None = 85,
    limit_count: int | None = 120,
    semester: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t_list = teachers if teachers is not None else ["教师甲"]
    return {
        "code": code,
        "nameZh": "01",
        "campus": {"id": 3 if "长安" in campus else 2, "nameZh": campus},
        "openDepartment": {"id": 10, "nameZh": open_dept, "telephone": "029-00000000"},
        "courseType": {"id": 101, "nameZh": course_type},
        "credits": None,
        "examMode": {"id": 1, "nameZh": exam_mode},
        "teachLang": {"id": 4, "nameZh": teach_lang},
        "stdCount": std_count,
        "limitCount": limit_count,
        "requiredPeriodInfo": {"total": total_hours, "weeks": 16},
        "teacherAssignmentStr": f"{t_list[0]}(1000000001)" if t_list else "",
        "teacherAssignmentList": [{"person": {"nameZh": nm}} for nm in t_list],
        "course": {
            "code": course_code,
            "nameZh": course_name,
            "credits": credits,
            "textbooks": [{"nameZh": "冗余教材字段"}],
        },
        "scheduleText": {
            "dateTimePlaceText": {"textZh": dtp_text} if dtp_text is not None else None,
        },
        "semester": semester or SEM_362,
    }


class FakeSearchTransport:
    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        total_rows: int | None = None,
        semester_id: int = 362,
        semesters: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.rows = rows
        self.total_rows = len(rows) if total_rows is None else total_rows
        self.semester_id = semester_id
        self.semesters = semesters or [{"id": semester_id, "nameZh": "2026-2027秋"}]
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def __enter__(self) -> FakeSearchTransport:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def jwxt_fetch_lesson_search_context(self) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {
            "identify": "SYNTH_ID",
            "semester_id": self.semester_id,
            "semesters": self.semesters,
        }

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
        page_size: int = 200,
    ) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        self.calls.append(
            {
                "semester_id": semester_id,
                "campus_id": campus_id,
                "building_id": building_id,
                "course_name_like": course_name_like,
                "course_code_like": course_code_like,
                "section_code_like": section_code_like,
                "teacher_name_like": teacher_name_like,
                "page_num": page_num,
                "page_size": page_size,
            }
        )
        sliced = self.rows[:page_size]
        return {
            "data": sliced,
            "_page_": {
                "currentPage": page_num,
                "rowsInPage": len(sliced),
                "rowsPerPage": page_size,
                "totalRows": self.total_rows,
                "totalPages": 1 if self.total_rows else 0,
            },
        }


def _seed_catalog_building(
    paths: AppPaths,
    building: str,
    rows: list[dict[str, Any]],
    *,
    campus: str = "changan",
    semester_id: int = 362,
    semester_meta: dict[str, Any] | None = None,
    synced_at: str = "2026-12-01T10:00:00+08:00",
) -> None:
    merge_catalog_building(
        paths,
        semester_id,
        campus,
        building,
        {
            "complete": True,
            "synced_at": synced_at,
            "total_rows": len(rows),
            "rows": rows,
        },
        semester_meta=semester_meta or (SEM_362 if semester_id == 362 else SEM_363),
    )


def test_extract_raw_lesson_search_page_catalog_vs_search_whitelist() -> None:
    payload = {
        "data": [_make_upstream_row()],
        "_page_": {"currentPage": 1, "rowsPerPage": 200, "totalRows": 1, "totalPages": 1},
    }
    # Default (sync-catalog): only the 5 core clue fields, zero extended metadata.
    cat_rows, page_info, sem_meta = extract_raw_lesson_search_page(payload)
    assert page_info["total_rows"] == 1
    assert sem_meta is not None and sem_meta["id"] == 362
    assert set(cat_rows[0].keys()) == {"code", "courseCode", "courseName", "teachers", "dateTimePlaceText"}

    # Extended (courses search): 7 static metadata fields, no stdCount/limitCount or PII.
    search_rows, _, _ = extract_raw_lesson_search_page(payload, include_extended_meta=True)
    row = search_rows[0]
    assert row["courseName"] == "机器学习"
    assert row["courseCode"] == "U01M10001"
    assert row["code"] == "U01M10001.01"
    assert row["teachers"] == ["教师甲"]
    assert row["campus"] == "长安校区"
    assert row["openDepartment"] == "计算机学院"
    assert row["courseType"] == "专业核心课"
    assert row["credits"] == 3
    assert row["totalHours"] == 48
    assert row["examMode"] == "考试"
    assert row["teachLang"] == "汉语教学课"
    assert "stdCount" not in row
    assert "limitCount" not in row
    assert "teacherAssignmentStr" not in row
    assert "textbooks" not in row
    assert "1000000001" not in json.dumps(row, ensure_ascii=False)


def test_core_query_classification_and_week_formatting() -> None:
    assert classify_course_query("M01M11117") == "course_code"
    assert classify_course_query("U07M11001.01") == "section_code"
    assert classify_course_query("机器学习") == "course_name"
    assert classify_course_query("Python") == "course_name"
    assert classify_course_query("微积分I") == "course_name"

    assert is_broad_single_cjk_search("学", None) is True
    assert is_broad_single_cjk_search(None, "张") is True
    assert is_broad_single_cjk_search("学", "张") is False
    assert is_broad_single_cjk_search("体育", None) is False
    assert is_broad_single_cjk_search("A", None) is False

    assert format_weeks_compact({1, 2, 3, 4}) == "1–4周"
    assert format_weeks_compact({14}) == "14周"
    assert format_weeks_compact({1, 3, 5, 7}) == "1–7(单)周"
    assert format_weeks_compact({2, 4, 6, 8}) == "2–8(双)周"
    assert format_weeks_compact({1, 2, 3, 6, 7}) == "1–3,6–7周"

    assert parse_weekday_arg("3") == 3
    assert parse_weekday_arg("周三") == 3
    assert parse_weekday_arg("星期天") == 7
    with pytest.raises(InvalidArgsError):
        parse_weekday_arg("周八")


def test_search_course_rows_non_teaching_venues_dedup_summary_and_date_filter() -> None:
    rows = [
        # Duplicate teaching-building section (same code across two catalog buildings)
        {
            "code": "U07M10001.01",
            "courseCode": "U07M10001",
            "courseName": "微积分I（上）",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "openDepartment": "数学学院",
            "credits": 5,
            "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西D-101; 1~16周 周三 第三节~第四节 长安校区 教东B1-202",
        },
        {
            "code": "U07M10001.01",
            "courseCode": "U07M10001",
            "courseName": "微积分I（上）",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西D-101; 1~16周 周三 第三节~第四节 长安校区 教东B1-202",
        },
        # Exact match course in non-teaching lab venue
        {
            "code": "U07M10000.01",
            "courseCode": "U07M10000",
            "courseName": "微积分",
            "teachers": ["教师乙"],
            "campus": "长安校区",
            "openDepartment": "数学学院",
            "credits": 4,
            "dateTimePlaceText": "1~16周 周三 第七节~第八节 长安校区 物理实验楼201",
        },
        # Online session
        {
            "code": "U07M10002.01",
            "courseCode": "U07M10002",
            "courseName": "微积分研讨",
            "teachers": ["教师丙"],
            "campus": "长安校区",
            "dateTimePlaceText": "1~16周 周五 第十一节~第十二节 线上授课",
        },
    ]

    # Full search with limit=2: summary remains untruncated (3 distinct courses), exact match ranked first.
    res = search_course_rows(
        rows,
        query="微积分",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
        limit=2,
    )
    assert res["total_courses"] == 3
    assert res["total_matched"] == 3
    assert res["truncated"] is True
    assert len(res["course_summary"]) == 3
    assert len(res["sections"]) == 2
    assert res["sections"][0]["course_name"] == "微积分"
    assert res["sections"][0]["sessions"][0] == {
        "weeks": "1–16周",
        "weekdays": [3],
        "units": "7-8",
        "time": "14:00-15:40",
        "location": "物理实验楼201",
    }

    # Date filter (2026-12-09 is Wednesday of week 15): single filtered `sessions`, `other_sessions_count`, no `matched_sessions`.
    res_day = search_course_rows(
        rows,
        query="微积分",
        campus_key="changan",
        target_date=date(2026, 12, 9),
        jwxt_week=15,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
        limit=20,
    )
    assert res_day["total_matched"] == 2
    s0, s1 = res_day["sections"][0], res_day["sections"][1]
    assert s0["course_name"] == "微积分"
    assert s0["sessions"][0]["time"] == "14:00-15:40"
    assert s0["sessions"][0]["weekdays"] == [3]
    assert s0["other_sessions_count"] == 0
    assert "matched_sessions" not in s0
    assert "schedule_raw" not in s0
    assert "std_count" not in s0 and "limit_count" not in s0
    assert "credits" not in s0 and "open_department" not in s0
    assert res_day["course_summary"][0]["credits"] == 4
    assert res_day["course_summary"][0]["open_department"] == "数学学院"
    assert "campus" not in s0["sessions"][0] and "campus_key" not in s0["sessions"][0]
    assert "building" not in s0["sessions"][0] and "room_join_key" not in s0["sessions"][0]
    assert "is_online" not in s0["sessions"][0]
    assert s1["course_name"] == "微积分I（上）"
    assert len(s1["sessions"]) == 1
    assert s1["sessions"][0]["time"] == "10:30-12:10"
    assert s1["other_sessions_count"] == 1

    # Online course preserved when queried by weekday 5.
    res_online = search_course_rows(
        rows,
        query="微积分",
        campus_key="changan",
        target_weekday=5,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
        limit=20,
    )
    assert res_online["total_matched"] == 1
    assert res_online["sections"][0]["sessions"][0]["is_online"] is True


def test_cross_campus_section_weekday_filter_respects_campus_scope() -> None:
    rows = [
        {
            "code": "U09M20001.01",
            "courseCode": "U09M20001",
            "courseName": "跨校区课程",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西D-101; 1~16周 周三 第三节~第四节 友谊校区 诚字楼201",
        }
    ]
    res = search_course_rows(
        rows,
        query="跨校区课程",
        campus_key="changan",
        target_weekday=3,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert res["total_matched"] == 0


def test_search_cache_store_ttl_semester_lru_and_logout_preservation(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    # Seed my_courses + catalog + search_cache
    merge_my_courses_unlocked(
        isolated_paths,
        {
            "account_hash": "acc-hash-1",
            "fetched_at": now.isoformat(timespec="seconds"),
            "source": "jwxt",
            "semester": {"id": 362, "name": "2026-2027秋", "code": "2026-20271", "startDate": "2026-08-31", "endDate": "2027-01-17"},
            "semesters": [SEM_362],
            "jwxt_activities": [],
            "axxt_weeks": None,
            "axxt_items_by_week": None,
        },
    )
    _seed_catalog_building(isolated_paths, "教学西楼D座", [{"courseName": "课程A", "teachers": ["教师甲"], "dateTimePlaceText": None}])

    # Expired entry pruned, multi-semester entries coexist, and max_entries=2 enforced across semesters.
    old_ts = (now - timedelta(days=10)).isoformat(timespec="seconds")
    merge_search_cache(
        isolated_paths,
        "362|name:过期课|t:|c:changan",
        {"semester_id": 362, "semester": SEM_362, "fetched_at": old_ts, "total_rows": 0, "rows": []},
        now=now - timedelta(days=10),
    )
    merge_search_cache(
        isolated_paths,
        "363|name:下学期课|t:|c:changan",
        {"semester_id": 363, "semester": SEM_363, "fetched_at": now.isoformat(timespec="seconds"), "total_rows": 0, "rows": []},
        now=now,
        max_entries=3,
    )
    for i in range(3):
        ts = (now + timedelta(minutes=i + 1)).isoformat(timespec="seconds")
        merge_search_cache(
            isolated_paths,
            f"362|name:课{i}|t:|c:changan",
            {"semester_id": 362, "semester": SEM_362, "fetched_at": ts, "total_rows": 0, "rows": []},
            now=now + timedelta(minutes=i + 1),
            max_entries=2,
        )

    mc, cat, entries, ver_ok = load_courses_all_parts(isolated_paths)
    assert ver_ok is True
    assert mc is not None
    assert "362" in cat
    assert set(entries.keys()) == {"362|name:课1|t:|c:changan", "362|name:课2|t:|c:changan"}

    summary = cache_freshness_summary(isolated_paths)
    assert summary["courses"]["search_cache_compatible"] is True
    assert summary["courses"]["search_cache_entries"] == 2

    # Logout clears my_courses while preserving both catalog and search_cache.
    backend = FakeCredentialBackend(make_fake_jwt("SYNTH_USER_01", 4102444800))
    perform_logout(isolated_paths, remove_all=False, credential_backend=backend)
    mc2, cat2, entries2, ver_ok2 = load_courses_all_parts(isolated_paths)
    assert ver_ok2 is True
    assert mc2 is None
    assert "362" in cat2
    assert len(entries2) == 2

    # Corrupt search_cache never drops valid catalog in either load_courses_all_parts or load_courses_parts.
    raw_doc = load_courses_cache(isolated_paths)
    assert raw_doc is not None
    raw_doc["search_cache"] = {"entries": "corrupt"}
    atomic_write_json(isolated_paths.courses_file, raw_doc, compact=True)
    assert validate_raw_courses(raw_doc) is False
    _mc3, cat3, entries3, ver_ok3 = load_courses_all_parts(isolated_paths)
    assert ver_ok3 is True
    assert "362" in cat3
    assert entries3 == {}
    _mc4, cat4, ver_ok4 = load_courses_parts(isolated_paths)
    assert ver_ok4 is True
    assert "362" in cat4


def test_search_courses_live_cache_superset_and_debounce(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    rows = [
        _make_upstream_row(code="U01.01", course_code="U01", course_name="机器学习", campus="长安校区"),
        _make_upstream_row(
            code="U01.02",
            course_code="U01",
            course_name="机器学习",
            campus="友谊校区",
            dtp_text="1~16周 周四 第七节~第八节 友谊校区 西馆XB105",
        ),
    ]
    transport = FakeSearchTransport(rows)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}

    # First call with --campus 全校 fetches live once and writes campus:all cache.
    resp1 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        campus_arg="全校",
        transport_factory=lambda: transport,
        now_dt=now,
    )
    assert resp1["ok"] is True
    assert resp1["from_cache"] is False
    assert resp1["data"]["coverage"]["scope"] == "live_search"
    assert resp1["data"]["coverage"]["cached_for_reuse"] is True
    assert resp1["data"]["total_matched"] == 2
    assert len(transport.calls) == 1
    assert transport.calls[0]["campus_id"] is None
    assert transport.calls[0]["course_name_like"] == "机器学习"

    # Follow-up on default campus (长安) with weekday reuses the campus:all cache with 0 network calls.
    resp2 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        weekday_arg="周三",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should hit search_cache")),
        now_dt=now + timedelta(minutes=5),
    )
    assert resp2["from_cache"] is True
    assert resp2["data"]["coverage"]["scope"] == "search_cache"
    assert resp2["data"]["total_matched"] == 1
    assert resp2["data"]["sections"][0]["campus_key"] == "changan"

    # --fresh within 15s debounce returns cached result with warning.
    resp3 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        campus_arg="全校",
        fresh=True,
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should hit debounce")),
        now_dt=now + timedelta(seconds=5),
    )
    assert resp3["from_cache"] is True
    assert resp3["data"]["coverage"]["scope"] == "search_cache"
    assert any("防抖" in w for w in resp3["warnings"])


def test_search_courses_thresholds_single_cjk_and_default_campus_zero_hint(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}

    # 1) > SEARCH_MAX_FETCH_ROWS (200) -> truncated_upstream=True, NOT cached.
    many_rows = [_make_upstream_row(code=f"U99.{i:03d}", course_name=f"英语课{i}") for i in range(SEARCH_MAX_FETCH_ROWS)]
    t_trunc = FakeSearchTransport(many_rows, total_rows=350)
    r_trunc = search_courses(
        isolated_paths,
        cfg,
        query_arg="英语课",
        campus_arg="全校",
        transport_factory=lambda: t_trunc,
        now_dt=now,
    )
    assert r_trunc["data"]["coverage"]["truncated_upstream"] is True
    assert r_trunc["data"]["coverage"]["cached_for_reuse"] is False
    assert any("截断" in w for w in r_trunc["warnings"])
    assert load_courses_all_parts(isolated_paths)[2] == {}

    # 2) 131..200 rows -> not truncated_upstream, but exceeds SEARCH_CACHE_MAX_ROWS (130), NOT cached.
    mid_count = SEARCH_CACHE_MAX_ROWS + 5
    mid_rows = [_make_upstream_row(code=f"U88.{i:03d}", course_name=f"英语{i}") for i in range(mid_count)]
    t_mid = FakeSearchTransport(mid_rows, total_rows=mid_count)
    r_mid = search_courses(
        isolated_paths,
        cfg,
        query_arg="英语",
        campus_arg="全校",
        transport_factory=lambda: t_mid,
        now_dt=now,
    )
    assert r_mid["data"]["coverage"]["truncated_upstream"] is False
    assert r_mid["data"]["coverage"]["cached_for_reuse"] is False
    assert load_courses_all_parts(isolated_paths)[2] == {}

    # 3) Single CJK broad query -> NOT cached even with few rows.
    t_cjk = FakeSearchTransport([_make_upstream_row(code="U77.01", course_name="学科导论")], total_rows=1)
    r_cjk = search_courses(
        isolated_paths,
        cfg,
        query_arg="学",
        transport_factory=lambda: t_cjk,
        now_dt=now,
    )
    assert r_cjk["data"]["total_matched"] == 1
    assert r_cjk["data"]["coverage"]["cached_for_reuse"] is False
    assert load_courses_all_parts(isolated_paths)[2] == {}

    # 4) Default campus zero match emits cross-campus hint warning.
    t_empty = FakeSearchTransport([], total_rows=0)
    r_empty = search_courses(
        isolated_paths,
        cfg,
        query_arg="友谊独有课",
        transport_factory=lambda: t_empty,
        now_dt=now,
    )
    assert r_empty["data"]["total_matched"] == 0
    assert any("友谊" in w and "全校" in w for w in r_empty["warnings"])


def test_search_courses_building_catalog_offline_and_upstream_fallback(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    _seed_catalog_building(
        isolated_paths,
        "教学西楼D座",
        [
            {
                "code": "U02.01",
                "courseCode": "U02",
                "courseName": "数据结构",
                "teachers": ["教师丁"],
                "dateTimePlaceText": "1~16周 周二 第三节~第四节 长安校区 教西D-301",
            }
        ],
    )

    # Explicit complete building hits catalog offline with 0 network calls.
    r_bldg = search_courses(
        isolated_paths,
        cfg,
        query_arg="数据结构",
        building_arg="教西D",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should use catalog offline")),
        now_dt=now,
    )
    assert r_bldg["from_cache"] is True
    assert r_bldg["data"]["coverage"]["scope"] == "catalog_buildings"
    assert r_bldg["data"]["total_matched"] == 1

    # Upstream error gracefully falls back to synced catalog buildings with stale=True.
    t_fail = FakeSearchTransport([], error=UpstreamError("教务暂时不可用", stage="api_fetch", http_status=503))
    r_fb = search_courses(
        isolated_paths,
        cfg,
        query_arg="数据结构",
        transport_factory=lambda: t_fail,
        now_dt=now,
    )
    assert r_fb["ok"] is True
    assert r_fb["from_cache"] is True
    assert r_fb["data"]["coverage"]["scope"] == "catalog_fallback"
    assert r_fb["data"]["coverage"]["stale"] is True
    assert r_fb["data"]["coverage"]["indexed_scope"] == {"changan": ["教学西楼D座"]}
    assert r_fb["data"]["total_matched"] == 1
    assert any("降级" in w for w in r_fb["warnings"])


def test_cli_courses_search_end_to_end_and_validation(
    isolated_paths: AppPaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    t = FakeSearchTransport(
        [_make_upstream_row(code="M01M11117.01", course_code="M01M11117", course_name="人工智能导论", campus="长安校区")]
    )

    rc = run_cli(
        ["courses", "search", "--query", "M01M11117"],
        paths=isolated_paths,
        transport_factory_override=lambda: t,
        now_dt=now,
    )
    assert rc == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["data"]["total_matched"] == 1
    assert t.calls[0]["course_code_like"] == "M01M11117"
    assert t.calls[0]["course_name_like"] is None
    assert t.calls[0]["campus_id"] == 3

    # Missing both --query and --teacher -> EXIT_INVALID_ARGS
    rc_bad1 = run_cli(["courses", "search"], paths=isolated_paths, now_dt=now)
    assert rc_bad1 == EXIT_INVALID_ARGS
    capsys.readouterr()

    # --date and --weekday conflict -> EXIT_INVALID_ARGS
    rc_bad2 = run_cli(
        ["courses", "search", "--query", "微积分", "--date", "today", "--weekday", "3"],
        paths=isolated_paths,
        now_dt=now,
    )
    assert rc_bad2 == EXIT_INVALID_ARGS
    capsys.readouterr()

    # --building with --campus 全校 -> EXIT_INVALID_ARGS
    rc_bad3 = run_cli(
        ["courses", "search", "--query", "微积分", "--campus", "全校", "--building", "教西D"],
        paths=isolated_paths,
        now_dt=now,
    )
    assert rc_bad3 == EXIT_INVALID_ARGS
    capsys.readouterr()

    # Invalid --campus hint includes 全校/all
    rc_bad4 = run_cli(
        ["courses", "search", "--query", "微积分", "--campus", "火星"],
        paths=isolated_paths,
        now_dt=now,
    )
    assert rc_bad4 == EXIT_INVALID_ARGS
    bad4_out = json.loads(capsys.readouterr().out)
    assert "全校" in (bad4_out.get("hint") or "") and "all" in (bad4_out.get("hint") or "")

    # Upstream error with no catalog -> EXIT_UPSTREAM_ERROR
    t_err = FakeSearchTransport([], error=UpstreamError("教务离线", stage="api_fetch", http_status=503))
    rc_err = run_cli(
        ["courses", "search", "--query", "全新课程"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_err,
        now_dt=now,
    )
    assert rc_err == EXIT_UPSTREAM_ERROR
    capsys.readouterr()


def test_section_code_routing_stale_fallback_and_superset_freshness(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}

    # 1) Section code with dot (`U01M10001.01`) routes to `section_code_like` (`codeLike`), not `course_code_like`.
    t_sec = FakeSearchTransport([_make_upstream_row(code="U01M10001.01", course_code="U01M10001", course_name="机器学习")])
    r_sec = search_courses(
        isolated_paths,
        cfg,
        query_arg="U01M10001.01",
        transport_factory=lambda: t_sec,
        now_dt=now,
    )
    assert r_sec["data"]["total_matched"] == 1
    assert t_sec.calls[0]["section_code_like"] == "U01M10001.01"
    assert t_sec.calls[0]["course_code_like"] is None
    assert t_sec.calls[0]["course_name_like"] is None

    # 2) Expired exact `campus:changan` entry must NOT shadow a fresher `campus:all` superset entry.
    expired_ts = (now - timedelta(days=10)).isoformat(timespec="seconds")
    fresh_ts = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    merge_search_cache(
        isolated_paths,
        "362|name:微积分|t:|c:changan",
        {
            "semester_id": 362,
            "semester": SEM_362,
            "fetched_at": expired_ts,
            "total_rows": 1,
            "rows": [{"code": "OLD.01", "courseCode": "OLD", "courseName": "微积分旧", "teachers": ["教师甲"], "campus": "长安校区", "dateTimePlaceText": None}],
        },
        now=now - timedelta(days=10),
    )
    merge_search_cache(
        isolated_paths,
        "362|name:微积分|t:|c:all",
        {
            "semester_id": 362,
            "semester": SEM_362,
            "fetched_at": fresh_ts,
            "total_rows": 1,
            "rows": [{"code": "NEW.01", "courseCode": "NEW", "courseName": "微积分新", "teachers": ["教师乙"], "campus": "长安校区", "dateTimePlaceText": None}],
        },
        now=now,
        ttl_days=30,
    )
    r_sup = search_courses(
        isolated_paths,
        cfg,
        query_arg="微积分",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should reuse fresher campus:all entry")),
        now_dt=now,
    )
    assert r_sup["from_cache"] is True
    assert r_sup["data"]["sections"][0]["course_name"] == "微积分新"

    # 3) Upstream failure falls back to expired search_cache (`scope: search_cache_stale`, `stale: true`) even without catalog.
    t_down = FakeSearchTransport([], error=UpstreamError("教务维护", stage="api_fetch", http_status=503))
    r_stale = search_courses(
        isolated_paths,
        cfg,
        query_arg="微积分",
        transport_factory=lambda: t_down,
        now_dt=now + timedelta(days=10),
    )
    assert r_stale["ok"] is True
    assert r_stale["from_cache"] is True
    assert r_stale["data"]["coverage"]["scope"] == "search_cache_stale"
    assert r_stale["data"]["coverage"]["stale"] is True
    assert r_stale["data"]["total_matched"] == 1

    # 4) Out-of-semester `--date` does NOT emit misleading cross-campus zero-match hint.
    r_oos = search_courses(
        isolated_paths,
        cfg,
        query_arg="微积分",
        date_arg="2027-08-01",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should hit fresh search_cache")),
        now_dt=now,
    )
    assert r_oos["data"]["total_matched"] == 0
    assert any("不在当前学期" in w for w in r_oos["warnings"])
    assert not any("友谊" in w for w in r_oos["warnings"])


def test_empty_result_without_semester_dates_not_cached(isolated_paths: AppPaths) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    t_empty = FakeSearchTransport([], total_rows=0)
    resp = search_courses(
        isolated_paths,
        cfg,
        query_arg="不存在的课程",
        transport_factory=lambda: t_empty,
        now_dt=now,
    )
    assert resp["data"]["total_matched"] == 0
    assert resp["data"]["coverage"]["cached_for_reuse"] is False
    assert load_courses_all_parts(isolated_paths)[2] == {}


def _seed_my_courses_semesters(paths: AppPaths, now: Any, semesters: list[dict[str, Any]]) -> None:
    merge_my_courses_unlocked(
        paths,
        {
            "account_hash": "acc-hash-1",
            "fetched_at": now.isoformat(timespec="seconds"),
            "source": "jwxt",
            "semester": semesters[0],
            "semesters": semesters,
            "jwxt_activities": [],
            "axxt_weeks": None,
            "axxt_items_by_week": None,
        },
    )


def test_empty_tombstone_holiday_superset_and_building_override(isolated_paths: AppPaths) -> None:
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    holiday = dt_campus(2027, 1, 25, 10, 0)
    _seed_my_courses_semesters(isolated_paths, holiday, [SEM_362, SEM_363])

    # 1) Holiday query for unscheduled next semester (363) gets empty -> 3 days later published -> calls transport.
    t_empty = FakeSearchTransport([], total_rows=0, semester_id=363, semesters=[SEM_362, SEM_363])
    r1 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: t_empty,
        now_dt=holiday,
    )
    assert r1["data"]["total_matched"] == 0
    assert r1["data"]["coverage"]["cached_for_reuse"] is False
    assert r1["data"]["coverage"]["scope"] == "live_search"

    t_pub = FakeSearchTransport(
        [_make_upstream_row(code="U01.01", course_name="机器学习", semester=SEM_363)],
        semester_id=363,
        semesters=[SEM_362, SEM_363],
    )
    r2 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: t_pub,
        now_dt=holiday + timedelta(days=3),
    )
    assert r2["from_cache"] is False
    assert r2["data"]["total_matched"] == 1
    assert r2["data"]["coverage"]["cached_for_reuse"] is True
    assert len(t_pub.calls) == 1

    # 2) Existing non-empty cache + --fresh returns empty -> next normal query calls transport instead of resurrecting.
    t_stop = FakeSearchTransport([], total_rows=0, semester_id=363, semesters=[SEM_362, SEM_363])
    r3 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        fresh=True,
        transport_factory=lambda: t_stop,
        now_dt=holiday + timedelta(days=4),
    )
    assert r3["data"]["total_matched"] == 0
    assert r3["data"]["coverage"]["cached_for_reuse"] is False

    t_recheck = FakeSearchTransport([], total_rows=0, semester_id=363, semesters=[SEM_362, SEM_363])
    r4 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: t_recheck,
        now_dt=holiday + timedelta(days=5),
    )
    assert r4["from_cache"] is False
    assert len(t_recheck.calls) == 1

    # 3) Newer exact-key empty tombstone overrides older campus:all non-empty superset.
    day1 = dt_campus(2026, 12, 1, 10, 0)
    t_all = FakeSearchTransport([_make_upstream_row(code="U05.01", course_name="停开课", campus="长安校区")])
    search_courses(isolated_paths, cfg, query_arg="停开课", campus_arg="全校", transport_factory=lambda: t_all, now_dt=day1)
    t_changan_empty = FakeSearchTransport([], total_rows=0)
    search_courses(
        isolated_paths,
        cfg,
        query_arg="停开课",
        campus_arg="长安",
        fresh=True,
        transport_factory=lambda: t_changan_empty,
        now_dt=day1 + timedelta(days=2),
    )
    t_day4 = FakeSearchTransport([], total_rows=0)
    r_day4 = search_courses(
        isolated_paths,
        cfg,
        query_arg="停开课",
        campus_arg="长安",
        transport_factory=lambda: t_day4,
        now_dt=day1 + timedelta(days=3),
    )
    assert r_day4["from_cache"] is False
    assert len(t_day4.calls) == 1

    # 4) Empty campus:all superset forces single-campus live query.
    t_all_empty = FakeSearchTransport([], total_rows=0)
    search_courses(isolated_paths, cfg, query_arg="空超集课", campus_arg="全校", transport_factory=lambda: t_all_empty, now_dt=day1)
    t_single = FakeSearchTransport([_make_upstream_row(code="U06.01", course_name="空超集课")])
    r_single = search_courses(
        isolated_paths,
        cfg,
        query_arg="空超集课",
        campus_arg="长安",
        transport_factory=lambda: t_single,
        now_dt=day1 + timedelta(hours=1),
    )
    assert r_single["from_cache"] is False
    assert len(t_single.calls) == 1

    # 5) Complete building catalog + newer empty tombstone skips catalog_buildings fast path, falls back with warning on error.
    _seed_catalog_building(
        isolated_paths,
        "教学西楼D座",
        [
            {
                "code": "U08.01",
                "courseCode": "U08",
                "courseName": "楼栋课",
                "teachers": ["教师甲"],
                "dateTimePlaceText": "1~16周 周三 第三节~第四节 长安校区 教西D-301",
            }
        ],
        synced_at="2026-12-01T10:00:00+08:00",
    )
    t_bldg_empty = FakeSearchTransport([], total_rows=0)
    search_courses(
        isolated_paths,
        cfg,
        query_arg="楼栋课",
        building_arg="教西D",
        fresh=True,
        transport_factory=lambda: t_bldg_empty,
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    )
    # Next day normal --building query skips catalog_buildings and tries live; on error falls back to catalog_fallback with warning.
    t_fail = FakeSearchTransport([], error=UpstreamError("网络超时", stage="api_fetch", http_status=504))
    r_bldg_fb = search_courses(
        isolated_paths,
        cfg,
        query_arg="楼栋课",
        building_arg="教西D",
        transport_factory=lambda: t_fail,
        now_dt=dt_campus(2026, 12, 3, 10, 0),
    )
    assert r_bldg_fb["data"]["coverage"]["scope"] == "catalog_fallback"
    assert r_bldg_fb["data"]["coverage"]["stale"] is True
    assert any("曾记录该查询为空结果" in w for w in r_bldg_fb["warnings"])

    # Expired empty tombstone (>7 days) neither preempts catalog_fallback nor blocks catalog_buildings.
    r_bldg_exp = search_courses(
        isolated_paths,
        cfg,
        query_arg="楼栋课",
        building_arg="教西D",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("expired empty must not block catalog_buildings")),
        now_dt=dt_campus(2026, 12, 15, 10, 0),
    )
    assert r_bldg_exp["data"]["coverage"]["scope"] == "catalog_buildings"

    r_exp_fb = search_courses(
        isolated_paths,
        cfg,
        query_arg="楼栋课",
        transport_factory=lambda: t_fail,
        now_dt=dt_campus(2026, 12, 15, 10, 0),
    )
    assert r_exp_fb["data"]["coverage"]["scope"] == "catalog_fallback"

    # 6) Upstream non-empty filtered to 0 locally by --weekday is still cached and reused offline.
    t_nonempty = FakeSearchTransport(
        [_make_upstream_row(code="U09.01", course_name="周三课", dtp_text="1~16周 周三 第三节~第四节 长安校区 教西D-101")]
    )
    r_loc0 = search_courses(
        isolated_paths,
        cfg,
        query_arg="周三课",
        weekday_arg="周五",
        transport_factory=lambda: t_nonempty,
        now_dt=day1,
    )
    assert r_loc0["data"]["total_matched"] == 0
    assert r_loc0["data"]["coverage"]["cached_for_reuse"] is True
    r_loc_hit = search_courses(
        isolated_paths,
        cfg,
        query_arg="周三课",
        weekday_arg="周三",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should reuse non-empty cache")),
        now_dt=day1 + timedelta(minutes=10),
    )
    assert r_loc_hit["from_cache"] is True
    assert r_loc_hit["data"]["total_matched"] == 1


def test_auth_failure_fallback_boundaries(
    isolated_paths: AppPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = dt_campus(2026, 12, 6, 20, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    _seed_catalog_building(
        isolated_paths,
        "教学西楼D座",
        [
            {
                "code": "U02.01",
                "courseCode": "U02",
                "courseName": "操作系统",
                "teachers": ["教师丁"],
                "dateTimePlaceText": "1~16周 周二 第三节~第四节 长安校区 教西D-301",
            }
        ],
    )
    merge_search_cache(
        isolated_paths,
        "362|name:机器学习|t:|c:changan",
        {
            "semester_id": 362,
            "semester": SEM_362,
            "fetched_at": (now - timedelta(days=10)).isoformat(timespec="seconds"),
            "total_rows": 1,
            "rows": [
                {
                    "code": "U01.01",
                    "courseCode": "U01",
                    "courseName": "机器学习",
                    "teachers": ["教师甲"],
                    "campus": "长安校区",
                    "dateTimePlaceText": "1~16周 周三 第七节~第八节 长安校区 教西D-301",
                }
            ],
        },
        now=now - timedelta(days=10),
    )

    # 1) record_error=True AuthRequiredError degrades to search_cache_stale and preserves custom hint verbatim.
    auth_err_keyring = AuthRequiredError("系统密码箱已锁定。", hint="请先解锁 macOS 钥匙串后重试。", record_error=True)
    r_sc = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: (_ for _ in ()).throw(auth_err_keyring),
        now_dt=now,
    )
    assert r_sc["data"]["coverage"]["scope"] == "search_cache_stale"
    assert r_sc["data"]["coverage"]["stale"] is True
    assert any("系统密码箱已锁定" in w and "解锁 macOS 钥匙串" in w for w in r_sc["warnings"])
    assert not any("教务实时开课搜索失败" in w for w in r_sc["warnings"])

    # 2) record_error=True AuthRequiredError degrades to catalog_fallback when no search_cache exists.
    r_cat = search_courses(
        isolated_paths,
        cfg,
        query_arg="操作系统",
        transport_factory=lambda: (_ for _ in ()).throw(auth_err_keyring),
        now_dt=now,
    )
    assert r_cat["data"]["coverage"]["scope"] == "catalog_fallback"
    assert r_cat["data"]["total_matched"] == 1
    assert any("解锁 macOS 钥匙串" in w for w in r_cat["warnings"])

    # 3) Real perform_logout + resolve_auth via CLI degrades to public snapshot with auth login hint.
    backend = FakeCredentialBackend(make_fake_jwt("SYNTH_USER_01", 4102444800))
    perform_logout(isolated_paths, remove_all=False, credential_backend=backend)
    monkeypatch.delenv("NWPU_CAMPUS_IDTOKEN", raising=False)
    rc_logout = run_cli(
        ["courses", "search", "--query", "机器学习"],
        paths=isolated_paths,
        credential_backend=backend,
        now_dt=now,
    )
    assert rc_logout == EXIT_OK
    out_logout = json.loads(capsys.readouterr().out)
    assert out_logout["data"]["coverage"]["scope"] == "search_cache_stale"
    assert any("nwpu-campus auth login" in w for w in out_logout["warnings"])

    # 4) Explicit invalid NWPU_CAMPUS_IDTOKEN (record_error=False) fails with EXIT_AUTH even with public snapshots.
    monkeypatch.setenv("NWPU_CAMPUS_IDTOKEN", "not-a-valid-jwt")
    rc_env = run_cli(
        ["courses", "search", "--query", "机器学习"],
        paths=isolated_paths,
        credential_backend=backend,
        now_dt=now,
    )
    assert rc_env == EXIT_AUTH
    out_env = json.loads(capsys.readouterr().out)
    assert out_env["error_code"] == "AUTH_REQUIRED"
    monkeypatch.delenv("NWPU_CAMPUS_IDTOKEN", raising=False)

    # 5) No snapshot + AuthRequiredError -> EXIT_AUTH.
    isolated_paths.courses_file.unlink()
    rc_none = run_cli(
        ["courses", "search", "--query", "机器学习"],
        paths=isolated_paths,
        credential_backend=backend,
        now_dt=now,
    )
    assert rc_none == EXIT_AUTH
    capsys.readouterr()

    # 6) AccountChangedError propagates untouched without degrading.
    with pytest.raises(AccountChangedError):
        search_courses(
            isolated_paths,
            cfg,
            query_arg="机器学习",
            transport_factory=lambda: (_ for _ in ()).throw(AccountChangedError("账号已变更", record_error=False)),
            now_dt=now,
        )


def test_sync_catalog_five_fields_and_corrupt_search_cache_isolation(
    isolated_paths: AppPaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = dt_campus(2026, 11, 28, 12, 0)
    t_sync = FakeSearchTransport(
        [
            _make_upstream_row(
                code="U10.01",
                course_code="U10",
                course_name="编译原理",
                dtp_text="1~16周 周六 第七节~第八节 长安校区 教西D-301",
            )
        ]
    )
    sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: t_sync,
        now_dt=now,
        page_delay_seconds=0.0,
    )
    _mc, cat, _ver_ok = load_courses_parts(isolated_paths)
    stored_row = cat["362"]["changan"]["教学西楼D座"]["rows"][0]
    assert set(stored_row.keys()) == {"code", "courseCode", "courseName", "teachers", "dateTimePlaceText"}

    # Legacy 5-field catalog row works cleanly in offline courses search (campus inferred, optional meta None).
    r_off = search_courses(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        query_arg="编译原理",
        building_arg="教西D",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should hit catalog_buildings")),
        now_dt=now,
    )
    assert r_off["data"]["coverage"]["scope"] == "catalog_buildings"
    sec = r_off["data"]["sections"][0]
    assert sec["campus_key"] == "changan"
    assert "credits" not in sec and "open_department" not in sec
    assert r_off["data"]["course_summary"][0]["credits"] is None
    assert r_off["data"]["course_summary"][0]["open_department"] is None

    # Corrupt search_cache never affects `rooms detail` reading `catalog`.
    raw_doc = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    raw_doc["search_cache"] = {"entries": "corrupt-data"}
    atomic_write_json(isolated_paths.courses_file, raw_doc, compact=True)
    meta = make_sample_meta(
        changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-301", seats=120)]},
        raw_weeks=[
            {"weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16", "semesterName": "2026-20271"},
            {"weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29", "semesterName": "2026-20271"},
        ],
    )
    atomic_write_json(isolated_paths.meta_file, meta)
    batch = {
        "教学西楼D座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        "6": [
                            {
                                "classroomName": "教西D-301",
                                "isIdle": True,
                                "unitList": ["1", "2", "3", "4", "5", "6", "9", "10", "11", "12", "13"],
                            }
                        ]
                    }
                },
            },
        }
    }
    rc = run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西D301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=batch),
        now_dt=now,
    )
    assert rc == EXIT_OK
    detail = json.loads(capsys.readouterr().out)["data"]
    assert detail["catalog_index"]["indexed"] is True
    assert detail["occupied_spans"][0]["clue_status"] == "scheduled_course"
    assert "编译原理" in (detail["occupied_spans"][0]["reason"] or "")


def test_filtered_sessions_no_leakage_week_range_and_default_limit_8(
    isolated_paths: AppPaths,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [
        {
            "code": "U20.01",
            "courseCode": "U20",
            "courseName": "跨楼栋课",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "dateTimePlaceText": (
                "1~8周 周一 第一节~第二节 长安校区 教西D-101; "
                "9~16周 周三 第三节~第四节 长安校区 教西A-202"
            ),
        },
        {
            "code": "U21.01",
            "courseCode": "U21",
            "courseName": "跨校区双段课",
            "teachers": ["教师乙"],
            "campus": "长安校区",
            "dateTimePlaceText": (
                "1~10周 周一 第一节~第二节 长安校区 教西D-101; "
                "11~16周 周四 第三节~第四节 友谊校区 诚字楼201"
            ),
        },
        {
            "code": "U22.01",
            "courseCode": "U22",
            "courseName": "未解析课",
            "teachers": ["教师丙"],
            "campus": "长安校区",
            "dateTimePlaceText": "另行通知",
        },
    ]

    # 1) --building 教西D filters out 教西A segment while preserving full week_range (1–16周).
    r_bldg = search_course_rows(
        rows,
        query="跨楼栋课",
        campus_key="changan",
        target_buildings=["教学西楼D座"],
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert r_bldg["total_matched"] == 1
    sec_b = r_bldg["sections"][0]
    assert len(sec_b["sessions"]) == 1
    assert sec_b["sessions"][0]["location"] == "教西D101"
    assert sec_b["other_sessions_count"] == 1
    assert sec_b["week_range"] == "1–16周"
    assert r_bldg["course_summary"][0]["week_range"] == "1–16周"

    # 2) --weekday and --date return only matching sessions, zero out-of-scope leakage.
    r_wd = search_course_rows(
        rows,
        query="跨楼栋课",
        campus_key="changan",
        target_weekday=3,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert len(r_wd["sections"][0]["sessions"]) == 1
    assert r_wd["sections"][0]["sessions"][0]["weekdays"] == [3]
    assert r_wd["sections"][0]["other_sessions_count"] == 1
    assert r_wd["sections"][0]["week_range"] == "1–16周"

    r_dt = search_course_rows(
        rows,
        query="跨楼栋课",
        campus_key="changan",
        target_date=date(2026, 12, 9),
        jwxt_week=15,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert len(r_dt["sections"][0]["sessions"]) == 1
    assert r_dt["sections"][0]["sessions"][0]["location"] == "教西A202"
    assert r_dt["sections"][0]["other_sessions_count"] == 1

    # 3) Cross-campus filter (--campus 长安) drops Youyi segment; all-campus keeps campus on differing segment only.
    r_cc = search_course_rows(
        rows,
        query="跨校区双段课",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert len(r_cc["sections"][0]["sessions"]) == 1
    assert r_cc["sections"][0]["sessions"][0]["location"] == "教西D101"
    assert r_cc["sections"][0]["other_sessions_count"] == 1

    r_all = search_course_rows(
        rows,
        query="跨校区双段课",
        campus_key=None,
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    segs_all = r_all["sections"][0]["sessions"]
    assert len(segs_all) == 2
    assert "campus" not in segs_all[0] and "campus_key" not in segs_all[0]
    assert segs_all[1]["campus_key"] == "youyi" and segs_all[1]["campus"] == "友谊校区"

    # 4) Unparseable schedule keeps schedule_raw; parsed omits it.
    r_unp = search_course_rows(
        rows,
        query="未解析课",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 9),
    )
    assert r_unp["sections"][0]["parse_ok"] is False
    assert r_unp["sections"][0]["schedule_raw"] == "另行通知"

    # 5) CLI default --limit is 8 while course_summary remains untruncated.
    ten_rows = [
        _make_upstream_row(code=f"U30.{i:02d}", course_code="U30", course_name="大学物理")
        for i in range(10)
    ]
    t_ten = FakeSearchTransport(ten_rows)
    rc = run_cli(
        ["courses", "search", "--query", "大学物理"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_ten,
        now_dt=dt_campus(2026, 12, 6, 20, 0),
    )
    assert rc == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["data"]["query"]["limit"] == 8
    assert out["data"]["total_matched"] == 10
    assert out["data"]["truncated"] is True
    assert len(out["data"]["sections"]) == 8
    assert out["data"]["course_summary"][0]["section_count"] == 10


def test_neutral_lesson_search_error_wording() -> None:
    class _FakeSession:
        auth_ctx = None

    adapter = JwxtSite(_FakeSession())  # type: ignore[arg-type]
    with pytest.raises(UpstreamError) as e_multi:
        adapter._raise_lesson_search_not_ready("multi_student_select", endpoint_template="jwxt:lesson-search")
    assert "同步" not in e_multi.value.message
    assert "全校开课查询" in e_multi.value.message

    class _FakePage:
        url = "https://jwxt.nwpu.edu.cn/student/for-std/lesson-search/index/123"

        def evaluate(self, _script: str) -> dict[str, Any]:
            return {"identify": None, "semester_id": None, "semesters": []}

    adapter.ensure_lesson_search_ready = lambda: (_FakePage(), True, "known_target")  # type: ignore[method-assign]
    with pytest.raises(UpstreamError) as e_ctx:
        adapter.fetch_lesson_search_context()
    assert "同步" not in e_ctx.value.message
    assert "全校开课查询" in e_ctx.value.message


def test_cross_semester_date_and_alternating_cache(isolated_paths: AppPaths) -> None:
    today_362 = dt_campus(2026, 12, 7, 10, 0)
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    _seed_my_courses_semesters(isolated_paths, today_362, [SEM_362, SEM_363])

    rows_by_sem = {
        362: [
            _make_upstream_row(
                code="U40.01",
                course_name="机器学习",
                dtp_text="1~16周 周三 第七节~第八节 长安校区 教西D-301",
                semester=SEM_362,
            )
        ],
        363: [
            _make_upstream_row(
                code="U41.01",
                course_name="机器学习",
                dtp_text="1~16周 周三 第七节~第八节 长安校区 教西D-302",
                semester=SEM_363,
            )
        ],
    }

    class _MultiSemTransport:
        def __init__(self) -> None:
            self.calls: list[int] = []
            self.warnings: list[str] = []

        def __enter__(self) -> _MultiSemTransport:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def jwxt_fetch_lesson_search_context(self) -> dict[str, Any]:
            return {"identify": "SYNTH", "semester_id": 362, "semesters": [SEM_362, SEM_363]}

        def jwxt_fetch_lesson_search_page(self, semester_id: int, identify: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(semester_id)
            rs = rows_by_sem.get(semester_id, [])
            return {
                "data": rs,
                "_page_": {"currentPage": 1, "rowsInPage": len(rs), "rowsPerPage": 200, "totalRows": len(rs), "totalPages": 1 if rs else 0},
            }

    t = _MultiSemTransport()

    # 1) Normal query (no --date) hits 362 live and caches it.
    r_362 = search_courses(isolated_paths, cfg, query_arg="机器学习", transport_factory=lambda: t, now_dt=today_362)
    assert r_362["data"]["semester"]["id"] == 362
    assert r_362["from_cache"] is False
    assert t.calls == [362]

    # 2) Explicit cross-semester --date 2027-02-24 (Wednesday of week 1 in 363) hits 363 live and caches it.
    r_363 = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        date_arg="2027-02-24",
        transport_factory=lambda: t,
        now_dt=today_362 + timedelta(minutes=1),
    )
    assert r_363["data"]["semester"]["id"] == 363
    assert r_363["data"]["query"]["week"] == 1
    assert r_363["data"]["total_matched"] == 1
    assert r_363["from_cache"] is False
    assert t.calls == [362, 363]

    # 3) Alternating normal (362) and cross-semester (363) queries both hit search_cache with 0 new network calls.
    r_362_hit = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("362 cache should still exist")),
        now_dt=today_362 + timedelta(minutes=2),
    )
    assert r_362_hit["from_cache"] is True
    assert r_362_hit["data"]["semester"]["id"] == 362

    r_363_hit = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        date_arg="2027-02-24",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("363 cache should still exist")),
        now_dt=today_362 + timedelta(minutes=3),
    )
    assert r_363_hit["from_cache"] is True
    assert r_363_hit["data"]["semester"]["id"] == 363
    assert r_363_hit["data"]["total_matched"] == 1

    # 4) Gap date (2027-01-25) falls back to today's semester (362) with out-of-semester warning;
    #    valid in-semester date with no class (2026-12-08 Tue) has NO semester warning.
    r_gap = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        date_arg="2027-01-25",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should reuse 362 cache")),
        now_dt=today_362 + timedelta(minutes=4),
    )
    assert r_gap["data"]["semester"]["id"] == 362
    assert r_gap["data"]["query"]["week"] is None
    assert any("不在当前学期" in w for w in r_gap["warnings"])

    r_no_class = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        date_arg="2026-12-08",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should reuse 362 cache")),
        now_dt=today_362 + timedelta(minutes=5),
    )
    assert r_no_class["data"]["semester"]["id"] == 362
    assert r_no_class["data"]["query"]["week"] == 15
    assert r_no_class["data"]["total_matched"] == 0
    assert not any("不在当前学期" in w for w in r_no_class["warnings"])

    # 5) Omitting --date during holiday (2027-01-25) preserves upcoming (363) holiday strategy.
    r_hol = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should reuse 363 cache")),
        now_dt=dt_campus(2027, 1, 25, 10, 0),
        ttl_days=60,
    )
    assert r_hol["data"]["semester"]["id"] == 363
    assert any("假期策略" in w for w in r_hol["warnings"])


def test_session_consolidation_and_course_metadata_hoisting() -> None:
    rows = [
        # 1) Calculus pattern: Mon/Wed 2~16 + Fri 2~15 same slot -> merges into 2–15 [1,3,5] + 16 [1,3].
        {
            "code": "UMSG11001.01",
            "courseCode": "UMSG11001",
            "courseName": "微积分I（上）",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "openDepartment": "数学与统计学院",
            "courseType": "学科基础课",
            "credits": 5.5,
            "totalHours": 88,
            "examMode": "考试",
            "teachLang": "汉语教学课",
            "dateTimePlaceText": (
                "2~16周 周一 第一节~第二节 长安校区 教西D-101; "
                "2~16周 周三 第一节~第二节 长安校区 教西D-101; "
                "2~15周 周五 第一节~第二节 长安校区 教西D-101"
            ),
        },
        # 2) Mixed teachLang on sibling section -> course_summary.teach_lang becomes None, both sections keep teach_lang.
        {
            "code": "UMSG11001.02",
            "courseCode": "UMSG11001",
            "courseName": "微积分I（上）",
            "teachers": ["教师乙"],
            "campus": "长安校区",
            "openDepartment": "数学与统计学院",
            "courseType": "学科基础课",
            "credits": 5.5,
            "totalHours": 88,
            "examMode": "考试",
            "teachLang": "全英文授课",
            "dateTimePlaceText": "2~17周 周二 第三节~第四节 长安校区 教西D-201; 2~17周 周四 第三节~第四节 长安校区 教西D-201",
        },
        # 3) Staggered overlapping ranges (Mon 1~10, Wed 6~16) stay 2 entries (must NOT fragment into 3).
        {
            "code": "U50.01",
            "courseCode": "U50",
            "courseName": "微积分专题",
            "teachers": ["教师丙"],
            "campus": "长安校区",
            "examMode": "考查",
            "teachLang": "汉语教学课",
            "dateTimePlaceText": "1~10周 周一 第一节~第二节 长安校区 教西D-102; 6~16周 周三 第一节~第二节 长安校区 教西D-102",
        },
    ]

    res = search_course_rows(
        rows,
        query="微积分",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 7),
        limit=8,
    )
    by_cs = {c["course_code"]: c for c in res["course_summary"]}
    cs0, cs1 = by_cs["UMSG11001"], by_cs["U50"]
    assert cs0["credits"] == 5.5
    assert cs0["exam_mode"] == "考试"
    assert cs0["teach_lang"] is None
    assert cs1["exam_mode"] == "考查"
    assert cs1["teach_lang"] == "汉语教学课"

    by_sec = {s["section_code"]: s for s in res["sections"]}
    sec0, sec1, sec2 = by_sec["UMSG11001.01"], by_sec["UMSG11001.02"], by_sec["U50.01"]
    # Uniform metadata omitted from sections; mixed `teach_lang` preserved on sections.
    assert "credits" not in sec0 and "exam_mode" not in sec0
    assert sec0["teach_lang"] == "汉语教学课"
    assert sec1["teach_lang"] == "全英文授课"
    assert "teach_lang" not in sec2 and "exam_mode" not in sec2

    # Week-pattern consolidation for Mon/Wed 2-16 + Fri 2-15.
    assert sec0["sessions"] == [
        {"weeks": "2–15周", "weekdays": [1, 3, 5], "units": "1-2", "time": "08:30-10:10", "location": "教西D101"},
        {"weeks": "16周", "weekdays": [1, 3], "units": "1-2", "time": "08:30-10:10", "location": "教西D101"},
    ]
    # Identical weeks merge into 1 entry.
    assert sec1["sessions"] == [
        {"weeks": "2–17周", "weekdays": [2, 4], "units": "3-4", "time": "10:30-12:10", "location": "教西D201"},
    ]
    # Staggered ranges stay 2 entries without splitting into 3.
    assert sec2["sessions"] == [
        {"weeks": "1–10周", "weekdays": [1], "units": "1-2", "time": "08:30-10:10", "location": "教西D102"},
        {"weeks": "6–16周", "weekdays": [3], "units": "1-2", "time": "08:30-10:10", "location": "教西D102"},
    ]


def test_multi_building_oldest_timestamp_prevents_stale_resurrection(isolated_paths: AppPaths) -> None:
    cfg = {"default_campus": "changan", "debounce_seconds": 15}
    dec1 = "2026-12-01T10:00:00+08:00"
    dec3 = "2026-12-03T10:00:00+08:00"

    # D synced Dec 1 (has course), Dec 2 live refresh returns empty tombstone, A synced Dec 3 (other course).
    _seed_catalog_building(
        isolated_paths,
        "教学西楼D座",
        [
            {
                "code": "U60.01",
                "courseCode": "U60",
                "courseName": "机器学习",
                "teachers": ["教师甲"],
                "dateTimePlaceText": "1~16周 周三 第七节~第八节 长安校区 教西D-301",
            }
        ],
        synced_at=dec1,
    )
    t_empty = FakeSearchTransport([], total_rows=0)
    search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        building_arg="教西D",
        fresh=True,
        transport_factory=lambda: t_empty,
        now_dt=dt_campus(2026, 12, 2, 10, 0),
    )
    _seed_catalog_building(
        isolated_paths,
        "教学西楼A座",
        [
            {
                "code": "U61.01",
                "courseCode": "U61",
                "courseName": "其他课程",
                "teachers": ["教师乙"],
                "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西A-101",
            }
        ],
        synced_at=dec3,
    )

    # 1) D old (Dec 1) + A new (Dec 3): combined query must NOT hit catalog_buildings; calls live transport.
    t_live = FakeSearchTransport([], total_rows=0)
    r_live = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        building_arg="教西D,教西A",
        transport_factory=lambda: t_live,
        now_dt=dt_campus(2026, 12, 4, 10, 0),
    )
    assert r_live["from_cache"] is False
    assert r_live["data"]["coverage"]["scope"] == "live_search"
    assert r_live["data"]["total_matched"] == 0
    assert len(t_live.calls) == 1

    # 2) Same mixed-age buildings on upstream failure: catalog_fallback reports oldest building timestamp (Dec 1).
    t_fail = FakeSearchTransport([], error=UpstreamError("教务超时", stage="api_fetch", http_status=504))
    r_fb = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        building_arg="教西D,教西A",
        transport_factory=lambda: t_fail,
        now_dt=dt_campus(2026, 12, 4, 11, 0),
    )
    assert r_fb["data"]["coverage"]["scope"] == "catalog_fallback"
    assert r_fb["fetched_at"] == dec1
    assert any("曾记录该查询为空结果" in w for w in r_fb["warnings"])

    # 3) Once BOTH D (Dec 5) and A (Dec 6) are newer than the latest empty tombstone (Dec 4), catalog_buildings serves offline with oldest (Dec 5).
    dec5 = "2026-12-05T10:00:00+08:00"
    dec6 = "2026-12-06T10:00:00+08:00"
    _seed_catalog_building(
        isolated_paths,
        "教学西楼D座",
        [
            {
                "code": "U60.01",
                "courseCode": "U60",
                "courseName": "机器学习",
                "teachers": ["教师甲"],
                "dateTimePlaceText": "1~16周 周三 第七节~第八节 长安校区 教西D-301",
            }
        ],
        synced_at=dec5,
    )
    _seed_catalog_building(
        isolated_paths,
        "教学西楼A座",
        [
            {
                "code": "U61.01",
                "courseCode": "U61",
                "courseName": "其他课程",
                "teachers": ["教师乙"],
                "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西A-101",
            }
        ],
        synced_at=dec6,
    )
    r_both_new = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        building_arg="教西D,教西A",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("both buildings newer than empty should serve offline")),
        now_dt=dt_campus(2026, 12, 6, 12, 0),
    )
    assert r_both_new["from_cache"] is True
    assert r_both_new["data"]["coverage"]["scope"] == "catalog_buildings"
    assert r_both_new["fetched_at"] == dec5
    assert r_both_new["data"]["total_matched"] == 1

    # 4) When catalog_fallback runs without --building and all synced buildings are strictly newer than the empty tombstone,
    #    it must NOT emit the misleading "catalog snapshot may be stale vs empty search" warning.
    r_fb_newer = search_courses(
        isolated_paths,
        cfg,
        query_arg="机器学习",
        transport_factory=lambda: t_fail,
        now_dt=dt_campus(2026, 12, 6, 12, 0),
    )
    assert r_fb_newer["data"]["coverage"]["scope"] == "catalog_fallback"
    assert r_fb_newer["fetched_at"] == dec5
    assert not any("曾记录该查询为空结果" in w for w in r_fb_newer["warnings"])


def test_missing_section_metadata_never_hoisted_even_when_truncated() -> None:
    rows = [
        {
            "code": "U70.01",
            "courseCode": "U70",
            "courseName": "线性代数",
            "teachers": ["教师甲"],
            "campus": "长安校区",
            "credits": 3,
            "teachLang": "全英文授课",
            "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西D-101",
        },
        {
            "code": "U70.02",
            "courseCode": "U70",
            "courseName": "线性代数",
            "teachers": ["教师乙"],
            "campus": "长安校区",
            "credits": 3,
            "dateTimePlaceText": "1~16周 周三 第三节~第四节 长安校区 教西D-102",
        },
    ]

    # Full output: known + missing `teachLang` stays None in course_summary and explicit on every section.
    res_all = search_course_rows(
        rows,
        query="线性代数",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 7),
        limit=8,
    )
    assert res_all["course_summary"][0]["credits"] == 3
    assert res_all["course_summary"][0]["teach_lang"] is None
    by_sec = {s["section_code"]: s for s in res_all["sections"]}
    assert "credits" not in by_sec["U70.01"]
    assert by_sec["U70.01"]["teach_lang"] == "全英文授课"
    assert "teach_lang" in by_sec["U70.02"] and by_sec["U70.02"]["teach_lang"] is None

    # Truncated to limit=1 (only `.01` returned): full-set check still detects `.02`'s missing `teachLang`.
    res_trunc = search_course_rows(
        rows,
        query="线性代数",
        campus_key="changan",
        schedule_by_campus=BUILTIN_SCHEDULES,
        ref_date=date(2026, 12, 7),
        limit=1,
    )
    assert res_trunc["truncated"] is True
    assert len(res_trunc["sections"]) == 1
    assert res_trunc["course_summary"][0]["teach_lang"] is None
    assert res_trunc["sections"][0]["teach_lang"] == "全英文授课"


def test_jwxt_fetch_lesson_search_page_param_mapping_and_401_retry() -> None:
    """JwxtSite.fetch_lesson_search_page maps all search *Like params, omits campusAssoc when None, and retries 401 once."""
    from nwpu_campus.errors import AuthRequiredError
    from nwpu_campus.sites import JwxtSite

    fetch_calls: list[dict[str, Any]] = []
    ready_states_on_ensure: list[bool] = []
    queued_responses: list[tuple[int, str]] = []

    class _FakeSession:
        def __init__(self) -> None:
            self.auth = type("_A", (), {"mode": "token"})()
            self.warnings: list[str] = []

        def in_page_fetch(
            self,
            page: Any,
            url: str,
            *,
            method: str = "GET",
            params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
            body: str | None = None,
            endpoint_template: str,
            error_message: str = "",
            timeout_ms: int = 20000,
        ) -> tuple[int, str]:
            fetch_calls.append({"url": url, "params": dict(params or {}), "endpoint_template": endpoint_template})
            return queued_responses.pop(0)

    class _FakePage:
        url = "https://jwxt.nwpu.edu.cn/student/for-std/lesson-search/index/999"

    site = JwxtSite(_FakeSession())
    site.lesson_search_page = _FakePage()
    site.lesson_search_ready = True

    def _fake_ensure() -> tuple[Any, bool, str]:
        ready_states_on_ensure.append(site.lesson_search_ready)
        site.lesson_search_ready = True
        return site.lesson_search_page, True, "known_target"

    site.ensure_lesson_search_ready = _fake_ensure  # type: ignore[method-assign]

    # All four *Like params forwarded, campus_id=None omits campusAssoc & buildingAssoc
    queued_responses.append((200, json.dumps({"data": [], "_page_": {"totalRows": 0}})))
    resp = site.fetch_lesson_search_page(
        362,
        "999",
        campus_id=None,
        building_id=None,
        course_name_like="机器学习",
        course_code_like="U01M10001",
        section_code_like="U01M10001.01",
        teacher_name_like="张明",
        page_num=1,
        page_size=200,
    )
    assert resp == {"data": [], "_page_": {"totalRows": 0}}
    p0 = fetch_calls[-1]["params"]
    assert p0["courseNameZhLike"] == "机器学习"
    assert p0["courseCodeLike"] == "U01M10001"
    assert p0["codeLike"] == "U01M10001.01"
    assert p0["teacherNameLike"] == "张明"
    assert "campusAssoc" not in p0 and "buildingAssoc" not in p0

    # HTTP 401 -> clears lesson_search_ready & retries once -> 200 succeeds
    ready_states_on_ensure.clear()
    queued_responses.extend(
        [
            (401, "Unauthorized"),
            (200, json.dumps({"data": [{"code": "X.01"}], "_page_": {"totalRows": 1}})),
        ]
    )
    resp_retry = site.fetch_lesson_search_page(362, "999", teacher_name_like="张明", page_num=1, page_size=50)
    assert resp_retry["data"] == [{"code": "X.01"}]
    assert ready_states_on_ensure == [True, False]

    # Consecutive HTTP 401 -> 401 raises AuthRequiredError
    ready_states_on_ensure.clear()
    queued_responses.extend([(401, "Unauthorized"), (401, "Unauthorized")])
    with pytest.raises(AuthRequiredError):
        site.fetch_lesson_search_page(362, "999", teacher_name_like="张明", page_num=1, page_size=50)
    assert ready_states_on_ensure == [True, False]


def test_cli_courses_search_teacher_and_building_zone_filter(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """`courses search --teacher` forwards teacher_name_like, filters non-matching rows, caches; `--building 教西B2` filters zones."""
    now = dt_campus(2026, 12, 7, 10, 0)
    rows = [
        _make_upstream_row(
            code="U80.01",
            course_code="U80",
            course_name="机器学习",
            teachers=["张明"],
            dtp_text="1~16周 周一 第一节~第二节 长安校区 教西B2-201",
        ),
        _make_upstream_row(
            code="U80.02",
            course_code="U80",
            course_name="机器学习",
            teachers=["李华"],
            dtp_text="1~16周 周一 第三节~第四节 长安校区 教西B1-101",
        ),
    ]
    t_live = FakeSearchTransport(rows)
    assert (
        run_cli(
            ["courses", "search", "--teacher", "张明"],
            paths=isolated_paths,
            transport_factory_override=lambda: t_live,
            now_dt=now,
        )
        == EXIT_OK
    )
    out1 = json.loads(capsys.readouterr().out)
    assert out1["from_cache"] is False
    assert [s["section_code"] for s in out1["data"]["sections"]] == ["U80.01"]
    assert t_live.calls[0]["teacher_name_like"] == "张明"

    # Second call hits search_cache offline
    assert (
        run_cli(
            ["courses", "search", "--teacher", "张明"],
            paths=isolated_paths,
            transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit search_cache")),
            now_dt=dt_campus(2026, 12, 7, 10, 5),
        )
        == EXIT_OK
    )
    out_cached = json.loads(capsys.readouterr().out)
    assert out_cached["from_cache"] is True
    assert [s["section_code"] for s in out_cached["data"]["sections"]] == ["U80.01"]

    # Zone-level --building 教西B2 keeps B2-201 and excludes B1-101 in the same physical building
    t_zone = FakeSearchTransport(rows)
    assert (
        run_cli(
            ["courses", "search", "--query", "机器学习", "--campus", "长安", "--building", "教西B2"],
            paths=isolated_paths,
            transport_factory_override=lambda: t_zone,
            now_dt=now,
        )
        == EXIT_OK
    )
    out_zone = json.loads(capsys.readouterr().out)
    assert [s["section_code"] for s in out_zone["data"]["sections"]] == ["U80.01"]
    assert out_zone["data"]["sections"][0]["sessions"][0]["location"] == "教西B2-201"
