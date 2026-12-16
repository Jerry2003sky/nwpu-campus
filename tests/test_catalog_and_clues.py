"""Isolated tests for Phase 3 school-wide course catalog indexing and 3-state room occupancy reverse-lookup."""

from __future__ import annotations

import json
from datetime import date, timedelta
from functools import partial
from typing import Any

import pytest

import nwpu_campus.cli as cli_mod
from nwpu_campus.auth import perform_logout
from nwpu_campus.campus import BUILTIN_SCHEDULES, resolve_effective_schedule
from nwpu_campus.catalog import CATALOG_PAGE_DELAY_SECONDS, CATALOG_PAGE_SIZE, sync_course_catalog
from nwpu_campus.catalog_core import (
    extract_raw_lesson_search_page,
    find_catalog_semester_for_date,
    parse_schedule_text,
    resolve_room_occupancy_clues,
    summarize_catalog_building_rows,
)
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_OK,
    EXIT_UPSTREAM_ERROR,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.sites import JwxtSite, classify_page, is_jwxt_lesson_search_index_url
from nwpu_campus.store import (
    COURSES_SCHEMA_VERSION,
    FORBIDDEN_DERIVED_CATALOG_BUILDING_KEYS,
    FORBIDDEN_DERIVED_CATALOG_ROW_KEYS,
    atomic_write_json,
    load_courses_cache,
    merge_catalog_building,
    validate_raw_courses,
    validate_raw_courses_catalog,
)
from tests.conftest import (
    FakeCredentialBackend,
    FakeTransport,
    collect_all_dict_keys,
    dt_campus,
    make_fake_jwt,
    make_raw_b_room,
    make_sample_meta,
)

FUTURE_EXP = 4102444800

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
    "endDate": "2027-06-27",
}


def _make_lesson_row(
    *,
    code: str = "U01G11012.01",
    course_code: str = "U01G11012",
    course_name: str = "中国航空史",
    teachers: list[str] | None = None,
    teacher_str_with_id: str | None = "张教授(1000000001)",
    dtp_text: str | None = "10~17周 周六 第七节~第八节 长安校区 教西D-101",
    semester: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t_list = [{"person": {"nameZh": t, "id": 1001}} for t in (teachers if teachers is not None else ["张教授"])]
    return {
        "code": code,
        "nameZh": "全校",
        "course": {"id": 62911, "code": course_code, "nameZh": course_name, "credits": 2},
        "semester": semester if semester is not None else SEM_362,
        "teacherAssignmentList": t_list,
        "teacherAssignmentString": ", ".join(teachers if teachers is not None else ["张教授"]),
        "teacherAssignmentStr": teacher_str_with_id,
        "scheduleText": {
            "dateTimePlaceText": {"textZh": dtp_text} if dtp_text is not None else None,
        },
    }


def _make_search_page(
    rows: list[dict[str, Any]],
    *,
    current_page: int = 1,
    total_pages: int = 1,
    total_rows: int | None = None,
    rows_per_page: int = 50,
) -> dict[str, Any]:
    return {
        "data": rows,
        "_page_": {
            "currentPage": current_page,
            "rowsInPage": len(rows),
            "rowsPerPage": rows_per_page,
            "totalRows": len(rows) if total_rows is None else total_rows,
            "totalPages": total_pages,
        },
        "_sorts_": [],
    }


class FakeCatalogTransport:
    """In-memory fake for `jwxt` lesson-search context and paginated search calls."""

    def __init__(
        self,
        *,
        identify: str = "987654",
        semester_id: int = 362,
        semesters: list[dict[str, Any]] | None = None,
        pages: dict[tuple[int, int, int], Any] | None = None,
        ctx_error: Exception | None = None,
    ) -> None:
        self.warnings: list[str] = []
        self._identify = identify
        self._semester_id = semester_id
        self._semesters = semesters if semesters is not None else [{"id": semester_id, "nameZh": "2026-2027秋"}]
        self._pages = pages or {}
        self._ctx_error = ctx_error
        self.calls: list[tuple[Any, ...]] = []
        self.page_sizes: list[int] = []

    def __enter__(self) -> FakeCatalogTransport:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def jwxt_fetch_course_table_context(self) -> dict[str, Any]:
        raise AssertionError("sync-catalog should not call course-table")

    def jwxt_fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]:
        raise AssertionError("sync-catalog should not call course-table")

    def jwxt_fetch_lesson_search_context(self) -> dict[str, Any]:
        self.calls.append(("ctx",))
        if self._ctx_error is not None:
            raise self._ctx_error
        return {
            "identify": self._identify,
            "semester_id": self._semester_id,
            "semesters": list(self._semesters),
        }

    def jwxt_fetch_lesson_search_page(
        self,
        semester_id: int,
        identify: str,
        *,
        campus_id: int,
        building_id: int,
        page_num: int,
        page_size: int = 50,
    ) -> dict[str, Any]:
        self.calls.append(("page", semester_id, campus_id, building_id, page_num))
        self.page_sizes.append(page_size)
        handler = self._pages.get((campus_id, building_id, page_num))
        if handler is None:
            return _make_search_page([], current_page=page_num, total_pages=1, total_rows=0)
        if callable(handler):
            res = handler(semester_id, identify, page_num)
            if isinstance(res, Exception):
                raise res
            return res
        if isinstance(handler, Exception):
            raise handler
        return handler


def test_schedule_text_parser_covers_real_nwpu_variants_and_unparsed_accounting() -> None:
    # Standard + multi-segment + single week + single unit
    segs, ok = parse_schedule_text(
        "3~5周 周六 第一节~第四节 友谊校区 诚字楼212; \n6周 周日 第七节~第七节 友谊校区 诚子楼404"
    )
    assert ok is True and len(segs) == 2
    assert segs[0]["weeks"] == {3, 4, 5} and segs[0]["weekday"] == 6
    assert (segs[0]["start_unit"], segs[0]["end_unit"]) == (1, 4)
    assert segs[0]["room_join_key"] == "youyi:诚字楼212"
    assert segs[1]["weeks"] == {6} and segs[1]["weekday"] == 7
    assert (segs[1]["start_unit"], segs[1]["end_unit"]) == (7, 7)
    assert segs[1]["room_join_key"] == "youyi:诚字楼404"

    # Noon unit labels (`第五节（中午）`, `第六节（中午）`) and multi-range weeks
    segs_noon, ok_noon = parse_schedule_text("8~10,12~13周 周五 第五节（中午）~第七节 长安校区 教西B3-205")
    assert ok_noon is True and len(segs_noon) == 1
    assert segs_noon[0]["weeks"] == {8, 9, 10, 12, 13}
    assert (segs_noon[0]["start_unit"], segs_noon[0]["end_unit"]) == (5, 7)
    assert segs_noon[0]["room_join_key"] == "changan:教西B3205"

    # Odd / even parity weeks (`10~14(双),15~19周` and `1~7(单)周`)
    segs_par, ok_par = parse_schedule_text(
        "10~14(双),15~19周 周三 第七节~第十节 友谊校区 诚字楼308; \n1~7（单）周 周一 第十一节~第十三节 长安校区 教东A108（玛丽）"
    )
    assert ok_par is True and len(segs_par) == 2
    assert segs_par[0]["weeks"] == {10, 12, 14, 15, 16, 17, 18, 19}
    assert segs_par[1]["weeks"] == {1, 3, 5, 7}
    assert segs_par[1]["room_join_key"] == "changan:教东A108"

    # Null / unparseable segments accounted honestly while valid sibling segment still parses
    segs_mix, ok_mix = parse_schedule_text("1~4周 周一 第一节~第二节 长安校区 教西D-101; \n另行通知")
    assert ok_mix is False and len(segs_mix) == 1
    assert segs_mix[0]["room_join_key"] == "changan:教西D101"

    parsed_cnt, unparsed_cnt = summarize_catalog_building_rows(
        [
            {"courseName": "正常课", "teachers": ["张老师"], "dateTimePlaceText": "1~16周 周二 第三节~第四节 长安校区 教西D-101"},
            {"courseName": "无教室课", "teachers": ["李老师"], "dateTimePlaceText": None},
            {"courseName": "半解析课", "teachers": ["王老师"], "dateTimePlaceText": "1~4周 周一 第一节~第二节 长安校区 教西D-101; \n待定"},
        ],
        default_campus="changan",
    )
    assert (parsed_cnt, unparsed_cnt) == (1, 2)


def test_lesson_search_site_classification_and_raw_row_extraction() -> None:
    assert classify_page(
        "https://jwxt.nwpu.edu.cn/student/for-std/lesson-search",
        "培养类型\n主修\n学籍状态\n毕业\n查看详情\n培养类型\n第二学士学位\n学籍状态\n在籍在校\n查看详情",
    ) == "multi_student_select"
    assert is_jwxt_lesson_search_index_url("https://jwxt.nwpu.edu.cn/student/for-std/lesson-search/index/987654?") is True
    assert is_jwxt_lesson_search_index_url("https://jwxt.nwpu.edu.cn/student/for-std/lesson-search") is False
    assert classify_page("https://jwxt.nwpu.edu.cn/student/for-std/lesson-search/index/987654?", "") == "known_target"

    rows, pg, sem = extract_raw_lesson_search_page(
        _make_search_page(
            [_make_lesson_row(teachers=["张教授", "李老师"], teacher_str_with_id="张教授(1000000001),李老师(1000000002)")],
            current_page=1,
            total_pages=4,
            total_rows=163,
        )
    )
    assert pg == {"current_page": 1, "rows_per_page": 50, "total_rows": 163, "total_pages": 4}
    assert sem == SEM_362
    assert len(rows) == 1
    assert rows[0]["teachers"] == ["张教授", "李老师"]
    assert "1000000001" not in json.dumps(rows, ensure_ascii=False)
    assert not (set(rows[0].keys()) & FORBIDDEN_DERIVED_CATALOG_ROW_KEYS)


def test_catalog_validator_rejects_derived_fields_and_preserves_my_courses_and_logout(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # Reject derived keys in building block or row
    bad_bldg = {
        "362": {
            "changan": {
                "教学西楼D座": {
                    "complete": True,
                    "synced_at": "2026-12-06T00:10:00+08:00",
                    "total_rows": 0,
                    "parsed_rows": 0,
                    "rows": [],
                }
            }
        }
    }
    assert validate_raw_courses_catalog(bad_bldg) is False
    bad_row = {
        "362": {
            "changan": {
                "教学西楼D座": {
                    "complete": True,
                    "synced_at": "2026-12-06T00:10:00+08:00",
                    "total_rows": 1,
                    "rows": [{"courseName": "高等数学", "teachers": [], "dateTimePlaceText": None, "room_join_key": "changan:教西D101"}],
                }
            }
        }
    }
    assert validate_raw_courses_catalog(bad_row) is False

    # Commit refuses derived keys
    with pytest.raises(ValueError):
        merge_catalog_building(
            isolated_paths,
            362,
            "changan",
            "教学西楼D座",
            {"complete": True, "synced_at": "2026-12-06T00:10:00+08:00", "total_rows": 0, "unparsed_rows": 0, "rows": []},
        )

    # Syncing catalog preserves existing my_courses and survives normal logout (wiped only by logout --all)
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "CAT_LOGOUT")
    backend = FakeCredentialBackend(tok)
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": {
                "account_hash": "acc_hash_1",
                "fetched_at": "2026-12-02T09:00:00+08:00",
                "source": "jwxt",
                "semester": SEM_362,
                "semesters": [SEM_362],
                "jwxt_activities": [],
                "axxt_weeks": None,
                "axxt_items_by_week": None,
            },
            "catalog": {},
        },
        compact=True,
    )
    merge_catalog_building(
        isolated_paths,
        362,
        "changan",
        "教学西楼D座",
        {
            "complete": True,
            "synced_at": "2026-12-06T00:15:00+08:00",
            "total_rows": 1,
            "rows": [{"courseName": "中国航空史", "teachers": ["张教授"], "dateTimePlaceText": "10~17周 周六 第七节~第八节 长安校区 教西D-101"}],
        },
        semester_meta=SEM_362,
    )
    raw_text = isolated_paths.courses_file.read_text(encoding="utf-8")
    assert raw_text.count("\n") == 1
    doc = json.loads(raw_text)
    assert validate_raw_courses(doc) is True
    assert doc["my_courses"] is not None
    assert not (collect_all_dict_keys(doc["catalog"]) & (FORBIDDEN_DERIVED_CATALOG_ROW_KEYS | FORBIDDEN_DERIVED_CATALOG_BUILDING_KEYS))

    # Offline status reports catalog_semesters, catalog_complete_buildings, catalog_updated_at
    assert run_cli(["status"], paths=isolated_paths, credential_backend=backend) == EXIT_OK
    st_courses = json.loads(capsys.readouterr().out)["data"]["caches"]["courses"]
    assert st_courses["catalog_compatible"] is True
    assert st_courses["catalog_semesters"] == 1
    assert st_courses["catalog_complete_buildings"] == 1
    assert st_courses["catalog_updated_at"] == "2026-12-06T00:15:00+08:00"

    perform_logout(isolated_paths, remove_all=False, credential_backend=backend, env={})
    after_logout = load_courses_cache(isolated_paths)
    assert after_logout is not None and after_logout["my_courses"] is None
    assert "教学西楼D座" in after_logout["catalog"]["362"]["changan"]

    perform_logout(isolated_paths, remove_all=True, credential_backend=backend, env={})
    assert not isolated_paths.courses_file.exists()


@pytest.fixture
def cli_catalog_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(cli_mod, "sync_course_catalog", partial(sync_course_catalog, sleep_fn=sleeps.append))
    return sleeps


def test_sync_catalog_serial_throttle_retry_resumable_and_cross_semester(
    isolated_paths: AppPaths, cli_catalog_sleeps: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    attempt_counter = {"d_p2": 0}

    # Building D (133): 2 pages, page 2 fails once transiently then succeeds!
    # Building A (130): 2 pages, page 2 always fails -> must NOT commit half-building rows!
    def _d_page2(_sid: int, _ident: str, _p: int) -> dict[str, Any]:
        attempt_counter["d_p2"] += 1
        if attempt_counter["d_p2"] == 1:
            raise UpstreamError("transient timeout", stage="api_fetch", endpoint_template="jwxt:lesson-search/search/{identify}", http_status=504)
        return _make_search_page(
            [_make_lesson_row(code="C2.01", course_name="第二页课程", dtp_text="13周 周六 第九节~第十节 长安校区 教西D-101")],
            current_page=2,
            total_pages=2,
            total_rows=2,
        )

    tr1 = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="C1.01", course_name="第一页课程", dtp_text="13周 周六 第七节~第八节 长安校区 教西D-101")],
                current_page=1,
                total_pages=2,
                total_rows=2,
            ),
            (3, 133, 2): _d_page2,
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1.01", course_name="教西A半页课", dtp_text="13周 周六 第一节~第二节 长安校区 教西A-101")],
                current_page=1,
                total_pages=2,
                total_rows=2,
            ),
            (3, 130, 2): UpstreamError(
                "502 bad gateway",
                stage="api_fetch",
                endpoint_template="jwxt:lesson-search/search/{identify}",
                http_status=502,
            ),
        },
    )

    waits: list[tuple[int, float]] = []

    def record_wait(seconds: float) -> None:
        requests_sent = sum(call[0] == "page" for call in tr1.calls)
        waits.append((requests_sent, seconds))

    res1 = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: tr1,
        sleep_fn=record_wait,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert res1["ok"] is True
    assert res1["from_cache"] is False
    assert res1["data"]["synced_buildings"] == ["教学西楼D座"]
    assert res1["data"]["failed_buildings"] == ["教学西楼A座"]
    assert res1["data"]["buildings"]["教学西楼D座"]["parsed_rows"] == 2
    assert res1["data"]["buildings"]["教学西楼A座"]["complete"] is False
    d = CATALOG_PAGE_DELAY_SECONDS
    assert d > 0
    assert [count for count, _ in waits] == [1, 2, 3, 4, 5, 6]
    assert [seconds for _, seconds in waits] == pytest.approx([d, 2 * d, d, d, 2 * d, 3 * d])

    # Disk has 教学西楼D座 complete=True, and ZERO half-building data for 教学西楼A座
    disk1 = load_courses_cache(isolated_paths)
    assert disk1 is not None
    assert disk1["catalog"]["362"]["changan"]["教学西楼D座"]["complete"] is True
    assert "教学西楼A座" not in disk1["catalog"]["362"]["changan"]

    # Re-run resumes: skips 教学西楼D座, syncs ONLY 教学西楼A座!
    tr2 = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1.01", course_name="教西A完整课", dtp_text="13周 周六 第一节~第二节 长安校区 教西A-101")],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res2 = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: tr2,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 11, 28, 10, 5),
    )
    assert res2["data"]["skipped_buildings"] == ["教学西楼D座"]
    assert res2["data"]["synced_buildings"] == ["教学西楼A座"]
    assert res2["data"]["failed_buildings"] == []
    assert [c for c in tr2.calls if c[0] == "page"] == [("page", 362, 3, 130, 1)]

    # Third run without --fresh: 0 browser calls (offline short-circuit!)
    res3 = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: (_ for _ in ()).throw(AssertionError("should short-circuit offline")),
        now_dt=dt_campus(2026, 11, 28, 10, 6),
    )
    assert res3["from_cache"] is True
    assert res3["data"]["skipped_buildings"] == ["教学西楼D座", "教学西楼A座"]

    # --fresh within 15s debounce skips without re-fetching; after 15s re-fetches and preserves old snapshot on failure
    tr_deb = FakeCatalogTransport(semester_id=362)
    res_deb = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西A",
        fresh=True,
        transport_factory=lambda: tr_deb,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 11, 28, 10, 5) + timedelta(seconds=10),
    )
    assert res_deb["data"]["skipped_buildings"] == ["教学西楼A座"]
    assert any("防抖" in w for w in res_deb["warnings"])

    # --fresh after debounce fails on 教学西楼A座 -> preserves previous complete snapshot on disk & exits 20
    tr_fail = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): UpstreamError(
                "HTTP 500", stage="api_fetch", endpoint_template="jwxt:lesson-search/search/{identify}", http_status=500
            )
        },
    )
    rc_fail = run_cli(
        ["courses", "sync-catalog", "--campus", "长安", "--building", "教西A", "--fresh", "--debug"],
        paths=isolated_paths,
        transport_factory_override=lambda: tr_fail,
        now_dt=dt_campus(2026, 11, 28, 10, 10),
    )
    assert rc_fail == EXIT_UPSTREAM_ERROR
    assert cli_catalog_sleeps == pytest.approx([2 * d, 3 * d])
    captured = capsys.readouterr()
    assert "987654" not in captured.out and "987654" not in captured.err
    disk_preserved = load_courses_cache(isolated_paths)
    assert disk_preserved is not None
    assert disk_preserved["catalog"]["362"]["changan"]["教学西楼A座"]["rows"][0]["courseName"] == "教西A完整课"

    # Cross-semester: Spring 363 sync MUST NOT be skipped by Autumn 362 completion!
    tr_spring = FakeCatalogTransport(
        semester_id=363,
        semesters=[{"id": 363, "nameZh": "2026-2027春"}],
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="SP.01", course_name="春季课程", dtp_text="1~16周 周一 第一节~第二节 长安校区 教西D-101", semester=SEM_363)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_sp = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan", "debounce_seconds": 15},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: tr_spring,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2027, 3, 1, 10, 0),
    )
    assert res_sp["data"]["synced_buildings"] == ["教学西楼D座"]
    assert res_sp["data"]["semester"]["id"] == 363
    disk_both = load_courses_cache(isolated_paths)
    assert disk_both is not None
    assert set(disk_both["catalog"].keys()) == {"362", "363"}


def test_sync_catalog_consecutive_403_412_circuit_breaker(isolated_paths: AppPaths) -> None:
    tr = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): UpstreamError("HTTP 412", stage="api_fetch", endpoint_template="jwxt:lesson-search/search/{identify}", http_status=412),
            (3, 131, 1): UpstreamError("HTTP 403", stage="api_fetch", endpoint_template="jwxt:lesson-search/search/{identify}", http_status=403),
            (3, 133, 1): _make_search_page([_make_lesson_row()], current_page=1, total_pages=1, total_rows=1),
        },
    )
    with pytest.raises(UpstreamError):
        sync_course_catalog(
            isolated_paths,
            {"default_campus": "changan"},
            campus_arg="长安",
            building_arg="教西A,教西B,教西D",
            transport_factory=lambda: tr,
            sleep_fn=lambda _s: None,
            now_dt=dt_campus(2026, 11, 28, 10, 0),
        )
    # Must stop after 2 consecutive WAF blocks (never requests 3rd building 133!)
    fetched_bldgs = [c[3] for c in tr.calls if c[0] == "page"]
    assert fetched_bldgs == [130, 131]


def test_rooms_detail_three_state_occupancy_clues_span_separation_ghost_room_and_cross_semester(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify scheduled_course (with span vs course end separation), catalog_no_match, catalog_not_indexed,
    3-week Entry A vs jwxt offset, ghost room union duality, and strict cross-semester isolation."""
    # Entry A week 16 = 2026-11-23..2026-11-29; jwxt semester 362 starts 2026-08-31 -> 2026-11-28 (Sat) = jwxt Week 13!
    meta = make_sample_meta(
        changan_rooms_by_building={
            "教学西楼D座": [make_raw_b_room("教西D-101", seats=260)],
            "教学西楼B座": [
                {"nameZh": "教西B1-503", "id": 2079, "code": "教西B1-503", "seatsForLesson": 35, "enabled": True, "virtual": False, "experiment": False},
                {"nameZh": "教西B1-503", "id": 1454, "code": "教西B1-503原506", "seatsForLesson": 50, "enabled": True, "virtual": False, "experiment": False},
            ],
            "教学西楼A座": [make_raw_b_room("教西A-101", seats=120)],
        },
        raw_weeks=[
            {"weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16", "semesterName": "2026-20271"},
            {"weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29", "semesterName": "2026-20271"},
            {"weekOfSemester": 2, "startDateOfWeek": "2027-03-01", "endDateOfWeek": "2027-03-07", "semesterName": "2026-20272"},
        ],
    )
    atomic_write_json(isolated_paths.meta_file, meta)

    # Seed Autumn 362 catalog for 教学西楼D座 and 教学西楼B座 ONLY (教学西楼A座 NOT indexed, Spring 363 NOT indexed)
    merge_catalog_building(
        isolated_paths,
        362,
        "changan",
        "教学西楼D座",
        {
            "complete": True,
            "synced_at": "2026-11-28T09:00:00+08:00",
            "total_rows": 4,
            "rows": [
                # Matches jwxt week 13 Sat units 7-8 (Entry A is occupied 7-9 -> unit 9 must be catalog_no_match!)
                {"code": "CS1.01", "courseCode": "CS101", "courseName": "计算机网络", "teachers": ["王老师"], "dateTimePlaceText": "10~15周 周六 第七节~第八节 长安校区 教西D-101"},
                # Wrong week (16 = Entry A's week number, NOT jwxt week 13!) -> MUST NOT false-match!
                {"code": "TRAP.01", "courseCode": "TRAP", "courseName": "误用周次陷阱课", "teachers": ["错老师"], "dateTimePlaceText": "16周 周六 第一节~第二节 长安校区 教西D-101"},
                # Back-to-back courses on units 11-12 and 13
                {"code": "EV1.01", "courseCode": "EV1", "courseName": "航空概论", "teachers": ["张老师", "李老师"], "dateTimePlaceText": "13周 周六 第十一节~第十二节 长安校区 教西D-101"},
                {"code": "EV2.01", "courseCode": "EV2", "courseName": "专题研讨", "teachers": ["赵老师"], "dateTimePlaceText": "13周 周六 第十三节 长安校区 教西D-101"},
            ],
        },
        semester_meta=SEM_362,
    )
    merge_catalog_building(
        isolated_paths,
        362,
        "changan",
        "教学西楼B座",
        {
            "complete": True,
            "synced_at": "2026-11-28T09:05:00+08:00",
            "total_rows": 1,
            "rows": [
                {"code": "GH.01", "courseCode": "GH1", "courseName": "控制原理", "teachers": ["陈老师"], "dateTimePlaceText": "13周 周六 第三节~第四节 长安校区 教西B1-503"},
            ],
        },
        semester_meta=SEM_362,
    )

    batch = {
        "教学西楼D座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        # Sat 2026-11-28: occupied 1-2 (no match), 7-9 (7-8 matched + 9 no match), 11-13 (11-12 + 13 matched)
                        "6": [{"classroomName": "教西D-101", "isIdle": True, "unitList": ["3", "4", "5", "6", "10"]}]
                    }
                },
            },
        },
        "教学西楼B座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        # Ghost duplicate 教西B1-503: active row occupied 3-4, ghost row free all day -> fused occupied 3-4!
                        "6": [
                            {"classroomName": "教西B1-503", "isIdle": True, "unitList": ["1", "2", "5", "6", "7", "8", "9", "10", "11", "12", "13"]},
                            {"classroomName": "教西B1-503", "isIdle": True, "unitList": [str(u) for u in range(1, 14)]},
                        ]
                    }
                },
            },
        },
        "教学西楼A座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {"countMap": {"6": [{"classroomName": "教西A-101", "isIdle": True, "unitList": ["3", "4"]}]}},
            },
        },
    }

    # 1. 教西D101 on 2026-11-28 (jwxt week 13): verifies 3 spans (catalog_no_match, partial scheduled+no_match, back-to-back)
    assert run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西D101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=batch),
        now_dt=dt_campus(2026, 11, 28, 12, 0),
    ) == EXIT_OK
    d101 = json.loads(capsys.readouterr().out)["data"]
    assert d101["catalog_index"] == {
        "indexed": True,
        "semester_id": 362,
        "semester_name": "2026-2027秋",
        "jwxt_week": 13,
        "synced_at": "2026-11-28T09:00:00+08:00",
        "total_rows": 4,
        "parsed_rows": 4,
        "unparsed_rows": 0,
    }
    occ_1_2, occ_7_9, occ_11_13 = d101["occupied_spans"]

    # Span 1-2: trap week 16 did NOT match -> catalog_no_match
    assert occ_1_2["clue_status"] == "catalog_no_match"
    assert occ_1_2["reason"] is None
    assert "非排课" not in (occ_1_2["note"] or "")
    assert len(occ_1_2["segments"]) == 1 and occ_1_2["segments"][0]["clue_status"] == "catalog_no_match"

    # Span 7-9: Entry A end_time is 16:45, while course segment 7-8 ends at 15:40 + unit 9 is catalog_no_match!
    assert (occ_7_9["start_unit"], occ_7_9["end_unit"]) == (7, 9)
    assert occ_7_9["end_time"] == "16:45"
    assert occ_7_9["clue_status"] == "scheduled_course"
    assert occ_7_9["reason"] == "《计算机网络》（王老师）"
    assert "第9节" in (occ_7_9["note"] or "")
    assert len(occ_7_9["segments"]) == 2
    assert occ_7_9["segments"][0]["end_time"] == "15:40"
    assert occ_7_9["segments"][0]["clue_status"] == "scheduled_course"
    assert occ_7_9["segments"][1]["start_unit"] == 9 and occ_7_9["segments"][1]["end_time"] == "16:45"
    assert occ_7_9["segments"][1]["clue_status"] == "catalog_no_match"

    # Span 11-13: two back-to-back courses separated cleanly, after_last_unit_note preserved
    assert occ_11_13["clue_status"] == "scheduled_course"
    assert occ_11_13["reason"] == "《航空概论》（张老师、李老师）；《专题研讨》（赵老师）"
    assert occ_11_13["note"] is None
    assert len(occ_11_13["segments"]) == 2
    assert (occ_11_13["segments"][0]["start_unit"], occ_11_13["segments"][0]["end_unit"]) == (11, 12)
    assert (occ_11_13["segments"][1]["start_unit"], occ_11_13["segments"][1]["end_unit"]) == (13, 13)
    assert "after_last_unit_note" in occ_11_13

    # 2. Ghost room 教西B1-503: occupied union 3-4 pairs 1:1 with catalog union
    assert run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西B1-503", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=batch),
        now_dt=dt_campus(2026, 11, 28, 12, 0),
    ) == EXIT_OK
    b503 = json.loads(capsys.readouterr().out)["data"]
    assert len(b503["occupied_spans"]) == 1
    assert b503["occupied_spans"][0]["clue_status"] == "scheduled_course"
    assert b503["occupied_spans"][0]["reason"] == "《控制原理》（陈老师）"

    # 3. Unindexed building 教西A101 -> catalog_not_indexed
    assert run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西A101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=batch),
        now_dt=dt_campus(2026, 11, 28, 12, 0),
    ) == EXIT_OK
    a101 = json.loads(capsys.readouterr().out)["data"]
    assert a101["catalog_index"]["indexed"] is False
    assert all(s["clue_status"] == "catalog_not_indexed" and s["reason"] is None for s in a101["occupied_spans"])

    # 4. Cross-semester isolation: Autumn 362 has 教西D complete, Spring 2027-03-06 (363) MUST be catalog_not_indexed!
    spring_meta = make_sample_meta(
        changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-101", seats=260)]},
        raw_weeks=[
            {"weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28", "semesterName": "2026-20272"},
            {"weekOfSemester": 2, "startDateOfWeek": "2027-03-01", "endDateOfWeek": "2027-03-07", "semesterName": "2026-20272"},
        ],
        start_date="2027-02-22",
    )
    atomic_write_json(isolated_paths.meta_file, spring_meta)
    spring_batch = {
        "教学西楼D座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {"countMap": {"6": [{"classroomName": "教西D-101", "isIdle": True, "unitList": ["1", "2"]}]}},
            },
        }
    }
    assert run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西D101", "--date", "2027-03-06"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=spring_batch),
        now_dt=dt_campus(2027, 3, 6, 12, 0),
    ) == EXIT_OK
    d101_sp = json.loads(capsys.readouterr().out)["data"]
    assert d101_sp["catalog_index"]["indexed"] is False
    assert all(s["clue_status"] == "catalog_not_indexed" for s in d101_sp["occupied_spans"])


def test_hardening_truncation_semester_merge_parser_and_reauth(
    isolated_paths: AppPaths,
) -> None:
    # 1. Unexpected empty mid-page must NOT mark building complete=True
    tr_trunc = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row()], current_page=1, total_pages=3, total_rows=100
            ),
            (3, 133, 2): _make_search_page(
                [], current_page=2, total_pages=3, total_rows=100
            ),
        },
    )
    with pytest.raises(UpstreamError):
        sync_course_catalog(
            isolated_paths,
            {"default_campus": "changan"},
            campus_arg="长安",
            building_arg="教西D",
            transport_factory=lambda: tr_trunc,
            sleep_fn=lambda _s: None,
            now_dt=dt_campus(2026, 11, 28, 10, 0),
        )
    assert load_courses_cache(isolated_paths) is None

    # 2. Incomplete catalog semester metadata still merges dates from fallback_semesters
    sem_id, sem_meta, wk = find_catalog_semester_for_date(
        {"362": {"semester": {"id": 362, "nameZh": "2026-2027秋"}}},
        date(2026, 11, 28),
        fallback_semesters=[SEM_362],
    )
    assert sem_id == "362" and wk == 13 and sem_meta is not None and sem_meta["startDate"] == "2026-08-31"

    # 3. Parser handles whitespace around ranges and keeps other-campus / online strings out of physical clues
    segs_ws, ok_ws = parse_schedule_text("1 ~ 4 周 周一 第一节 ~ 第二节 长安校区 教西D-101")
    assert ok_ws is True and segs_ws[0]["weeks"] == {1, 2, 3, 4} and segs_ws[0]["room_join_key"] == "changan:教西D101"
    segs_tc, ok_tc = parse_schedule_text("1~4周 周一 第一节~第二节 太仓智汇港 教学楼101", default_campus="changan")
    assert ok_tc is True and segs_tc == []
    segs_on, ok_on = parse_schedule_text("1~4周 周一 第一节~第二节 腾讯会议线上", default_campus="changan")
    assert ok_on is True and segs_on == []

    # 4. JwxtSite.fetch_lesson_search_page recovers once from mid-sync HTTP 200 HTML session expiry
    class _FakeSess:
        auth_ctx = type("Auth", (), {"mode": "token", "token": "tok"})()
        debug = None

        def __init__(self) -> None:
            self.fetch_count = 0

        def in_page_fetch(self, *_a: Any, **_kw: Any) -> tuple[int, str]:
            self.fetch_count += 1
            if self.fetch_count == 1:
                return 200, "<!DOCTYPE html><html><title>CAS Login</title>cas/login</html>"
            return 200, json.dumps(_make_search_page([_make_lesson_row()], current_page=1, total_pages=1, total_rows=1))

    sess = _FakeSess()
    site = JwxtSite(sess)  # type: ignore[arg-type]
    ensure_calls = {"n": 0}

    def _fake_ensure() -> tuple[Any, bool, str]:
        ensure_calls["n"] += 1
        site.lesson_search_ready = True
        return object(), True, "known_target"

    site.ensure_lesson_search_ready = _fake_ensure  # type: ignore[method-assign]
    payload = site.fetch_lesson_search_page(362, "987654", campus_id=3, building_id=133, page_num=1)
    assert ensure_calls["n"] == 2 and sess.fetch_count == 2 and len(payload["data"]) == 1


def test_clock_time_schedule_segments_and_schedule_switch_clues() -> None:
    changan_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 12, 3))

    # Same row mixing unit-based and clock-based segments
    mixed_text = (
        "10~17周 周四 第三节~第四节 长安校区 教东C-207; \n"
        "10~17周 周四 18:30~22:00 长安校区 教东C-207"
    )
    segs_mix, ok_mix = parse_schedule_text(mixed_text)
    assert ok_mix is True and len(segs_mix) == 2
    assert (segs_mix[0]["start_unit"], segs_mix[0]["end_unit"], segs_mix[0]["start_clock"]) == (3, 4, None)
    assert (segs_mix[1]["start_unit"], segs_mix[1]["start_clock"], segs_mix[1]["end_clock"]) == (None, "18:30", "22:00")

    # End-to-end Chang'an clock-time lookup: 18:30~22:00 (11-13), 16:00~18:30 (9-10), 09:00~12:40 (1-5), 19:00~20:40 (11-12)
    catalog_changan = {
        "362": {
            "semester": dict(SEM_362),
            "changan": {
                "教学东楼C座": {
                    "complete": True,
                    "synced_at": "2026-12-06T00:10:00+08:00",
                    "total_rows": 4,
                    "rows": [
                        {
                            "courseName": "语境与翻译",
                            "teachers": ["王教授"],
                            "dateTimePlaceText": "10~17周 周四 18:30~22:00 长安校区 教东C-207",
                        },
                        {
                            "courseName": "晚间选修",
                            "teachers": ["赵老师"],
                            "dateTimePlaceText": "10~17周 周四 19:00~20:40 长安校区 教东C-207",
                        },
                        {
                            "courseName": "下午研讨",
                            "teachers": ["钱老师"],
                            "dateTimePlaceText": "10~17周 周四 16:00~18:30 长安校区 教东C-207",
                        },
                        {
                            "courseName": "高等数理统计",
                            "teachers": ["孙教授"],
                            "dateTimePlaceText": "6~7,9~17周 周五 09:00~12:40 长安校区 教西C3-201",
                        },
                    ],
                },
                "教学西楼C座": {
                    "complete": True,
                    "synced_at": "2026-12-06T00:10:00+08:00",
                    "total_rows": 1,
                    "rows": [
                        {
                            "courseName": "高等数理统计",
                            "teachers": ["孙教授"],
                            "dateTimePlaceText": "6~7,9~17周 周五 09:00~12:40 长安校区 教西C3-201",
                        },
                    ],
                },
            },
        }
    }

    # Thursday 2026-12-03 is jwxt week 14: verify 16:00~18:30 -> 9-10, 19:00~20:40 -> 11-12, 18:30~22:00 -> 11-13
    occ_thu, cat_thu = resolve_room_occupancy_clues(
        catalog_changan,
        campus_key="changan",
        building="教学东楼C座",
        room_join_key="changan:教东C207",
        target_date=date(2026, 12, 3),
        raw_occupied_spans=[
            {"start_unit": 9, "end_unit": 10, "start_time": "16:00", "end_time": "17:40"},
            {"start_unit": 11, "end_unit": 13, "start_time": "19:00", "end_time": "21:25"},
        ],
        free_spans=[],
        schedule=changan_sched,
    )
    assert cat_thu["indexed"] is True and cat_thu["jwxt_week"] == 14 and cat_thu["unparsed_rows"] == 0
    assert occ_thu[0]["clue_status"] == "scheduled_course"
    assert occ_thu[0]["segments"][0]["courses"][0]["course_name"] == "下午研讨"
    assert occ_thu[0]["segments"][0]["courses"][0]["end_time"] == "18:30"
    assert occ_thu[0]["end_time"] == "17:40"

    occ_eve = occ_thu[1]
    assert occ_eve["clue_status"] == "scheduled_course"
    assert (occ_eve["start_time"], occ_eve["end_time"]) == ("19:00", "21:25")
    # 19:00~20:40 touches unit 13 start (20:40) without overlapping, so units 11-12 have both courses while unit 13 has only 语境与翻译
    assert len(occ_eve["segments"]) == 2
    assert (occ_eve["segments"][0]["start_unit"], occ_eve["segments"][0]["end_unit"]) == (11, 12)
    assert {c["course_name"] for c in occ_eve["segments"][0]["courses"]} == {"语境与翻译", "晚间选修"}
    assert (occ_eve["segments"][1]["start_unit"], occ_eve["segments"][1]["end_unit"]) == (13, 13)
    assert [c["course_name"] for c in occ_eve["segments"][1]["courses"]] == ["语境与翻译"]
    assert occ_eve["segments"][1]["courses"][0]["start_time"] == "18:30"
    assert occ_eve["segments"][1]["courses"][0]["end_time"] == "22:00"
    assert (occ_eve["segments"][1]["start_time"], occ_eve["segments"][1]["end_time"]) == ("20:40", "21:25")
    assert "21:25" in occ_eve["after_last_unit_note"]
    assert "22:00" in occ_eve["after_last_unit_note"]
    assert "闭馆时间未知" in occ_eve["after_last_unit_note"]
    assert "无排课系统记录" not in occ_eve["after_last_unit_note"]

    # Friday 2026-12-04 (jwxt week 14): 09:00~12:40 positive-length overlaps units 1-5 (unit 5 is 12:20-13:05)
    occ_fri, _ = resolve_room_occupancy_clues(
        catalog_changan,
        campus_key="changan",
        building="教学西楼C座",
        room_join_key="changan:教西C3201",
        target_date=date(2026, 12, 4),
        raw_occupied_spans=[{"start_unit": 1, "end_unit": 6, "start_time": "08:30", "end_time": "13:50"}],
        free_spans=[],
        schedule=changan_sched,
    )
    assert len(occ_fri[0]["segments"]) == 2
    assert (occ_fri[0]["segments"][0]["start_unit"], occ_fri[0]["segments"][0]["end_unit"]) == (1, 5)
    assert occ_fri[0]["segments"][0]["clue_status"] == "scheduled_course"
    assert occ_fri[0]["segments"][0]["courses"][0]["end_time"] == "12:40"
    assert (occ_fri[0]["segments"][1]["start_unit"], occ_fri[0]["segments"][1]["end_unit"]) == (6, 6)
    assert occ_fri[0]["segments"][1]["clue_status"] == "catalog_no_match"

    # Youyi schedule with explicit changeMonth/changeDayOfMonth: 18:10~20:00 maps to unit 11 before switch date, units 10-11 after
    youyi_raw = dict(BUILTIN_SCHEDULES["youyi"])
    youyi_raw["changeMonth"] = 5
    youyi_raw["changeDayOfMonth"] = 1
    youyi_sem = {
        "id": 399,
        "code": "2025-20262",
        "nameZh": "2025-2026春",
        "startDate": "2026-03-02",
        "endDate": "2026-07-05",
    }
    catalog_youyi = {
        "399": {
            "semester": youyi_sem,
            "youyi": {
                "诚字楼": {
                    "complete": True,
                    "synced_at": "2026-04-01T10:00:00+08:00",
                    "total_rows": 1,
                    "rows": [
                        {
                            "courseName": "跨换季研讨课",
                            "teachers": ["周老师"],
                            "dateTimePlaceText": "1~18周 周一 18:10~20:00 友谊校区 诚字楼201",
                        }
                    ],
                }
            },
        }
    }
    sched_before = resolve_effective_schedule(youyi_raw, date(2026, 4, 20))
    occ_before, _ = resolve_room_occupancy_clues(
        catalog_youyi,
        campus_key="youyi",
        building="诚字楼",
        room_join_key="youyi:诚字楼201",
        target_date=date(2026, 4, 20),
        raw_occupied_spans=[{"start_unit": 10, "end_unit": 11, "start_time": "17:10", "end_time": "19:50"}],
        free_spans=[],
        schedule=sched_before,
    )
    assert [(s["start_unit"], s["end_unit"], s["clue_status"]) for s in occ_before[0]["segments"]] == [
        (10, 10, "catalog_no_match"),
        (11, 11, "scheduled_course"),
    ]

    sched_after = resolve_effective_schedule(youyi_raw, date(2026, 5, 11))
    occ_after, _ = resolve_room_occupancy_clues(
        catalog_youyi,
        campus_key="youyi",
        building="诚字楼",
        room_join_key="youyi:诚字楼201",
        target_date=date(2026, 5, 11),
        raw_occupied_spans=[{"start_unit": 10, "end_unit": 11, "start_time": "17:40", "end_time": "20:20"}],
        free_spans=[],
        schedule=sched_after,
    )
    assert [(s["start_unit"], s["end_unit"], s["clue_status"]) for s in occ_after[0]["segments"]] == [
        (10, 11, "scheduled_course"),
    ]


def test_non_physical_schedule_segments_and_noise_accounting() -> None:
    # Entity + online / no-location / standalone #N noise -> parsed ok and entity clue preserved
    segs_on, ok_on = parse_schedule_text(
        "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n11,15周 周三 第三节~第四节 线上授课"
    )
    assert ok_on is True and len(segs_on) == 1 and segs_on[0]["room_join_key"] == "changan:教西D101"

    segs_noloc, ok_noloc = parse_schedule_text(
        "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n6周 周二 第七节~第十节"
    )
    assert ok_noloc is True and len(segs_noloc) == 1

    segs_noise, ok_noise = parse_schedule_text("1~10周 周一 第一节~第二节 长安校区 教西D-101; \n#1")
    assert ok_noise is True and len(segs_noise) == 1

    # Pure non-physical rows (online / no-location) produce no room clues yet do not fail parsing
    segs_pure_on, ok_pure_on = parse_schedule_text("11,15周 周三 第三节~第四节 线上授课")
    assert ok_pure_on is True and segs_pure_on == []
    segs_pure_noloc, ok_pure_noloc = parse_schedule_text("6周 周二 第七节~第十节")
    assert ok_pure_noloc is True and segs_pure_noloc == []

    # Pure standalone noise or unrecognized text or None remain unparsed
    segs_only_noise, ok_only_noise = parse_schedule_text("#1")
    assert ok_only_noise is False and segs_only_noise == []
    segs_bad, ok_bad = parse_schedule_text("1~10周 周一 第一节~第二节 长安校区 教西D-101; \n另行通知")
    assert ok_bad is False and len(segs_bad) == 1

    parsed_cnt, unparsed_cnt = summarize_catalog_building_rows(
        [
            {"courseName": "混线上", "teachers": [], "dateTimePlaceText": "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n11周 周三 第三节~第四节 线上授课"},
            {"courseName": "混无地点", "teachers": [], "dateTimePlaceText": "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n6周 周二 第七节~第十节"},
            {"courseName": "混噪声", "teachers": [], "dateTimePlaceText": "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n#2"},
            {"courseName": "纯线上", "teachers": [], "dateTimePlaceText": "11,15周 周三 第三节~第四节 线上授课"},
            {"courseName": "纯无地点", "teachers": [], "dateTimePlaceText": "6周 周二 第七节~第十节"},
            {"courseName": "纯噪声", "teachers": [], "dateTimePlaceText": "#1"},
            {"courseName": "含未知段", "teachers": [], "dateTimePlaceText": "1~10周 周一 第一节~第二节 长安校区 教西D-101; \n另行通知"},
            {"courseName": "空字段", "teachers": [], "dateTimePlaceText": None},
        ],
        default_campus="changan",
    )
    assert (parsed_cnt, unparsed_cnt) == (5, 3)


def test_catalog_semester_selection_and_holiday_offline_short_circuit(isolated_paths: AppPaths) -> None:
    # Seed my_courses with jwxt semester list containing both current 362 and upcoming 363
    atomic_write_json(
        isolated_paths.courses_file,
        {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": {
                "account_hash": "a" * 64,
                "source": "jwxt",
                "fetched_at": "2026-12-01T10:00:00+08:00",
                "semester": dict(SEM_362),
                "semesters": [dict(SEM_362), dict(SEM_363)],
                "jwxt_activities": [],
            },
            "catalog": {},
        },
        compact=True,
    )

    # 1. Dropdown defaults to upcoming 363 while today is inside 362 -> must sync 362
    tr_cur = FakeCatalogTransport(
        semester_id=363,
        semesters=[{"id": 362, "nameZh": "2026-2027秋"}, {"id": 363, "nameZh": "2026-2027春"}],
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="AU.01", course_name="秋季课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_cur = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: tr_cur,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 0),
    )
    assert res_cur["data"]["semester"]["id"] == 362
    assert tr_cur.calls == [("ctx",), ("page", 362, 3, 133, 1)]
    assert not any("未覆盖今日" in w for w in res_cur["warnings"])

    # 2. Winter break (2027-02-01, between 362 and 363) -> intentionally syncs nearest upcoming 363
    tr_hol = FakeCatalogTransport(
        semester_id=362,
        semesters=[{"id": 362, "nameZh": "2026-2027秋"}, {"id": 363, "nameZh": "2026-2027春"}],
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="SP.01", course_name="春季课", semester=SEM_363)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_hol = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: tr_hol,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2027, 2, 1, 10, 0),
    )
    assert res_hol["data"]["semester"]["id"] == 363
    assert tr_hol.calls == [("ctx",), ("page", 363, 3, 133, 1)]
    assert any("假期预同步" in w and "2026-2027春" in w for w in res_hol["warnings"])
    assert not any("未覆盖今日" in w for w in res_hol["warnings"])

    # 3. Re-running during winter break after 363 is complete hits 0-browser offline short-circuit
    called = {"n": 0}

    def _boom_factory() -> FakeCatalogTransport:
        called["n"] += 1
        raise AssertionError("offline holiday short-circuit must not construct transport")

    res_hol_cached = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=_boom_factory,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2027, 2, 2, 10, 0),
    )
    assert called["n"] == 0 and res_hol_cached["from_cache"] is True
    assert res_hol_cached["data"]["semester"]["id"] == 363
    assert any("假期预同步" in w for w in res_hol_cached["warnings"])

    # 4. When all locally known semesters are expired, fall back to dropdown default instead of an expired semester
    sem_390 = {
        "id": 390,
        "code": "2027-20281",
        "nameZh": "2027-2028秋",
        "startDate": "2027-08-30",
        "endDate": "2028-01-16",
    }
    tr_exp = FakeCatalogTransport(
        semester_id=390,
        semesters=[{"id": 362, "nameZh": "2026-2027秋"}, {"id": 363, "nameZh": "2026-2027春"}, {"id": 390, "nameZh": "2027-2028秋"}],
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="F27.01", course_name="新秋课", semester=sem_390)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_exp = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: tr_exp,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2027, 9, 10, 10, 0),
    )
    assert res_exp["data"]["semester"]["id"] == 390
    assert tr_exp.calls == [("ctx",), ("page", 390, 3, 133, 1)]

    # 5. Cold start where dropdown default returns row.semester not covering today emits mismatch warning once
    isolated_paths.courses_file.unlink()
    tr_cold = FakeCatalogTransport(
        semester_id=363,
        semesters=[{"id": 363, "nameZh": "2026-2027春"}],
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="SP.01", course_name="春季课", semester=SEM_363)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="SP.02", course_name="春季课2", dtp_text="1~16周 周一 第一节~第二节 长安校区 教西A-101", semester=SEM_363)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_cold = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: tr_cold,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 0),
    )
    mismatch_warnings = [w for w in res_cold["warnings"] if "未覆盖今日" in w]
    assert len(mismatch_warnings) == 1


def test_catalog_empty_building_never_completes_and_preserves_snapshot(isolated_paths: AppPaths) -> None:
    # 1. All-empty first sync raises retryable UpstreamError and writes nothing
    tr_empty = FakeCatalogTransport(
        semester_id=363,
        semesters=[{"id": 363, "nameZh": "2026-2027春"}],
        pages={
            (3, 133, 1): _make_search_page([], current_page=1, total_pages=0, total_rows=0),
        },
    )
    with pytest.raises(UpstreamError) as exc_info:
        sync_course_catalog(
            isolated_paths,
            {"default_campus": "changan"},
            campus_arg="长安",
            building_arg="教西D",
            transport_factory=lambda: tr_empty,
            sleep_fn=lambda _s: None,
            now_dt=dt_campus(2026, 12, 6, 10, 0),
        )
    assert "0 条排课记录" in exc_info.value.message
    assert load_courses_cache(isolated_paths) is None

    # 2. Partial empty: 教西D succeeds, 教西A returns 0 rows -> 教西A recorded in empty_buildings and NOT marked complete
    tr_partial = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="D1", course_name="教西D课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
            (3, 130, 1): _make_search_page([], current_page=1, total_pages=0, total_rows=0),
        },
    )
    res_part = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: tr_partial,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 0),
    )
    assert res_part["ok"] is True
    assert res_part["data"]["synced_buildings"] == ["教学西楼D座"]
    assert res_part["data"]["empty_buildings"] == ["教学西楼A座"]
    assert res_part["data"]["failed_buildings"] == []
    assert res_part["data"]["buildings"]["教学西楼A座"]["status"] == "empty"
    assert res_part["data"]["buildings"]["教学西楼A座"]["complete"] is False
    assert any("本次返回 0 条排课记录" in w for w in res_part["warnings"])
    saved_cat = (load_courses_cache(isolated_paths) or {})["catalog"]["362"]["changan"]
    assert "教学西楼D座" in saved_cat and "教学西楼A座" not in saved_cat

    # 3. Re-run skips 教西D and retries previously empty 教西A
    tr_retry = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1", course_name="教西A课", dtp_text="1~16周 周一 第一节~第二节 长安校区 教西A-101", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
        },
    )
    res_retry = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D,教西A",
        transport_factory=lambda: tr_retry,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 5),
    )
    assert res_retry["data"]["skipped_buildings"] == ["教学西楼D座"]
    assert res_retry["data"]["synced_buildings"] == ["教学西楼A座"]
    assert tr_retry.calls == [("ctx",), ("page", 362, 3, 130, 1)]

    # 4. --fresh returning 0 rows preserves existing complete snapshot and raises retryable error
    tr_fresh_empty = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page([], current_page=1, total_pages=0, total_rows=0),
        },
    )
    with pytest.raises(UpstreamError) as exc_fresh:
        sync_course_catalog(
            isolated_paths,
            {"default_campus": "changan"},
            campus_arg="长安",
            building_arg="教西D",
            fresh=True,
            transport_factory=lambda: tr_fresh_empty,
            sleep_fn=lambda _s: None,
            now_dt=dt_campus(2026, 12, 6, 11, 0),
        )
    assert "已保留同学期既有完整快照" in exc_fresh.value.message
    preserved = (load_courses_cache(isolated_paths) or {})["catalog"]["362"]["changan"]["教学西楼D座"]
    assert preserved["complete"] is True and preserved["total_rows"] == 1
    assert preserved["rows"][0]["courseName"] == "教西D课"


def test_catalog_pagination_integrity_and_large_page_size(isolated_paths: AppPaths) -> None:
    # 1. Default page_size is 1000 and single large page syncs cleanly
    rows_single = [
        _make_lesson_row(code=f"S.{i}", course_name=f"单页课{i}", semester=SEM_362)
        for i in range(3)
    ]
    tr_single = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(rows_single, current_page=1, total_pages=1, total_rows=3, rows_per_page=1000),
        },
    )
    res_single = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        transport_factory=lambda: tr_single,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 0),
    )
    assert CATALOG_PAGE_SIZE == 1000
    assert tr_single.page_sizes == [1000]
    assert res_single["data"]["total_rows"] == 3

    # 2. All pagination integrity failures reject write and preserve existing 3-row snapshot
    p1_50 = [_make_lesson_row(code=f"P1.{i}", course_name=f"旧替换课{i}", semester=SEM_362) for i in range(50)]
    bad_cases: list[dict[tuple[int, int, int], Any]] = [
        # Last page short: declares 100 rows, receives 50 + 1 = 51
        {
            (3, 133, 1): _make_search_page(p1_50, current_page=1, total_pages=2, total_rows=100, rows_per_page=50),
            (3, 133, 2): _make_search_page(
                [_make_lesson_row(code="P2.0", course_name="缺行末页", semester=SEM_362)],
                current_page=2,
                total_pages=2,
                total_rows=100,
                rows_per_page=50,
            ),
        },
        # Duplicate page: page 2 returns currentPage=1
        {
            (3, 133, 1): _make_search_page(p1_50, current_page=1, total_pages=2, total_rows=100, rows_per_page=50),
            (3, 133, 2): _make_search_page(p1_50, current_page=1, total_pages=2, total_rows=100, rows_per_page=50),
        },
        # Mid-pagination drop to totalRows=0 & empty data must fail as pagination error (not empty building)
        {
            (3, 133, 1): _make_search_page(p1_50, current_page=1, total_pages=2, total_rows=100, rows_per_page=50),
            (3, 133, 2): _make_search_page([], current_page=2, total_pages=0, total_rows=0, rows_per_page=50),
        },
        # Single large page truncated: declares 10 rows on 1 page, returns 3
        {
            (3, 133, 1): _make_search_page(rows_single, current_page=1, total_pages=1, total_rows=10, rows_per_page=1000),
        },
        # Missing currentPage in _page_ (must not default to 1)
        {
            (3, 133, 1): {
                "data": rows_single,
                "_page_": {"rowsPerPage": 1000, "totalRows": 3, "totalPages": 1},
            },
        },
        # Missing totalRows in _page_ (must not default to 0)
        {
            (3, 133, 1): {
                "data": [],
                "_page_": {"currentPage": 1, "rowsPerPage": 1000, "totalPages": 0},
            },
        },
    ]

    for idx, pages_map in enumerate(bad_cases):
        tr_bad = FakeCatalogTransport(semester_id=362, pages=pages_map)
        with pytest.raises(UpstreamError):
            sync_course_catalog(
                isolated_paths,
                {"default_campus": "changan"},
                campus_arg="长安",
                building_arg="教西D",
                fresh=True,
                transport_factory=lambda t=tr_bad: t,
                sleep_fn=lambda _s: None,
                now_dt=dt_campus(2026, 12, 6, 11, idx),
            )
        preserved = (load_courses_cache(isolated_paths) or {})["catalog"]["362"]["changan"]["教学西楼D座"]
        assert preserved["complete"] is True and preserved["total_rows"] == 3
        assert [r["courseName"] for r in preserved["rows"]] == ["单页课0", "单页课1", "单页课2"]

    # 3. Mid-pagination drop to totalRows=0 on a second building is classified as failed (not empty)
    tr_mixed_fail = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1", course_name="教西A正常课", dtp_text="1~16周 周一 第一节~第二节 长安校区 教西A-101", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
            (3, 133, 1): _make_search_page(p1_50, current_page=1, total_pages=2, total_rows=100, rows_per_page=50),
            (3, 133, 2): _make_search_page([], current_page=2, total_pages=0, total_rows=0, rows_per_page=50),
        },
    )
    res_mixed = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西A,教西D",
        fresh=True,
        transport_factory=lambda: tr_mixed_fail,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 12, 0),
    )
    assert res_mixed["data"]["synced_buildings"] == ["教学西楼A座"]
    assert res_mixed["data"]["failed_buildings"] == ["教学西楼D座"]
    assert res_mixed["data"]["empty_buildings"] == []
    assert res_mixed["data"]["buildings"]["教学西楼D座"]["preserved_previous_snapshot"] is True

    # 4. Normal multi-page fallback succeeds when total_rows matches exact received count
    tr_multi = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="M1", course_name="多页课1", semester=SEM_362)],
                current_page=1,
                total_pages=2,
                total_rows=2,
                rows_per_page=1,
            ),
            (3, 133, 2): _make_search_page(
                [_make_lesson_row(code="M2", course_name="多页课2", semester=SEM_362)],
                current_page=2,
                total_pages=2,
                total_rows=2,
                rows_per_page=1,
            ),
        },
    )
    res_multi = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D",
        fresh=True,
        transport_factory=lambda: tr_multi,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 13, 0),
    )
    assert res_multi["data"]["total_rows"] == 2
    updated = (load_courses_cache(isolated_paths) or {})["catalog"]["362"]["changan"]["教学西楼D座"]
    assert updated["total_rows"] == 2 and [r["courseName"] for r in updated["rows"]] == ["多页课1", "多页课2"]


def test_catalog_sync_failure_reporting_retry_hints_and_diagnostics(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str], cli_catalog_sleeps: list[float]
) -> None:
    # 1. Single-building first-time truncation via CLI returns exit 20 with actionable resume hint and no bogus page 2
    tr_single_trunc = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1", course_name="教西A截断课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=2,
            ),
        },
    )
    rc_trunc = run_cli(
        ["courses", "sync-catalog", "--campus", "长安", "--building", "教西A"],
        paths=isolated_paths,
        transport_factory_override=lambda: tr_single_trunc,
        now_dt=dt_campus(2026, 12, 6, 10, 0),
    )
    assert rc_trunc == EXIT_UPSTREAM_ERROR
    err_trunc = json.loads(capsys.readouterr().out)
    assert err_trunc["ok"] is False
    assert "教学西楼A座" in err_trunc["message"]
    assert "实收行数" in err_trunc["message"] and "第 2 页" not in err_trunc["message"]
    assert "半栋结果已丢弃" not in err_trunc["message"] and "未写入" in err_trunc["message"]
    assert "sync-catalog" in err_trunc["hint"] and "续传" in err_trunc["hint"]
    assert load_courses_cache(isolated_paths) is None

    # 2. Missing currentPage via CLI preserves schema_diff and upstream targeted hint alongside retry guidance
    tr_missing_pg = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 130, 1): {
                "data": [_make_lesson_row(code="A1", course_name="缺页码课", semester=SEM_362)],
                "_page_": {"rowsPerPage": 1000, "totalRows": 1, "totalPages": 1},
            },
        },
    )
    rc_schema = run_cli(
        ["courses", "sync-catalog", "--campus", "长安", "--building", "教西A"],
        paths=isolated_paths,
        transport_factory_override=lambda: tr_missing_pg,
        now_dt=dt_campus(2026, 12, 6, 10, 1),
    )
    assert rc_schema == EXIT_UPSTREAM_ERROR
    err_schema = json.loads(capsys.readouterr().out)
    assert err_schema["diagnostic"]["stage"] == "schema_parse"
    assert err_schema["diagnostic"]["schema_diff"] is not None
    assert "currentPage" in err_schema["diagnostic"]["schema_diff"]["missing_keys"]
    assert "sync-catalog" in err_schema["hint"] and "nwpu-campus status" in err_schema["hint"]

    # Seed complete snapshots for 教西D only, then test mixed preserved + first-time all-unsuccessful hint
    merge_catalog_building(
        isolated_paths,
        362,
        "changan",
        "教学西楼D座",
        {
            "complete": True,
            "synced_at": "2026-12-06T09:00:00+08:00",
            "total_rows": 1,
            "rows": [{"courseName": "教西D旧课", "teachers": ["张老师"], "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西D-101"}],
        },
        semester_meta=SEM_362,
    )
    tr_mixed_state = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page([], current_page=1, total_pages=0, total_rows=0),
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A1", course_name="教西A截断课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=2,
            ),
        },
    )
    with pytest.raises(UpstreamError) as exc_mixed_state:
        sync_course_catalog(
            isolated_paths,
            {"default_campus": "changan"},
            campus_arg="长安",
            building_arg="教西D,教西A",
            fresh=True,
            transport_factory=lambda: tr_mixed_state,
            sleep_fn=lambda _s: None,
            now_dt=dt_campus(2026, 12, 6, 10, 5),
        )
    assert "教学西楼D座" in exc_mixed_state.value.message and "教学西楼A座" in exc_mixed_state.value.message
    assert "--fresh" in exc_mixed_state.value.hint and "sync-catalog" in exc_mixed_state.value.hint

    # Seed 教西A snapshot as well, then test:
    # 3. Partial success (教西D succeeds, 教西A single-page truncated) -> warning states row mismatch and never says "第 2 页"
    merge_catalog_building(
        isolated_paths,
        362,
        "changan",
        "教学西楼A座",
        {
            "complete": True,
            "synced_at": "2026-12-06T09:00:00+08:00",
            "total_rows": 1,
            "rows": [{"courseName": "教西A旧课", "teachers": ["李老师"], "dateTimePlaceText": "1~16周 周一 第一节~第二节 长安校区 教西A-101"}],
        },
        semester_meta=SEM_362,
    )
    tr_part_trunc = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page(
                [_make_lesson_row(code="D2", course_name="教西D新课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=1,
            ),
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A2", course_name="教西A截断课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=2,
            ),
        },
    )
    res_part = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D,教西A",
        fresh=True,
        transport_factory=lambda: tr_part_trunc,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 10),
    )
    assert res_part["data"]["synced_buildings"] == ["教学西楼D座"]
    assert res_part["data"]["failed_buildings"] == ["教学西楼A座"]
    assert all("第 2 页" not in w for w in res_part["warnings"])
    assert any("教学西楼A座" in w and "实收行数" in w and "--fresh" in w for w in res_part["warnings"])

    # 4. --fresh where both preserved buildings fail/empty -> CLI error lists both buildings, preserved snapshot, and --fresh hint
    tr_both_bad = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 133, 1): _make_search_page([], current_page=1, total_pages=0, total_rows=0),
            (3, 130, 1): _make_search_page(
                [_make_lesson_row(code="A3", course_name="教西A截断课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=2,
            ),
        },
    )
    assert cli_catalog_sleeps == []
    rc_both = run_cli(
        ["courses", "sync-catalog", "--campus", "长安", "--building", "教西D,教西A", "--fresh"],
        paths=isolated_paths,
        transport_factory_override=lambda: tr_both_bad,
        now_dt=dt_campus(2026, 12, 6, 10, 20),
    )
    assert rc_both == EXIT_UPSTREAM_ERROR
    assert cli_catalog_sleeps == pytest.approx([CATALOG_PAGE_DELAY_SECONDS])
    err_both = json.loads(capsys.readouterr().out)
    assert "教学西楼D座" in err_both["message"] and "0 条排课记录" in err_both["message"]
    assert "教学西楼A座" in err_both["message"] and "实收行数" in err_both["message"]
    assert "已保留同学期既有完整快照" in err_both["message"]
    assert "--fresh" in err_both["hint"]
    assert "第 2 页" not in err_both["message"]
    saved_changan = (load_courses_cache(isolated_paths) or {})["catalog"]["362"]["changan"]
    assert saved_changan["教学西楼D座"]["rows"][0]["courseName"] == "教西D新课"
    assert saved_changan["教学西楼A座"]["rows"][0]["courseName"] == "教西A旧课"

    # 5. Partial success with a first-time building failure uses clean "未写入" warning wording without repeating "半栋结果已丢弃"
    tr_first_warn = FakeCatalogTransport(
        semester_id=362,
        pages={
            (3, 131, 1): _make_search_page(
                [_make_lesson_row(code="B1", course_name="教西B截断课", semester=SEM_362)],
                current_page=1,
                total_pages=1,
                total_rows=2,
            ),
        },
    )
    res_first_warn = sync_course_catalog(
        isolated_paths,
        {"default_campus": "changan"},
        campus_arg="长安",
        building_arg="教西D,教西B",
        transport_factory=lambda: tr_first_warn,
        sleep_fn=lambda _s: None,
        now_dt=dt_campus(2026, 12, 6, 10, 25),
    )
    assert res_first_warn["data"]["skipped_buildings"] == ["教学西楼D座"]
    assert res_first_warn["data"]["failed_buildings"] == ["教学西楼B座"]
    assert all("半栋结果已丢弃" not in w for w in res_first_warn["warnings"])
    assert any("教学西楼B座" in w and "未写入，重跑可续传该栋" in w for w in res_first_warn["warnings"])

    # 6. Missing jwxt building ID causing all-unsuccessful CLI failure surfaces rooms sync-meta guidance without page calls
    meta_new_bldg = make_sample_meta()
    meta_new_bldg["campuses"]["changan"]["buildings"].append("新实验楼")
    atomic_write_json(isolated_paths.meta_file, meta_new_bldg)
    tr_missing_id = FakeCatalogTransport(semester_id=362)
    rc_missing_id = run_cli(
        ["courses", "sync-catalog", "--campus", "长安", "--building", "新实验楼"],
        paths=isolated_paths,
        transport_factory_override=lambda: tr_missing_id,
        now_dt=dt_campus(2026, 12, 6, 10, 30),
    )
    assert rc_missing_id == EXIT_UPSTREAM_ERROR
    err_missing_id = json.loads(capsys.readouterr().out)
    assert "新实验楼" in err_missing_id["message"]
    assert "rooms sync-meta" in err_missing_id["message"]
    assert tr_missing_id.calls == [("ctx",)]
