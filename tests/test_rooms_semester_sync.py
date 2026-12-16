"""Tests for vacation probe cooldown, semester switches, unlabeled week segmentation/provenance, and per-campus degradation."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_OK,
    EXIT_OUT_OF_SEMESTER,
    EXIT_UPSTREAM_ERROR,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths
from nwpu_campus.rooms_clean import clean_entry_a_weeks, extract_raw_entry_a_weeks
from nwpu_campus.rooms_compute import _get_semester_week_range, is_b_start_date_aligned
from nwpu_campus.store import atomic_write_json, load_meta, load_sync_state, summarize_meta_flags
from tests.conftest import (
    FakeTransport,
    dt_campus,
    make_changan_layout as _make_changan_layout,
    make_sample_meta,
    make_youyi_summer_layout as _make_youyi_summer_layout,
)


def test_ten_day_vacation_probes_only_day1_and_day8_and_error_does_not_cooldown(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    probe_days: list[str] = []

    def make_transport_for(day_label: str, *, fail: bool = False) -> FakeTransport:
        def probe(_p: str, _params: Any) -> dict[str, Any]:
            probe_days.append(day_label)
            if fail:
                raise UpstreamError("503 during probe", stage="api_fetch", http_status=503)
            return {
                "success": True,
                "code": 200,
                "data": [
                    {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                    {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
                ],
            }

        return FakeTransport(entry_a_get={"idle-classroom:week/{campus}": probe})

    # Network error during probe exits 20 without setting cooldown
    rc_err = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-02-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: make_transport_for("err", fail=True),
        now_dt=dt_campus(2027, 2, 1, 10, 0),
    )
    assert rc_err == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    st_err, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_err["vacation_probe"]["rooms"] == {}
    probe_days.clear()

    day1_ts: str | None = None
    for offset in range(10):
        d = datetime(2027, 2, 1, 10, 0, tzinfo=dt_campus(2027, 2, 1).tzinfo) + timedelta(days=offset)
        day_str = d.date().isoformat()
        rc = run_cli(
            ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", day_str],
            paths=isolated_paths,
            transport_factory_override=lambda ds=day_str: make_transport_for(ds),
            now_dt=d,
        )
        assert rc == EXIT_OUT_OF_SEMESTER
        _ = capsys.readouterr()
        st, _ = load_sync_state(isolated_paths, allow_write=False)
        cur_ts = st["vacation_probe"]["rooms"].get("changan")
        if offset == 0:
            day1_ts = cur_ts
            assert day1_ts is not None
        elif 1 <= offset <= 6:
            assert cur_ts == day1_ts

    assert probe_days == ["2027-02-01", "2027-02-08"]



def test_same_semester_extension_vs_new_semester_and_misaligned_b_recovery(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # Multi-semester week list does not merge across semesters
    mixed_weeks = [
        {"week_of_semester": 1, "start_date": "2026-08-10", "end_date": "2026-08-16", "semester_name": "2026-20271"},
        {"week_of_semester": 23, "start_date": "2027-01-11", "end_date": "2027-01-17", "semester_name": "2026-20271"},
        {"week_of_semester": 1, "start_date": "2027-03-01", "end_date": "2027-03-07", "semester_name": "2026-20272"},
        {"week_of_semester": 20, "start_date": "2027-07-12", "end_date": "2027-07-18", "semester_name": "2026-20272"},
    ]
    r_spring = _get_semester_week_range(mixed_weeks, ref_date=dt_campus(2027, 3, 1).date())
    assert r_spring is not None
    assert r_spring[0].isoformat() == "2027-03-01" and r_spring[1].isoformat() == "2027-07-18"

    # Same-semester extension updates weeks only (0 get-rooms calls)
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    t_ext = FakeTransport(
        entry_a_get={
            "idle-classroom:week/{campus}": {
                "success": True,
                "code": 200,
                "data": [
                    {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                    {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
                    {"semesterName": "2026-20271", "weekOfSemester": 24, "startDateOfWeek": "2027-01-18", "endDateOfWeek": "2027-01-24"},
                ],
            }
        },
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"1": [{"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            }
        },
    )
    rc_ext = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-01-18"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_ext,
        now_dt=dt_campus(2027, 1, 18, 10, 0),
    )
    assert rc_ext == EXIT_OK
    _ = capsys.readouterr()
    assert not any(c[0] == "entry_b_get" for c in t_ext.calls)

    # New semester switch + Entry B 503 preserves old meta.json
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    old_meta_raw = isolated_paths.meta_file.read_text(encoding="utf-8")
    spring_weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20272", "weekOfSemester": 1, "startDateOfWeek": "2027-03-01", "endDateOfWeek": "2027-03-07"},
            {"semesterName": "2026-20272", "weekOfSemester": 20, "startDateOfWeek": "2027-07-12", "endDateOfWeek": "2027-07-18"},
        ],
    }
    t_transient = FakeTransport(
        entry_a_get={
            "idle-classroom:week/{campus}": spring_weeks_payload,
            "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
        },
        entry_b_error=UpstreamError("503 jwxt down", stage="api_fetch", http_status=503),
    )
    rc_tr = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-03-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_transient,
        now_dt=dt_campus(2027, 3, 1, 10, 0),
    )
    assert rc_tr == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_text(encoding="utf-8") == old_meta_raw

    # Stale Entry B startDate during new semester disables fallback until Entry B catches up
    b_free_list_calls_1: list[dict[str, Any]] = []
    t_q1 = FakeTransport(
        entry_a_get={
            "idle-classroom:week/{campus}": spring_weeks_payload,
            "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": _make_changan_layout("2026-08-31"),
        },
        entry_a_batch={"教学西楼D座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post=lambda payload: b_free_list_calls_1.append(payload) or {"roomList": []},
    )
    rc_q1 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-03-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_q1,
        now_dt=dt_campus(2027, 3, 1, 10, 0),
    )
    assert rc_q1 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert b_free_list_calls_1 == []
    m1 = load_meta(isolated_paths)
    assert m1 is not None
    assert m1["campuses"]["changan"]["schedule_verified"] is False
    assert m1["campuses"]["changan"]["schedule"] is None
    jwxt_av1, perm_den1, _deg1 = summarize_meta_flags(m1)
    assert jwxt_av1 is False
    assert perm_den1 is False

    # Next query after Entry B updates startDate auto-recovers fallback
    b_free_list_calls_2: list[dict[str, Any]] = []
    t_q2 = FakeTransport(
        entry_b_get={
            "jwxt:get-table-layout-campus": _make_changan_layout("2027-03-01"),
            "jwxt:get-buildings": [{"id": 133, "nameZh": "教学西楼D座"}],
            "jwxt:get-rooms": [
                {"nameZh": "教西D-301", "seatsForLesson": 260, "enabled": True, "virtual": False, "experiment": False}
            ],
        },
        entry_a_batch={"教学西楼D座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post=lambda payload: (
            b_free_list_calls_2.append(payload)
            or {
                "roomList": [
                    {
                        "id": 1432,
                        "nameZh": "教西D-301",
                        "building": {"id": 133, "nameZh": "教学西楼D座"},
                        "floor": 1,
                        "virtual": False,
                        "seatsForLesson": 260,
                    }
                ]
            }
        ),
    )
    rc_q2 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-03-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_q2,
        now_dt=dt_campus(2027, 3, 1, 10, 5),
    )
    assert rc_q2 == EXIT_OK
    r_q2 = json.loads(capsys.readouterr().out)
    assert r_q2["source"] == "jwxt-free-list-fallback"
    assert len(b_free_list_calls_2) == 1
    assert b_free_list_calls_2[0]["dateTimeSegmentCmd"]["week"] == 1
    m2 = load_meta(isolated_paths)
    assert m2 is not None and m2["campuses"]["changan"]["schedule_verified"] is True

    # Unverified v2 meta triggers Entry B re-verification
    unver_meta = make_sample_meta(jwxt_available=False, schedule_verified=False, jwxt_permission_denied=False)
    atomic_write_json(isolated_paths.meta_file, unver_meta)
    t_leg = FakeTransport(
        entry_b_get={
            "jwxt:get-table-layout-campus": _make_changan_layout("2026-08-31"),
            "jwxt:get-buildings": [{"id": 133, "nameZh": "教学西楼D座"}],
            "jwxt:get-rooms": [],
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
    )
    rc_leg = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_leg,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_leg == EXIT_OK
    _ = capsys.readouterr()
    assert any(c[0] == "entry_b_get" and c[1] == "jwxt:get-table-layout-campus" for c in t_leg.calls)

    # Youyi seasonal check rejects empty courseUnits or misaligned startDate
    youyi_spring_raw_weeks = [
        {"weekOfSemester": 1, "startDateOfWeek": "2026-02-23", "endDateOfWeek": "2026-03-01", "semesterName": "2025-20262"},
        {"weekOfSemester": 10, "startDateOfWeek": "2026-04-27", "endDateOfWeek": "2026-05-03", "semesterName": "2025-20262"},
    ]
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(raw_weeks=youyi_spring_raw_weeks, start_date="2026-02-23"),
    )
    t_bad_season = FakeTransport(
        entry_b_get={
            "jwxt:get-table-layout-campus": {
                "startDate": "2025-09-01",
                "changeMonth": 5,
                "changeDayOfMonth": 1,
                "courseUnits": [],
            }
        },
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"5": [{"classroomName": "诚字楼227", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            }
        },
    )
    rc_bad_season = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--units", "7-8", "--date", "2026-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_bad_season,
        now_dt=dt_campus(2026, 5, 1, 10, 0),
    )
    assert rc_bad_season == EXIT_OK
    _ = capsys.readouterr()
    st_season, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_season.get("youyi_season_checked_date") is None

    # Explicit sync-meta on semester switch + Entry B 503 preserves old meta, then recovers
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    fall_meta_raw = isolated_paths.meta_file.read_text(encoding="utf-8")
    rc_sync_503 = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": spring_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_error=UpstreamError("503 jwxt down", stage="api_fetch", http_status=503),
        ),
        now_dt=dt_campus(2027, 3, 1, 10, 0),
    )
    assert rc_sync_503 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_text(encoding="utf-8") == fall_meta_raw

    rc_sync_ok = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": spring_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _make_changan_layout("2027-03-01"),
                "jwxt:get-buildings": [{"id": 133, "nameZh": "教学西楼D座"}],
                "jwxt:get-rooms": [],
            },
        ),
        now_dt=dt_campus(2027, 3, 1, 10, 5),
    )
    assert rc_sync_ok == EXIT_OK
    _ = capsys.readouterr()
    m_synced = load_meta(isolated_paths)
    assert m_synced is not None
    assert summarize_meta_flags(m_synced)[0] is True
    assert m_synced["campuses"]["changan"]["schedule_verified"] is True
    assert m_synced["campuses"]["changan"]["schedule"]["startDate"] == "2027-03-01"

    # Per-campus isolation: Changan verified while Youyi returns 403
    isolated_paths.meta_file.unlink(missing_ok=True)
    fall_weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
        ],
    }

    def _layout_changan_ok_youyi_403(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if (params or {}).get("campusId") == 2:
            raise UpstreamError("youyi 403", stage="api_fetch", http_status=403, final_page_category="access_denied")
        return _make_changan_layout("2026-08-31")

    rc_mix1 = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": fall_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _layout_changan_ok_youyi_403,
                "jwxt:get-buildings": [{"id": 133, "nameZh": "教学西楼D座"}],
                "jwxt:get-rooms": [],
            },
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_mix1 == EXIT_OK
    _ = capsys.readouterr()
    m_mix1 = load_meta(isolated_paths)
    assert m_mix1 is not None
    assert m_mix1["campuses"]["changan"]["schedule_verified"] is True
    assert m_mix1["campuses"]["changan"]["jwxt_permission_denied"] is False
    assert m_mix1["campuses"]["youyi"]["schedule_verified"] is False
    assert m_mix1["campuses"]["youyi"]["jwxt_permission_denied"] is True
    jwxt_av_m1, perm_den_m1, _ = summarize_meta_flags(m_mix1)
    assert jwxt_av_m1 is True
    assert perm_den_m1 is False
    mix1_bytes = isolated_paths.meta_file.read_bytes()

    # Explicit sync-meta with Changan Entry B 503 preserves meta byte-for-byte
    def _layout_changan_503_youyi_403(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if (params or {}).get("campusId") == 2:
            raise UpstreamError("youyi 403", stage="api_fetch", http_status=403, final_page_category="access_denied")
        raise UpstreamError("changan 503", stage="api_fetch", http_status=503)

    rc_mix2 = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": spring_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_get={"jwxt:get-table-layout-campus": _layout_changan_503_youyi_403},
        ),
        now_dt=dt_campus(2027, 3, 1, 10, 0),
    )
    assert rc_mix2 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_bytes() == mix1_bytes

    # Query-triggered semester switch with Changan Entry B 503 also preserves meta
    rc_mix_auto = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "7-8", "--date", "2027-03-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": spring_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_get={"jwxt:get-table-layout-campus": _layout_changan_503_youyi_403},
        ),
        now_dt=dt_campus(2027, 3, 1, 10, 1),
    )
    assert rc_mix_auto == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_bytes() == mix1_bytes

    # Changan recovery updates cleanly while Youyi remains 403
    def _layout_changan_spring_youyi_403(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if (params or {}).get("campusId") == 2:
            raise UpstreamError("youyi 403", stage="api_fetch", http_status=403, final_page_category="access_denied")
        return _make_changan_layout("2027-03-01")

    rc_mix3 = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": spring_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _layout_changan_spring_youyi_403,
                "jwxt:get-buildings": [{"id": 133, "nameZh": "教学西楼D座"}],
                "jwxt:get-rooms": [],
            },
        ),
        now_dt=dt_campus(2027, 3, 1, 10, 5),
    )
    assert rc_mix3 == EXIT_OK
    _ = capsys.readouterr()
    m_mix3 = load_meta(isolated_paths)
    assert m_mix3 is not None
    assert m_mix3["campuses"]["changan"]["schedule_verified"] is True
    assert m_mix3["campuses"]["changan"]["schedule"]["startDate"] == "2027-03-01"
    assert m_mix3["campuses"]["youyi"]["jwxt_permission_denied"] is True

    # First-iterated campus returning 403 does not short-circuit the second campus
    isolated_paths.meta_file.unlink(missing_ok=True)
    probed_campus_ids: list[int] = []

    def _layout_changan_403_youyi_ok(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        cid = int((params or {}).get("campusId") or 0)
        probed_campus_ids.append(cid)
        if cid == 3:
            raise UpstreamError("changan 403", stage="api_fetch", http_status=403, final_page_category="access_denied")
        return _make_youyi_summer_layout("2026-08-31")

    rc_rev = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:week/{campus}": fall_weeks_payload,
                "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["诚字楼"]},
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _layout_changan_403_youyi_ok,
                "jwxt:get-buildings": [{"id": 22, "nameZh": "诚字楼"}],
                "jwxt:get-rooms": [],
            },
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_rev == EXIT_OK
    _ = capsys.readouterr()
    assert probed_campus_ids == [3, 2]
    m_rev = load_meta(isolated_paths)
    assert m_rev is not None
    assert m_rev["campuses"]["changan"]["jwxt_permission_denied"] is True
    assert m_rev["campuses"]["changan"]["schedule_verified"] is False
    assert m_rev["campuses"]["youyi"]["jwxt_permission_denied"] is False
    assert m_rev["campuses"]["youyi"]["schedule_verified"] is True
    jwxt_av_rev, perm_den_rev, _ = summarize_meta_flags(m_rev)
    assert jwxt_av_rev is True
    assert perm_den_rev is False



def test_unlabeled_weeks_conservative_fallback() -> None:
    """When `semesterName` is absent, allow monotonic single-semester calendars and fail-closed on mixed/resetting weeks."""
    sparse_unlabeled = clean_entry_a_weeks(
        extract_raw_entry_a_weeks(
            {
                "success": True,
                "code": 200,
                "data": [
                    {"weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                    {"weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
                    {"weekOfSemester": 17, "startDateOfWeek": "2026-11-30", "endDateOfWeek": "2026-12-06"},
                    {"weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
                ],
            }
        )
    )
    assert _get_semester_week_range(sparse_unlabeled, ref_date=date(2026, 11, 28)) == (
        date(2026, 8, 10),
        date(2027, 1, 17),
        None,
    )
    aligned, _, _ = is_b_start_date_aligned("2026-08-31", sparse_unlabeled, ref_date=date(2026, 11, 28))
    assert aligned is True

    # Unlabeled multi-semester reset (week 20 -> week 1) fails closed (None) so Fall & Spring are never merged!
    mixed_unlabeled = clean_entry_a_weeks(
        extract_raw_entry_a_weeks(
            {
                "success": True,
                "code": 200,
                "data": [
                    {"weekOfSemester": 1, "startDateOfWeek": "2026-08-31", "endDateOfWeek": "2026-09-06"},
                    {"weekOfSemester": 20, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
                    {"weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28"},
                ],
            }
        )
    )
    assert _get_semester_week_range(mixed_unlabeled, ref_date=date(2026, 11, 28)) is None


def test_per_campus_degraded_isolation_and_unindexed_room_flag(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changan verified + Youyi 403 keeps Changan responses clean while preserving per-room unindexed & Youyi degraded warnings."""

    def _a_buildings(path: str, _p: Any) -> dict[str, Any]:
        return {
            "success": True,
            "code": 200,
            "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else ["教学西楼D座"],
        }

    def _b_buildings(_p: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        if (params or {}).get("campusId") == 2:
            return [{"id": 22, "nameZh": "诚字楼"}]
        return [{"id": 133, "nameZh": "教学西楼D座"}]

    def _b_rooms(_p: str, params: dict[str, Any] | None) -> list[dict[str, Any]]:
        if (params or {}).get("buildingId") == 133:
            return [{"nameZh": "教西D-301", "seatsForLesson": 260, "enabled": True, "virtual": False, "experiment": False}]
        return [{"nameZh": "诚字楼227", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]

    fall_labeled_weeks = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
            {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
        ],
    }

    def _layout_ca_ok_yy_403(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if (params or {}).get("campusId") == 2:
            raise UpstreamError("youyi 403", stage="api_fetch", http_status=403, final_page_category="access_denied")
        return _make_changan_layout("2026-08-31")

    rc_split_sync = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:building/{campus}": _a_buildings,
                "idle-classroom:week/{campus}": fall_labeled_weeks,
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _layout_ca_ok_yy_403,
                "jwxt:get-buildings": _b_buildings,
                "jwxt:get-rooms": _b_rooms,
            },
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_split_sync == EXIT_OK
    _ = capsys.readouterr()
    m_split = load_meta(isolated_paths)
    assert m_split is not None and summarize_meta_flags(m_split)[2] is True

    # Changan empty window: 0 network, schedule_verified=True
    t_zero = FakeTransport()
    rc_ca_empty = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_zero,
        now_dt=dt_campus(2026, 11, 28, 20, 0),
    )
    assert rc_ca_empty == EXIT_OK
    r_ca_empty = json.loads(capsys.readouterr().out)
    assert t_zero.calls == []
    assert r_ca_empty["data"]["schedule_verified"] is True
    assert r_ca_empty["data"]["metadata_degraded"] is False
    assert not any("降级" in w or "内置作息" in w for w in r_ca_empty["warnings"])

    # Changan normal query: indexed room clean, unindexed room still metadata_degraded=True
    rc_ca_norm = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_batch={
                "教学西楼D座": {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {
                            "countMap": {
                                "6": [
                                    {"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True},
                                    {"classroomName": "教西D-302", "unitList": ["7", "8"], "isIdle": True},
                                ]
                            }
                        },
                    },
                }
            }
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_ca_norm == EXIT_OK
    r_ca_norm = json.loads(capsys.readouterr().out)
    assert not any("降级" in w or "内置作息" in w for w in r_ca_norm["warnings"])
    by_name = {r["room"]: r for r in r_ca_norm["data"]["rooms"]}
    assert "metadata_degraded" not in by_name["教西D301"]
    assert by_name["教西D301"]["seats_for_lesson"] == 260
    assert by_name["教西D302"].get("metadata_degraded") is True
    assert by_name["教西D302"]["seats_for_lesson"] is None

    # Youyi queries still report degraded warnings and flags
    rc_yy_empty = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=dt_campus(2026, 11, 28, 20, 0),
    )
    assert rc_yy_empty == EXIT_OK
    r_yy_empty = json.loads(capsys.readouterr().out)
    assert r_yy_empty["data"]["schedule_verified"] is False
    assert r_yy_empty["data"]["metadata_degraded"] is True
    assert any("降级" in w or "内置作息" in w for w in r_yy_empty["warnings"])

    rc_yy_norm = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_batch={
                "诚字楼": {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {"countMap": {"6": [{"classroomName": "诚字楼227", "unitList": ["7", "8"], "isIdle": True}]}},
                    },
                }
            }
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_yy_norm == EXIT_OK
    r_yy_norm = json.loads(capsys.readouterr().out)
    assert any("降级" in w for w in r_yy_norm["warnings"])
    assert r_yy_norm["data"]["rooms"][0].get("metadata_degraded") is True

