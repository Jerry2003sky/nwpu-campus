"""Tests for Youyi summer/winter seasonal schedule verification, short-circuit, and Entry B fallback verification state."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nwpu_campus.campus import BUILTIN_SCHEDULES
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import EXIT_OK, EXIT_UPSTREAM_ERROR, UpstreamError
from nwpu_campus.paths import AppPaths
from nwpu_campus.store import atomic_write_json, load_sync_state
from tests.conftest import (
    FakeTransport,
    dt_campus,
    make_changan_layout as _make_changan_layout,
    make_raw_b_room,
    make_sample_meta,
    make_youyi_summer_layout as _make_youyi_summer_layout,
)


def test_youyi_summer_cold_start_hits_unit_13_and_empty_window_short_circuits(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    spring_weeks = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2025-20262", "weekOfSemester": 1, "startDateOfWeek": "2026-02-23", "endDateOfWeek": "2026-03-01"},
            {"semesterName": "2025-20262", "weekOfSemester": 12, "startDateOfWeek": "2026-05-11", "endDateOfWeek": "2026-05-17"},
        ],
    }

    def _layout_by_campus(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        cid = (params or {}).get("campusId")
        return _make_youyi_summer_layout("2026-02-23") if cid == 2 else _make_changan_layout("2026-02-23")

    t_cold = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda path, _p: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in path else ["教学西楼D座"],
            },
            "idle-classroom:week/{campus}": spring_weeks,
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": _layout_by_campus,
            "jwxt:get-buildings": lambda _p, params: [{"id": 22, "nameZh": "诚字楼"}] if (params or {}).get("campusId") == 2 else [{"id": 133, "nameZh": "教学西楼D座"}],
            "jwxt:get-rooms": lambda _p, params: (
                [{"nameZh": "诚字楼227", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]
                if (params or {}).get("buildingId") == 22
                else []
            ),
        },
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"5": [{"classroomName": "诚字楼227", "unitList": ["13"], "isIdle": True}]}},
                },
            }
        },
    )

    # Cold start at Youyi summer 21:55-22:00 syncs official schedule and hits unit 13
    assert not isolated_paths.meta_file.exists()
    rc_cold = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2026-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_cold,
        now_dt=dt_campus(2026, 5, 15, 20, 0),
    )
    assert rc_cold == EXIT_OK
    r_cold = json.loads(capsys.readouterr().out)
    assert r_cold["data"]["units"] == [13]
    assert [r["room"] for r in r_cold["data"]["rooms"]] == ["诚字楼227"]

    # Warm verified empty window 22:30-23:00 uses 0 network calls
    t_zero = FakeTransport()
    rc_warm_sc = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_zero,
        now_dt=dt_campus(2026, 5, 15, 20, 0),
    )
    assert rc_warm_sc == EXIT_OK
    r_warm_sc = json.loads(capsys.readouterr().out)
    assert r_warm_sc["source"] == "local-schedule"
    assert t_zero.calls == []

    # Cold start empty window syncs meta then short-circuits before Entry A matrix
    isolated_paths.meta_file.unlink()
    t_cold_sc = FakeTransport(
        entry_a_get=t_cold._entry_a_get,
        entry_b_get=t_cold._entry_b_get,
        entry_a_batch_error=AssertionError("Entry A matrix must NOT be called after short-circuit!"),
    )
    rc_cold_sc = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_cold_sc,
        now_dt=dt_campus(2026, 5, 15, 20, 0),
    )
    assert rc_cold_sc == EXIT_OK
    r_cold_sc = json.loads(capsys.readouterr().out)
    assert r_cold_sc["source"] == "local-schedule"
    assert not any(c[0] == "entry_a_batch" for c in t_cold_sc.calls)

    # Degraded account does not re-probe Entry B on empty window
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(jwxt_available=False, jwxt_permission_denied=True),
    )
    t_deg = FakeTransport()
    rc_deg = run_cli(
        ["rooms", "free", "--building", "教西D", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_deg,
        now_dt=dt_campus(2026, 11, 28, 20, 0),
    )
    assert rc_deg == EXIT_OK
    _ = capsys.readouterr()
    assert t_deg.calls == []

    # Cross-semester Youyi query syncs Spring summer schedule instead of short-circuiting
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    spring_2027_weeks = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20272", "weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28"},
            {"semesterName": "2026-20272", "weekOfSemester": 12, "startDateOfWeek": "2027-05-10", "endDateOfWeek": "2027-05-16"},
        ],
    }

    def _layout_2027(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        cid = (params or {}).get("campusId")
        return _make_youyi_summer_layout("2027-02-22") if cid == 2 else _make_changan_layout("2027-02-22")

    t_cross_sem = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": t_cold._entry_a_get["idle-classroom:building/{campus}"],
            "idle-classroom:week/{campus}": spring_2027_weeks,
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": _layout_2027,
            "jwxt:get-buildings": t_cold._entry_b_get["jwxt:get-buildings"],
            "jwxt:get-rooms": t_cold._entry_b_get["jwxt:get-rooms"],
        },
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "诚字楼227", "unitList": ["13"], "isIdle": True}]}},
                },
            }
        },
    )
    rc_cross = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2027-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_cross_sem,
        now_dt=dt_campus(2027, 5, 15, 20, 0),
    )
    assert rc_cross == EXIT_OK
    r_cross = json.loads(capsys.readouterr().out)
    assert r_cross["data"]["units"] == [13]
    assert [r["room"] for r in r_cross["data"]["rooms"]] == ["诚字楼227"]

    # Same-semester hot cache empty window on 2027-05-15 22:30-23:00 -> STILL 0 network!
    t_hot_2027 = FakeTransport()
    rc_hot_2027 = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2027-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_hot_2027,
        now_dt=dt_campus(2027, 5, 15, 20, 0),
    )
    assert rc_hot_2027 == EXIT_OK
    assert json.loads(capsys.readouterr().out)["source"] == "local-schedule"
    assert t_hot_2027.calls == []

    # Mixed Fall+Spring Entry A weeks cached while Entry B only verified Fall winter schedule
    isolated_paths.meta_file.unlink(missing_ok=True)
    mixed_fall_spring_weeks = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
            {"semesterName": "2026-20271", "weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
            {"semesterName": "2026-20272", "weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28"},
            {"semesterName": "2026-20272", "weekOfSemester": 12, "startDateOfWeek": "2027-05-10", "endDateOfWeek": "2027-05-16"},
        ],
    }

    def _layout_fall_winter(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        cid = (params or {}).get("campusId")
        if cid == 2:
            return {
                "startDate": "2026-08-31",
                "changeMonth": None,
                "changeDayOfMonth": None,
                "courseUnits": list(BUILTIN_SCHEDULES["youyi"]["courseUnits"]),
            }
        return _make_changan_layout("2026-08-31")

    rc_mixed_sync = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_a_get={
                "idle-classroom:building/{campus}": t_cold._entry_a_get["idle-classroom:building/{campus}"],
                "idle-classroom:week/{campus}": mixed_fall_spring_weeks,
            },
            entry_b_get={
                "jwxt:get-table-layout-campus": _layout_fall_winter,
                "jwxt:get-buildings": t_cold._entry_b_get["jwxt:get-buildings"],
                "jwxt:get-rooms": t_cold._entry_b_get["jwxt:get-rooms"],
            },
        ),
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_mixed_sync == EXIT_OK
    _ = capsys.readouterr()
    mixed_meta_bytes = isolated_paths.meta_file.read_bytes()

    # Same-semester control on mixed weeks uses 0 network calls
    t_mixed_same = FakeTransport()
    rc_mixed_same = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_mixed_same,
        now_dt=dt_campus(2026, 11, 28, 20, 0),
    )
    assert rc_mixed_same == EXIT_OK
    assert json.loads(capsys.readouterr().out)["source"] == "local-schedule"
    assert t_mixed_same.calls == []

    # Spring target hitting Entry B 503 exits 20 and preserves meta.json byte-for-byte
    t_mixed_503 = FakeTransport(
        entry_b_error=UpstreamError("503 during spring reverify", stage="api_fetch", http_status=503),
    )
    rc_mixed_503 = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2027-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_mixed_503,
        now_dt=dt_campus(2027, 5, 15, 20, 0),
    )
    assert rc_mixed_503 == EXIT_UPSTREAM_ERROR
    _ = capsys.readouterr()
    assert isolated_paths.meta_file.read_bytes() == mixed_meta_bytes

    # Entry B recovers with Spring summer schedule -> hits unit 13
    t_mixed_recover = FakeTransport(
        entry_b_get={
            "jwxt:get-table-layout-campus": _layout_2027,
            "jwxt:get-buildings": t_cold._entry_b_get["jwxt:get-buildings"],
            "jwxt:get-rooms": t_cold._entry_b_get["jwxt:get-rooms"],
        },
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "诚字楼227", "unitList": ["13"], "isIdle": True}]}},
                },
            }
        },
    )
    rc_mixed_ok = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2027-05-15"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_mixed_recover,
        now_dt=dt_campus(2027, 5, 15, 20, 0),
    )
    assert rc_mixed_ok == EXIT_OK
    r_mixed_ok = json.loads(capsys.readouterr().out)
    assert r_mixed_ok["data"]["units"] == [13]
    assert [r["room"] for r in r_mixed_ok["data"]["rooms"]] == ["诚字楼227"]



def test_youyi_seasonal_recheck_503_fallback_and_full_day_parity(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    def _layout_spring_summer(_path: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if (params or {}).get("campusId") == 2:
            return _make_youyi_summer_layout("2027-02-22")
        return _make_changan_layout("2027-02-22")

    # Same-semester Youyi seasonal transition recheck: 503 stays unverified, then recovers
    isolated_paths.sync_state_file.unlink(missing_ok=True)
    spring_2027_labeled_weeks = [
        {"weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28", "semesterName": "2026-20272"},
        {"weekOfSemester": 10, "startDateOfWeek": "2027-04-26", "endDateOfWeek": "2027-05-02", "semesterName": "2026-20272"},
        {"weekOfSemester": 20, "startDateOfWeek": "2027-07-05", "endDateOfWeek": "2027-07-11", "semesterName": "2026-20272"},
    ]
    youyi_spring_winter_meta = make_sample_meta(
        raw_weeks=spring_2027_labeled_weeks,
        start_date="2027-02-22",
        schedule_verified=True,
        youyi_rooms_by_building={"诚字楼": [make_raw_b_room("诚字楼227", seats=80)]},
    )
    assert youyi_spring_winter_meta["campuses"]["youyi"]["schedule"]["changeMonth"] is None
    atomic_write_json(isolated_paths.meta_file, youyi_spring_winter_meta)
    spring_winter_bytes = isolated_paths.meta_file.read_bytes()

    t_season_503 = FakeTransport(
        entry_b_error=UpstreamError("503 during Youyi seasonal recheck", stage="api_fetch", http_status=503),
        entry_a_batch_error=AssertionError("Entry A matrix must not run on after_last_unit short-circuit"),
    )
    rc_s503 = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_season_503,
        now_dt=dt_campus(2027, 5, 1, 20, 0),
    )
    assert rc_s503 == EXIT_OK
    r_s503 = json.loads(capsys.readouterr().out)
    assert r_s503["source"] == "local-schedule"
    assert r_s503["data"]["query_window"]["mode"] == "after_last_unit"
    assert r_s503["data"]["schedule_verified"] is False
    assert r_s503["data"]["metadata_degraded"] is True
    assert any("换季作息复核失败" in w and "未核实" in w for w in r_s503["warnings"])
    assert not any("内置作息表" in w for w in r_s503["warnings"])
    assert isolated_paths.meta_file.read_bytes() == spring_winter_bytes
    st_s503, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_s503.get("youyi_season_checked_date") is None

    # Recovery retries automatically and hits unit 13
    t_season_recover = FakeTransport(
        entry_b_get={"jwxt:get-table-layout-campus": _layout_spring_summer},
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "诚字楼227", "unitList": ["13"], "isIdle": True}]}},
                },
            }
        },
    )
    rc_srec = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:55", "--end-time", "22:00", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_season_recover,
        now_dt=dt_campus(2027, 5, 1, 20, 5),
    )
    assert rc_srec == EXIT_OK
    r_srec = json.loads(capsys.readouterr().out)
    assert r_srec["data"]["units"] == [13]
    assert [r["room"] for r in r_srec["data"]["rooms"]] == ["诚字楼227"]
    st_srec, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_srec.get("youyi_season_checked_date") == "2027-05-01"

    # Same-day empty window after successful seasonal check uses 0 network calls
    t_season_warm = FakeTransport()
    rc_swarm = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "22:30", "--end-time", "23:00", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_season_warm,
        now_dt=dt_campus(2027, 5, 1, 20, 10),
    )
    assert rc_swarm == EXIT_OK
    r_swarm = json.loads(capsys.readouterr().out)
    assert t_season_warm.calls == []
    assert r_swarm["data"]["schedule_verified"] is True
    assert r_swarm["data"]["metadata_degraded"] is False

    # Clock-based Entry B fallback during failed Youyi seasonal recheck, then recovery
    isolated_paths.sync_state_file.unlink(missing_ok=True)
    isolated_paths.rooms_file.unlink(missing_ok=True)
    atomic_write_json(isolated_paths.meta_file, youyi_spring_winter_meta)

    def _b_layout_503(_path: str, _params: dict[str, Any] | None) -> Any:
        raise UpstreamError("503 during seasonal recheck", stage="api_fetch", http_status=503)

    def _make_b_free_list_mock(recorded: list[dict[str, Any]]) -> Any:
        def _post(payload: dict[str, Any]) -> dict[str, Any]:
            recorded.append(payload)
            units = list(payload.get("dateTimeSegmentCmd", {}).get("units") or [])
            if 13 in units:
                return {
                    "roomList": [
                        {
                            "id": 2270,
                            "nameZh": "诚字楼227",
                            "building": {"id": 22, "nameZh": "诚字楼"},
                            "floor": 1,
                            "virtual": False,
                            "seatsForLesson": 80,
                        }
                    ]
                }
            return {"roomList": []}

        return _post

    fb_calls_1: list[dict[str, Any]] = []
    rc_fb1 = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:03", "--end-time", "21:05", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_b_get={"jwxt:get-table-layout-campus": _b_layout_503},
            entry_a_batch={"诚字楼": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
            entry_b_post=_make_b_free_list_mock(fb_calls_1),
        ),
        now_dt=dt_campus(2027, 5, 1, 20, 0),
    )
    assert rc_fb1 == EXIT_OK
    r_fb1 = json.loads(capsys.readouterr().out)
    assert r_fb1["source"] == "jwxt-free-list-fallback"
    assert len(fb_calls_1) == 1
    assert fb_calls_1[0]["dateTimeSegmentCmd"]["units"] == [13]
    assert r_fb1["data"]["confirmed_units"] == [13]
    assert [r["room"] for r in r_fb1["data"]["rooms"]] == ["诚字楼227"]
    assert r_fb1["data"]["schedule_verified"] is False
    assert r_fb1["data"]["metadata_degraded"] is True
    assert any("换季作息复核失败" in w and "未核实" in w for w in r_fb1["warnings"])
    assert any("缓存作息表" in w and "仅对应该缓存换算节次" in w for w in r_fb1["warnings"])
    assert isolated_paths.meta_file.read_bytes() == spring_winter_bytes
    st_fb1, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_fb1.get("youyi_season_checked_date") is None

    # Explicit --units 12 control while B layout still returns 503
    fb_calls_explicit: list[dict[str, Any]] = []
    rc_fb_exp = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--units", "12", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_b_get={"jwxt:get-table-layout-campus": _b_layout_503},
            entry_a_batch={"诚字楼": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
            entry_b_post=_make_b_free_list_mock(fb_calls_explicit),
        ),
        now_dt=dt_campus(2027, 5, 1, 20, 2),
    )
    assert rc_fb_exp == EXIT_OK
    r_fb_exp = json.loads(capsys.readouterr().out)
    assert len(fb_calls_explicit) == 1
    assert fb_calls_explicit[0]["dateTimeSegmentCmd"]["units"] == [12]
    assert r_fb_exp["data"]["confirmed_units"] == [12]
    assert r_fb_exp["data"]["rooms"] == []
    assert not any("按钟点换算" in w for w in r_fb_exp["warnings"])

    # Recovery with summer schedule maps 21:03-21:05 to unit 12
    fb_calls_2: list[dict[str, Any]] = []
    rc_fb2 = run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--start-time", "21:03", "--end-time", "21:05", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(
            entry_b_get={"jwxt:get-table-layout-campus": _layout_spring_summer},
            entry_a_batch={"诚字楼": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
            entry_b_post=_make_b_free_list_mock(fb_calls_2),
        ),
        now_dt=dt_campus(2027, 5, 1, 20, 5),
    )
    assert rc_fb2 == EXIT_OK
    r_fb2 = json.loads(capsys.readouterr().out)
    assert r_fb2["source"] == "jwxt-free-list-fallback"
    assert len(fb_calls_2) == 1
    assert fb_calls_2[0]["dateTimeSegmentCmd"]["units"] == [12]
    assert r_fb2["data"]["confirmed_units"] == [12]
    assert r_fb2["data"]["rooms"] == []
    assert r_fb2["data"]["schedule_verified"] is True
    assert r_fb2["data"]["metadata_degraded"] is False
    assert r_fb2["data"]["coverage"]["zero_match_certainty"] == "confirmed_none"

    # Non-today default full-day matches explicit `--units 1-13` on both Entry A and Entry B fallback
    isolated_paths.sync_state_file.unlink(missing_ok=True)
    isolated_paths.rooms_file.unlink(missing_ok=True)
    atomic_write_json(isolated_paths.meta_file, youyi_spring_winter_meta)

    for mode_label, a_batch_resp in (
        (
            "entry_b_fallback",
            {"诚字楼": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        ),
        (
            "entry_a_normal",
            {
                "诚字楼": {
                    "ok": True,
                    "status": 200,
                    "payload": {
                        "success": True,
                        "code": 200,
                        "data": {"countMap": {"7": [{"classroomName": "诚字楼227", "unitList": [], "isIdle": False}]}},
                    },
                }
            },
        ),
    ):
        results_pair: list[dict[str, Any]] = []
        for extra_args in ([], ["--units", "1-13"]):
            isolated_paths.rooms_file.unlink(missing_ok=True)
            rc_p = run_cli(
                ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--date", "tomorrow", *extra_args],
                paths=isolated_paths,
                transport_factory_override=lambda resp=a_batch_resp: FakeTransport(
                    entry_b_get={"jwxt:get-table-layout-campus": _b_layout_503},
                    entry_a_batch=resp,
                    entry_b_post=lambda _payload: {"roomList": []},
                ),
                now_dt=dt_campus(2027, 5, 1, 10, 0),
            )
            assert rc_p == EXIT_OK, mode_label
            results_pair.append(json.loads(capsys.readouterr().out))

        r_default_day, r_explicit_1_13 = results_pair
        assert r_default_day["data"]["query_window"]["mode"] == "units"
        assert r_explicit_1_13["data"]["query_window"]["mode"] == "units"
        assert r_default_day["warnings"] == r_explicit_1_13["warnings"], mode_label
        assert any("换季作息复核失败" in w for w in r_default_day["warnings"]), mode_label
        assert not any("按钟点换算" in w for w in r_default_day["warnings"]), mode_label
        assert r_default_day["data"]["coverage"]["zero_match_certainty"] == "confirmed_none", mode_label
        assert r_explicit_1_13["data"]["coverage"]["zero_match_certainty"] == "confirmed_none", mode_label

