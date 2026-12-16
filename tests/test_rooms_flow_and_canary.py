"""End-to-end orchestration, degradation, vacation boundary, CLI contract, and canary leak tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import keyring.errors as kr_errors
import pytest

from nwpu_campus.auth import KeyringBackend
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_AMBIGUOUS_TARGET,
    EXIT_AUTH,
    EXIT_INTERNAL_ERROR,
    EXIT_OK,
    EXIT_OUT_OF_SEMESTER,
    EXIT_UPSTREAM_ERROR,
    AuthRequiredError,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths, resolve_paths
from nwpu_campus.store import (
    ROOMS_SCHEMA_VERSION,
    atomic_write_json,
    load_rooms_cache,
    load_sync_state,
    merge_rooms_building_week,
)
from tests.conftest import (
    FakeCredentialBackend,
    FakeTransport,
    dt_campus,
    make_fake_jwt,
    make_raw_b_room,
    make_sample_meta,
)


def test_mixed_freshness_same_day_fallback_vs_cross_day_drop(isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]) -> None:
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={
                "教学西楼D座": [make_raw_b_room("教西D-301", seats=260)],
                "教学西楼B座": [make_raw_b_room("教西B-201", seats=120)],
                "教学西楼A座": [make_raw_b_room("教西A-101", seats=60)],
            }
        ),
    )

    # Seed same-day expired cache for B (08:00 today) and cross-day cache for A (yesterday!)
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼B座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-28T08:00:00+08:00",
            "source": "idle-classroom",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T08:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西B-201", "isIdle": True, "unitList": ["7", "8", "9", "10", "11", "12", "13"]}],
                }
            },
        },
    )
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼A座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-27T20:00:00+08:00",  # Cross-day -> MUST BE DROPPED on refresh failure!
            "source": "idle-classroom",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-27T20:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西A-101", "isIdle": True, "unitList": ["7", "8"]}],
                }
            },
        },
    )

    transport = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            },
            "教学西楼B座": {"ok": False, "status": 504, "error_code": "UPSTREAM_ERROR"},
            "教学西楼A座": {"ok": False, "status": 504, "error_code": "UPSTREAM_ERROR"},
        }
    )

    rc = run_cli(
        ["rooms", "free", "--building", "教西D,教西B,教西A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc == EXIT_OK
    resp = json.loads(capsys.readouterr().out)

    # Top-level from_cache MUST be True (B used cache), fetched_at MUST be oldest (08:00), and NO Entry B mixing!
    assert resp["source"] == "idle-classroom"
    assert resp["from_cache"] is True
    assert resp["fetched_at"] == "2026-11-28T08:00:00+08:00"
    assert resp["data"]["coverage"]["covered_buildings"] == ["教学西楼D座", "教学西楼B座"]
    assert resp["data"]["coverage"]["missing_buildings"] == ["教学西楼A座"]
    # Fresh D301 (2 units) MUST rank ahead of stale B201 (7 units)!
    assert [r["room"] for r in resp["data"]["rooms"]] == ["教西D301", "教西B201"]
    assert resp["data"]["rooms"][0]["stale"] is False
    assert resp["data"]["rooms"][1]["stale"] is True


def test_entry_b_fallback_triggers_only_on_zero_entry_a_and_never_writes_rooms_json(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta(jwxt_available=True))

    transport = FakeTransport(
        entry_a_batch={"教学西楼D座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post={
            "roomList": [
                {
                    "id": 1432,
                    "nameZh": "教西D-301",
                    "code": "D-301",
                    "building": {"id": 133, "nameZh": "教学西楼D座"},
                    "floor": 1,  # dirty!
                    "virtual": False,
                    "seatsForLesson": 260,
                    "seats": 120,
                }
            ]
        },
    )

    rc = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc == EXIT_OK
    resp = json.loads(capsys.readouterr().out)
    assert resp["source"] == "jwxt-free-list-fallback"
    assert resp["data"]["partial_visibility"] is True
    assert resp["data"]["confirmed_units"] == [7, 8]
    room = resp["data"]["rooms"][0]
    assert room["room"] == "教西D301"
    assert room["floor"] == 3
    assert room["seats_for_lesson"] == 260
    assert room["free_until"] is None
    assert room["next_occupied"] is None
    assert room["free_spans"] is None
    assert not isolated_paths.rooms_file.exists()


def test_zero_coverage_auth_failure_takes_precedence_over_upstream_error(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta(jwxt_available=False))

    t_auth = FakeTransport(entry_a_batch_error=AuthRequiredError("token expired", stage="cas_sso"))
    rc_auth = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_auth,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc_auth == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"

    t_up = FakeTransport(entry_a_batch={"教学西楼D座": {"ok": False, "status": 502, "error_code": "UPSTREAM_ERROR"}})
    rc_up = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_up,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc_up == EXIT_UPSTREAM_ERROR
    assert json.loads(capsys.readouterr().out)["error_code"] == "UPSTREAM_ERROR"


def test_out_of_semester_three_reasons_and_vacation_cooldown(isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())
    probe_calls: list[str] = []

    def fake_weeks_probe(_path: str, _params: Any) -> dict[str, Any]:
        probe_calls.append("week")
        return {
            "success": True,
            "code": 200,
            "data": [
                {"weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                {"weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17"},
            ],
        }

    transport = FakeTransport(entry_a_get={"idle-classroom:week/{campus}": fake_weeks_probe})

    # Past date before published weeks: 0 network, no cooldown
    rc1 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-08-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc1 == EXIT_OUT_OF_SEMESTER
    p1 = json.loads(capsys.readouterr().out)
    assert p1["reason"] == "date_before_published_weeks"
    assert probe_calls == []
    st1, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st1["vacation_probe"]["rooms"] == {}

    # Future unpublished date while today <= max_end: date_not_yet_published, no cooldown
    rc2 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-02-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc2 == EXIT_OUT_OF_SEMESTER
    p2 = json.loads(capsys.readouterr().out)
    assert p2["reason"] == "date_not_yet_published"
    assert len(probe_calls) == 1
    st2, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st2["vacation_probe"]["rooms"] == {}

    # Both today and target_date > max_end: outside_published_weeks + 7-day cooldown
    rc3 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-02-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2027, 2, 1, 10, 0),
    )
    assert rc3 == EXIT_OUT_OF_SEMESTER
    p3 = json.loads(capsys.readouterr().out)
    assert p3["reason"] == "outside_published_weeks"
    assert len(probe_calls) == 2

    # Second query during 7-day cooldown does NOT probe again; --fresh bypasses cooldown
    rc4 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-02-02"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2027, 2, 2, 10, 0),
    )
    assert rc4 == EXIT_OUT_OF_SEMESTER
    _ = capsys.readouterr()
    assert len(probe_calls) == 2

    rc5 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2027-02-02", "--fresh"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2027, 2, 2, 10, 0),
    )
    assert rc5 == EXIT_OUT_OF_SEMESTER
    _ = capsys.readouterr()
    assert len(probe_calls) == 3


def test_rooms_detail_occupied_through_last_unit_and_sync_meta_jwxt_degradation(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test rooms sync-meta when jwxt returns UpstreamError (graduate/staff account graceful degradation)
    t_sync = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": {"success": True, "code": 200, "data": ["教学西楼D座"]},
            "idle-classroom:week/{campus}": {
                "success": True,
                "code": 200,
                "data": [{"weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"}],
            },
        },
        entry_b_error=UpstreamError("403 forbidden", stage="cas_sso", final_page_category="access_denied"),
    )
    rc_sync = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_sync,
        now_dt=dt_campus(2026, 11, 28, 9, 0),
    )
    assert rc_sync == EXIT_OK
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["data"]["metadata_degraded"] is True
    assert sync_out["data"]["jwxt_available"] is False

    # Now query rooms detail for a room occupied through unit 13
    t_detail = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [{"classroomName": "教西D-101", "unitList": ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"], "isIdle": True}]
                        }
                    },
                },
            }
        }
    )
    rc_det = run_cli(
        ["rooms", "detail", "--room", "教西D101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_detail,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_det == EXIT_OK
    det = json.loads(capsys.readouterr().out)["data"]
    assert det["room"] == "教西D101"
    assert len(det["occupied_spans"]) == 1
    occ = det["occupied_spans"][0]
    assert occ["start_unit"] == 11
    assert occ["end_unit"] == 13
    assert occ["next_free_span"] is None
    assert "闭馆时间未知" in occ["after_last_unit_note"]
    assert occ["clue_status"] == "catalog_not_indexed"


def test_canary_zero_leak_across_schema_diff_internal_error_debug_status_and_disk(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Automated canary leak check: fake credentials, unknown response key, fake path, raw exception."""
    fake_user = "2099000001"
    fake_pass = "DummyPass!999"
    fake_token = make_fake_jwt(fake_user, 4102444800, "FAKE_SIG")
    fake_xtok = "fake-x-session-tok-777"
    fake_student_path = "print-data/99887766"
    fake_unknown_key = f"student_{fake_user}"

    custom_data = tmp_path / "FAKE_OUT_HOME" / "data"
    custom_cache = tmp_path / "FAKE_IN_HOME" / "cache"
    paths = resolve_paths(
        env={
            "HOME": str(tmp_path),
            "NWPU_CAMPUS_DATA_DIR": str(custom_data),
            "NWPU_CAMPUS_CACHE_DIR": str(custom_cache),
        }
    )
    atomic_write_json(paths.meta_file, make_sample_meta())

    canaries = [
        fake_user,
        fake_pass,
        "FAKE_SIG",
        fake_xtok,
        fake_student_path,
        fake_unknown_key,
        "FAKE_OUT_HOME",
        "FAKE_IN_HOME",
        "idToken=",
        "password=",
    ]

    # Schema parse failure with unknown response key (must count only, never echo)
    t_schema = FakeTransport(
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
                                {
                                    "isIdle": True,
                                    fake_unknown_key: "secret-val",
                                    "another_secret": fake_xtok,
                                }
                            ]
                        }
                    },
                },
            }
        }
    )
    rc1 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28", "--debug"],
        paths=paths,
        transport_factory_override=lambda: t_schema,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc1 == EXIT_UPSTREAM_ERROR
    cap1 = capsys.readouterr()
    err1 = json.loads(cap1.out)
    assert err1["diagnostic"]["stage"] == "schema_parse"
    diff = err1["diagnostic"]["schema_diff"]
    assert diff["missing_keys"] == ["classroomName", "unitList"]
    assert diff["matched_known_keys"] == ["isIdle"]
    assert diff["unexpected_key_count"] == 2

    # Unexpected internal exception containing secrets & paths
    def boom_factory() -> Any:
        raise RuntimeError(
            f"https://uis.nwpu.edu.cn/cas/login?idToken={fake_token}&password={fake_pass}&p={fake_student_path} {custom_data}"
        )

    rc2 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28", "--debug"],
        paths=paths,
        transport_factory_override=boom_factory,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc2 == EXIT_INTERNAL_ERROR
    cap2 = capsys.readouterr()
    err2 = json.loads(cap2.out)
    assert err2["error_code"] == "INTERNAL_ERROR"
    assert err2["diagnostic"]["exception_type"] == "RuntimeError"

    # Offline `nwpu-campus status`
    rc3 = run_cli(
        ["status", "--debug"],
        paths=paths,
        credential_backend=FakeCredentialBackend(initial_token=fake_token),
    )
    assert rc3 == EXIT_OK
    cap3 = capsys.readouterr()
    status_out = json.loads(cap3.out)
    assert status_out["data"]["paths"]["data_dir"] == "<custom-dir>"
    assert status_out["data"]["paths"]["cache_dir"] == "<custom-dir>"
    assert len(status_out["data"]["recent_errors"]) == 2

    all_blobs = [cap1.out, cap1.err, cap2.out, cap2.err, cap3.out, cap3.err]
    for root in (custom_data, custom_cache):
        if root.exists():
            for f in root.rglob("*"):
                if f.is_file():
                    all_blobs.append(f.read_text(encoding="utf-8", errors="replace"))

    combined = "\n".join(all_blobs)
    for canary in canaries:
        assert canary not in combined, f"CANARY LEAKED: {canary}"


def test_partial_day_response_preserves_prior_day_cache_and_never_forges_timestamp(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-301", seats=200)]}
        ),
    )

    # Seed raw v2 rooms.json containing Friday (2026-11-27) + Saturday (2026-11-28) at 08:00
    atomic_write_json(
        isolated_paths.rooms_file,
        {
            "schema_version": ROOMS_SCHEMA_VERSION,
            "campuses": {
                "changan": {
                    "教学西楼D座": {
                        "2026-11-23": {
                            "days": {
                                "2026-11-27": {
                                    "fetched_at": "2026-11-28T08:00:00+08:00",
                                    "source": "idle-classroom",
                                    "rows": [{"classroomName": "教西D-301", "isIdle": True, "unitList": ["1", "2"]}],
                                },
                                "2026-11-28": {
                                    "fetched_at": "2026-11-28T08:00:00+08:00",
                                    "source": "idle-classroom",
                                    "rows": [{"classroomName": "教西D-301", "isIdle": True, "unitList": ["7", "8"]}],
                                },
                            },
                        }
                    }
                }
            },
        },
        compact=True,
    )

    # Entry A returns Friday ("5") valid AND Saturday ("6") with only an unrecognizable empty-name row (0 valid rooms!)
    t_partial = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "5": [{"classroomName": "教西D-301", "unitList": ["1", "2", "3"], "isIdle": True}],
                            "6": [{"classroomName": "   ", "unitList": ["7", "8"], "isIdle": True}],
                        }
                    },
                },
            }
        }
    )

    # 14:00 --fresh on Saturday preserves 08:00 Saturday as stale_fallback
    rc1 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28", "--fresh"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_partial,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc1 == EXIT_OK
    r1 = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in r1["data"]["rooms"]] == ["教西D301"]
    assert r1["data"]["rooms"][0]["stale"] is True
    assert r1["data"]["building_freshness"]["教学西楼D座"]["status"] == "stale_fallback"
    assert r1["data"]["building_freshness"]["教学西楼D座"]["fetched_at"] == "2026-11-28T08:00:00+08:00"
    assert r1["fetched_at"] == "2026-11-28T08:00:00+08:00"
    assert r1["from_cache"] is True

    # Inspect rooms.json on disk: Friday updated to 14:00, Saturday preserved at 08:00!
    disk = load_rooms_cache(isolated_paths)
    assert disk is not None
    days_disk = disk["campuses"]["changan"]["教学西楼D座"]["2026-11-23"]["days"]
    assert days_disk["2026-11-27"]["fetched_at"] == "2026-11-28T14:00:00+08:00"
    assert days_disk["2026-11-28"]["fetched_at"] == "2026-11-28T08:00:00+08:00"

    # 14:01 normal query retries because Saturday stays at 08:00 (>90m TTL)
    t_partial_2 = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"5": [{"classroomName": "教西D-301", "unitList": ["1", "2"], "isIdle": True}]}},
                },
            }
        }
    )
    rc2 = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_partial_2,
        now_dt=dt_campus(2026, 11, 28, 14, 1),
    )
    assert rc2 == EXIT_OK
    r2 = json.loads(capsys.readouterr().out)
    assert len(t_partial_2.calls) == 1
    assert r2["data"]["building_freshness"]["教学西楼D座"]["status"] == "stale_fallback"
    assert r2["fetched_at"] == "2026-11-28T08:00:00+08:00"
    assert [r["room"] for r in r2["data"]["rooms"]] == ["教西D301"]

    # No prior cache + missing Saturday puts B in missing_buildings
    isolated_paths.rooms_file.unlink()
    t_missing_b = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "教西D-301", "unitList": [], "isIdle": False}]}},
                },
            },
            "教学西楼B座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"5": [{"classroomName": "教西B-201", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            },
        }
    )
    rc3 = run_cli(
        ["rooms", "free", "--building", "教西D,教西B", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_missing_b,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc3 == EXIT_OK
    r3 = json.loads(capsys.readouterr().out)
    assert r3["data"]["coverage"]["missing_buildings"] == ["教学西楼B座"]
    assert r3["data"]["coverage"]["zero_match_certainty"] == "no_confirmed_match"



def test_entry_a_schema_parse_triggers_entry_b_fallback_and_preserves_schema_diff_if_b_fails(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta(jwxt_available=True))
    bad_entry_a = {"教学西楼D座": {"ok": True, "status": 200, "payload": {"success": True, "code": 200, "data": {}}}}

    # Entry A missing countMap falls back to healthy Entry B free-list once
    t_fallback = FakeTransport(
        entry_a_batch=bad_entry_a,
        entry_b_post={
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
        },
    )
    rc_ok = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fallback,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc_ok == EXIT_OK
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["source"] == "jwxt-free-list-fallback"
    assert [c[0] for c in t_fallback.calls].count("entry_b_post") == 1

    # Entry A missing countMap + Entry B failure preserves Entry A schema_parse and schema_diff
    t_both_fail = FakeTransport(
        entry_a_batch=bad_entry_a,
        entry_b_error=UpstreamError("503 jwxt unavailable", stage="api_fetch", http_status=503),
    )
    rc_fail = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_both_fail,
        now_dt=dt_campus(2026, 11, 28, 14, 5),
    )
    assert rc_fail == EXIT_UPSTREAM_ERROR
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["diagnostic"]["stage"] == "schema_parse"
    assert out_fail["diagnostic"]["endpoint_template"] == "idle-classroom:classroom"
    assert "countMap" in out_fail["diagnostic"]["schema_diff"]["missing_keys"]

    # Per-building SCHEMA_PARSE dict tries Entry B once, preserving schema_parse + schema_diff if B fails
    b_attempts: list[int] = []
    browser_schema_dict = {
        "教学西楼D座": {
            "ok": False,
            "status": 200,
            "error_code": "SCHEMA_PARSE",
            "exception_type": "JSONDecodeError",
            "schema_diff": {
                "endpoint": "idle-classroom:classroom",
                "missing_keys": ["data"],
                "matched_known_keys": [],
                "unexpected_key_count": 0,
            },
        }
    }

    def _b_fail_once(_payload: dict[str, Any]) -> Any:
        b_attempts.append(1)
        raise UpstreamError("503 jwxt unavailable", stage="api_fetch", http_status=503)

    t_browser_schema = FakeTransport(entry_a_batch=browser_schema_dict, entry_b_post=_b_fail_once)
    rc_b_schema = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_browser_schema,
        now_dt=dt_campus(2026, 11, 28, 14, 10),
    )
    assert rc_b_schema == EXIT_UPSTREAM_ERROR
    assert len(b_attempts) == 1
    out_b_schema = json.loads(capsys.readouterr().out)
    assert out_b_schema["diagnostic"]["stage"] == "schema_parse"
    assert out_b_schema["diagnostic"]["exception_type"] == "JSONDecodeError"
    assert out_b_schema["diagnostic"]["schema_diff"]["missing_keys"] == ["data"]



def test_keyring_locked_hint_preserved_in_rooms_free_and_detail_plus_dict_auth_fallback(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())

    class LockedKeyring:
        def get_password(self, service: str, account: str) -> str | None:
            raise kr_errors.KeyringLocked("locked")

    locked_backend = KeyringBackend(keyring_mod=LockedKeyring())

    # `rooms free` preserves KeyringLocked hint and diagnostic
    rc_free = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=locked_backend,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc_free == EXIT_AUTH
    out_free = json.loads(capsys.readouterr().out)
    assert out_free["error_code"] == "AUTH_REQUIRED"
    assert "解锁" in out_free["hint"] and "无需重新短信登录" in out_free["hint"]
    assert out_free["diagnostic"]["exception_type"] == "KeyringLocked"
    assert out_free["diagnostic"]["stage"] == "auth_load"

    # `rooms detail` preserves KeyringLocked hint and diagnostic
    rc_det = run_cli(
        ["rooms", "detail", "--room", "教西D301", "--date", "2026-11-28"],
        paths=isolated_paths,
        credential_backend=locked_backend,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc_det == EXIT_AUTH
    out_det = json.loads(capsys.readouterr().out)
    assert out_det["error_code"] == "AUTH_REQUIRED"
    assert "解锁" in out_det["hint"] and "无需重新短信登录" in out_det["hint"]
    assert out_det["diagnostic"]["exception_type"] == "KeyringLocked"
    assert out_det["diagnostic"]["stage"] == "auth_load"

    # Per-building AUTH_REQUIRED dict with 0 coverage exits 10 AUTH_REQUIRED
    t_dict_auth = FakeTransport(entry_a_batch={"教学西楼D座": {"ok": False, "status": 401, "error_code": "AUTH_REQUIRED"}})
    rc_dict = run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_dict_auth,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    )
    assert rc_dict == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"


def test_room_detail_partial_coverage_disambiguation(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """`rooms detail` uses catalog + covered rooms for fuzzy disambiguation and never confirms fuzzy names under partial coverage."""
    now = dt_campus(2026, 11, 28, 14, 0)
    two_room_meta = make_sample_meta(
        changan_rooms_by_building={
            "教学东楼B座": [make_raw_b_room("教东B-301", seats=100)],
            "教学西楼D座": [make_raw_b_room("教西D-301", seats=120)],
        }
    )
    two_room_meta["campuses"]["changan"]["buildings"] = ["教学东楼B座", "教学西楼D座"]
    atomic_write_json(isolated_paths.meta_file, two_room_meta)

    east_ok = {
        "ok": True,
        "status": 200,
        "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教东B-301", "unitList": ["7", "8"], "isIdle": True}]}}},
    }
    west_ok = {
        "ok": True,
        "status": 200,
        "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西D-301", "unitList": ["7", "8"], "isIdle": True}]}}},
    }
    east_fail = {"ok": False, "status": 504, "error_code": "UPSTREAM_ERROR"}

    # Both buildings online + fuzzy `301` -> exit 12 AMBIGUOUS_TARGET
    rc_both = run_cli(
        ["rooms", "detail", "--room", "301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_ok, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_both == EXIT_AMBIGUOUS_TARGET
    doc_both = json.loads(capsys.readouterr().out)
    assert doc_both["candidates"] == ["教东B301", "教西D301"]

    # East B fails + fuzzy `301` -> still exit 12 AMBIGUOUS_TARGET via catalog
    if isolated_paths.rooms_file.exists():
        isolated_paths.rooms_file.unlink()
    rc_partial_cat = run_cli(
        ["rooms", "detail", "--room", "301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_fail, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_partial_cat == EXIT_AMBIGUOUS_TARGET
    doc_partial_cat = json.loads(capsys.readouterr().out)
    assert doc_partial_cat["candidates"] == ["教东B301", "教西D301"]

    # Exact full room name still succeeds even when East B fails
    rc_exact = run_cli(
        ["rooms", "detail", "--room", "教西D301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_fail, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_exact == EXIT_OK
    doc_exact = json.loads(capsys.readouterr().out)
    assert doc_exact["data"]["room"] == "教西D301"

    # Complete coverage + unique fuzzy name succeeds
    rc_unique_fuzzy = run_cli(
        ["rooms", "detail", "--room", "D301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_ok, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_unique_fuzzy == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["room"] == "教西D301"

    # Degraded mode + partial coverage + fuzzy name -> exit 20 UPSTREAM_ERROR
    degraded_meta = make_sample_meta(
        changan_rooms_by_building={},
        jwxt_available=False,
        schedule_verified=False,
        jwxt_permission_denied=True,
    )
    degraded_meta["campuses"]["changan"]["buildings"] = ["教学东楼B座", "教学西楼D座"]
    atomic_write_json(isolated_paths.meta_file, degraded_meta)
    if isolated_paths.rooms_file.exists():
        isolated_paths.rooms_file.unlink()
    rc_deg_partial = run_cli(
        ["rooms", "detail", "--room", "301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_fail, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_deg_partial == EXIT_UPSTREAM_ERROR
    doc_deg = json.loads(capsys.readouterr().out)
    assert doc_deg["error_code"] == "UPSTREAM_ERROR"
    assert "模糊名称" in doc_deg["message"]

    # Disabled room in catalog is excluded from fuzzy disambiguation candidates
    disabled_east_meta = json.loads(json.dumps(two_room_meta))
    disabled_east_meta["campuses"]["changan"]["rooms_by_building"]["教学东楼B座"][0]["enabled"] = False
    atomic_write_json(isolated_paths.meta_file, disabled_east_meta)
    if isolated_paths.rooms_file.exists():
        isolated_paths.rooms_file.unlink()
    east_only_302 = {
        "ok": True,
        "status": 200,
        "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教东B-302", "unitList": ["7", "8"], "isIdle": True}]}}},
    }
    rc_disabled = run_cli(
        ["rooms", "detail", "--room", "301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_only_302, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_disabled == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["room"] == "教西D301"

    # Control: when East B301 is enabled (still absent from Entry A -> assembled as status="unknown"),
    # `301` returns exit 12 with both candidates AND both exact full-name queries succeed!
    atomic_write_json(isolated_paths.meta_file, two_room_meta)
    rc_enabled_missing_row = run_cli(
        ["rooms", "detail", "--room", "301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_only_302, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_enabled_missing_row == EXIT_AMBIGUOUS_TARGET
    assert json.loads(capsys.readouterr().out)["candidates"] == ["教东B301", "教西D301"]

    rc_exact_east = run_cli(
        ["rooms", "detail", "--room", "教东B301", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch={"教学东楼B座": east_only_302, "教学西楼D座": west_ok}),
        now_dt=now,
    )
    assert rc_exact_east == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["status"] == "unknown"


def test_west_building_e2e_zones_small_rooms_preferred_floors_and_entry_b_fallback(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    now = dt_campus(2026, 11, 28, 14, 0)
    meta = make_sample_meta(
        jwxt_available=True,
        changan_rooms_by_building={
            "教学西楼B座": [
                make_raw_b_room("教西B2-201", seats=160),
                make_raw_b_room("教西B2-202", seats=10),
                make_raw_b_room("教西B2-301", seats=160),
                make_raw_b_room("教西B1-101", seats=80),
            ],
            "教学西楼A座": [make_raw_b_room("教西A102", seats=10)],
        },
    )
    atomic_write_json(isolated_paths.meta_file, meta)

    # Configure default zone + preferred floor
    assert run_cli(["config", "set", "--campus", "长安", "--buildings", "教西B2", "--preferred-floors", "3"], paths=isolated_paths) == EXIT_OK
    _ = capsys.readouterr()

    t_b = FakeTransport(
        entry_a_batch={
            "教学西楼B座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [
                                {"classroomName": "教西B2-201", "unitList": ["7", "8", "9"], "isIdle": True},
                                {"classroomName": "教西B2-202", "unitList": ["7", "8", "9", "10"], "isIdle": True},
                                {"classroomName": "教西B2-301", "unitList": ["7", "8", "9"], "isIdle": True},
                                {"classroomName": "教西B1-101", "unitList": ["7", "8", "9", "10", "11"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )

    rc_pref = run_cli(
        ["rooms", "free", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_b,
        now_dt=now,
    )
    assert rc_pref == EXIT_OK
    out_pref = json.loads(capsys.readouterr().out)
    assert out_pref["data"]["coverage"]["zone_filters"] == {"教学西楼B座": ["B2"]}
    assert out_pref["data"]["coverage"]["small_rooms_excluded_count"] == 1
    assert [r["room"] for r in out_pref["data"]["rooms"]] == ["教西B2-301", "教西B2-201"]
    assert [(g["zone"], g["floor"], g["count"]) for g in out_pref["data"]["floor_summary"]] == [
        ("B2", 2, 1),
        ("B2", 3, 1),
    ]

    # `rooms detail` never hides 10-seat Q&A rooms and attaches zone/wing
    rc_det = run_cli(
        ["rooms", "detail", "--room", "教西B2-202", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_b,
        now_dt=now,
    )
    assert rc_det == EXIT_OK
    det_data = json.loads(capsys.readouterr().out)["data"]
    assert det_data["room"] == "教西B2-202"
    assert det_data["seats_for_lesson"] == 10
    assert det_data["zone"] == "B2"
    assert det_data["wing"] == "main"

    # Only small room free -> 0 matches + --include-small hint; --include-small reveals it
    t_a = FakeTransport(
        entry_a_batch={
            "教学西楼A座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "教西A102", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            }
        }
    )
    rc_a0 = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a,
        now_dt=now,
    )
    assert rc_a0 == EXIT_OK
    out_a0 = json.loads(capsys.readouterr().out)
    assert out_a0["data"]["total_matched"] == 0
    assert out_a0["data"]["coverage"]["small_rooms_excluded_count"] == 1
    assert out_a0["data"]["coverage"]["zero_match_certainty"] == "confirmed_none"
    assert any("--include-small" in w for w in out_a0["warnings"])

    rc_a1 = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--date", "2026-11-28", "--include-small"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a,
        now_dt=now,
    )
    assert rc_a1 == EXIT_OK
    out_a1 = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in out_a1["data"]["rooms"]] == ["教西A102"]

    # Entry B fallback respects small-room filter, wing priority, preferred_floors, and floor_summary
    isolated_paths.rooms_file.unlink()
    t_fb = FakeTransport(
        entry_a_batch={"教学西楼B座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post={
            "roomList": [
                {"id": 1, "nameZh": "教西B1-101", "building": {"id": 131, "nameZh": "教学西楼B座"}, "virtual": False, "seatsForLesson": 80},
                {"id": 2, "nameZh": "教西B2-201", "building": {"id": 131, "nameZh": "教学西楼B座"}, "virtual": False, "seatsForLesson": 160},
                {"id": 3, "nameZh": "教西B2-202", "building": {"id": 131, "nameZh": "教学西楼B座"}, "virtual": False, "seatsForLesson": 10},
                {"id": 4, "nameZh": "教西B2-301", "building": {"id": 131, "nameZh": "教学西楼B座"}, "virtual": False, "seatsForLesson": 160},
            ]
        },
    )
    rc_fb = run_cli(
        ["rooms", "free", "--building", "教西B", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fb,
        now_dt=now,
    )
    assert rc_fb == EXIT_OK
    out_fb = json.loads(capsys.readouterr().out)
    assert out_fb["source"] == "jwxt-free-list-fallback"
    assert out_fb["data"]["coverage"]["small_rooms_excluded_count"] == 1
    assert [r["room"] for r in out_fb["data"]["rooms"]] == ["教西B2-301", "教西B2-201", "教西B1-101"]
    assert [(g["zone"], g["floor"]) for g in out_fb["data"]["floor_summary"]] == [("B2", 2), ("B2", 3), ("B1", 1)]


def test_cross_source_zone_and_floor_plus_unzoned_rooms(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Symmetric zone+floor merge across Entry A, meta.json, and Entry B fallback; unzoned rooms never labeled side."""
    now = dt_campus(2026, 11, 28, 14, 0)
    matrix_payload = {
        "教学西楼B座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        "6": [
                            {"classroomName": "教西B2-301", "unitList": ["7", "8"], "isIdle": True},
                        ]
                    }
                },
            },
        }
    }

    # Entry A paired with both unhyphenated and hyphenated archive names
    for archive_name in ("教西B2301", "教西B2-301"):
        meta = make_sample_meta(
            jwxt_available=True,
            changan_rooms_by_building={"教学西楼B座": [make_raw_b_room(archive_name, seats=160)]},
        )
        atomic_write_json(isolated_paths.meta_file, meta)
        if isolated_paths.rooms_file.exists():
            isolated_paths.rooms_file.unlink()

        for extra_args in ([], ["--floor", "3"]):
            rc = run_cli(
                ["rooms", "free", "--building", "教西B2", "--units", "7-8", "--date", "2026-11-28", *extra_args],
                paths=isolated_paths,
                transport_factory_override=lambda: FakeTransport(entry_a_batch=matrix_payload),
                now_dt=now,
            )
            assert rc == EXIT_OK
            out = json.loads(capsys.readouterr().out)
            assert out["data"]["total_matched"] == 1
            rm = out["data"]["rooms"][0]
            assert rm["room"] == "教西B2-301"
            assert rm["zone"] == "B2"
            assert rm["wing"] == "main"
            assert rm["floor"] == 3
            assert [(g["zone"], g["floor"]) for g in out["data"]["floor_summary"]] == [("B2", 3)]

    # Entry B fallback reverse pairing (unhyphenated free-list + hyphenated meta)
    isolated_paths.rooms_file.unlink()
    t_fb_zone = FakeTransport(
        entry_a_batch={"教学西楼B座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post={
            "roomList": [
                {"id": 10, "nameZh": "教西B2301", "building": {"id": 131, "nameZh": "教学西楼B座"}, "virtual": False, "seatsForLesson": 160}
            ]
        },
    )
    rc_fb = run_cli(
        ["rooms", "free", "--building", "教西B2", "--floor", "3", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fb_zone,
        now_dt=now,
    )
    assert rc_fb == EXIT_OK
    out_fb = json.loads(capsys.readouterr().out)
    assert out_fb["source"] == "jwxt-free-list-fallback"
    assert out_fb["data"]["total_matched"] == 1
    assert out_fb["data"]["rooms"][0]["room"] == "教西B2-301"
    assert out_fb["data"]["rooms"][0]["zone"] == "B2"
    assert out_fb["data"]["rooms"][0]["wing"] == "main"
    assert out_fb["data"]["rooms"][0]["floor"] == 3

    # Unzoned eligible room has wing=None; non-study venue excluded from `free` but inspectable via `detail`
    unzoned_meta = make_sample_meta(
        jwxt_available=True,
        changan_rooms_by_building={
            "教学西楼B座": [
                make_raw_b_room("教西B2-301", seats=160),
                make_raw_b_room("教西B1-101", seats=80),
                make_raw_b_room("教西B501+503", seats=35),
                make_raw_b_room("教西B负一楼安全教育体验馆", seats=100, experiment=True),
            ]
        },
    )
    atomic_write_json(isolated_paths.meta_file, unzoned_meta)
    t_unzoned = FakeTransport(
        entry_a_batch={
            "教学西楼B座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [
                                {"classroomName": "教西B2-301", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教西B1-101", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教西B501+503", "unitList": ["7", "8", "9", "10"], "isIdle": True},
                                {"classroomName": "教西B负一楼安全教育体验馆", "unitList": ["7", "8", "9", "10"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )
    rc_unz = run_cli(
        ["rooms", "free", "--building", "教西B", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_unzoned,
        now_dt=now,
    )
    assert rc_unz == EXIT_OK
    out_unz = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in out_unz["data"]["rooms"]] == [
        "教西B2-301",
        "教西B1-101",
        "教西B501+503",
    ]
    by_name = {r["room"]: r for r in out_unz["data"]["rooms"]}
    assert by_name["教西B2-301"]["wing"] == "main"
    assert by_name["教西B1-101"]["wing"] == "side"
    assert "wing" not in by_name["教西B501+503"]

    rc_exp_det = run_cli(
        ["rooms", "detail", "--room", "教西B负一楼安全教育体验馆", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=now,
    )
    assert rc_exp_det == EXIT_OK
    exp_det = json.loads(capsys.readouterr().out)["data"]
    assert exp_det["non_study"] is True
    assert exp_det["non_study_reason"] == "体验/展馆"
    assert "wing" not in exp_det


def test_min_seats_and_small_room_hint_consistency(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--min-seats 50` must not emit misleading --include-small count/warning on Entry A or Entry B fallback."""
    now = dt_campus(2026, 11, 28, 14, 0)
    meta = make_sample_meta(
        jwxt_available=True,
        changan_rooms_by_building={"教学西楼A座": [make_raw_b_room("教西A102", seats=8)]},
    )
    atomic_write_json(isolated_paths.meta_file, meta)

    # Entry A path
    t_a = FakeTransport(
        entry_a_batch={
            "教学西楼A座": {
                "ok": True,
                "status": 200,
                "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西A102", "unitList": ["7", "8"], "isIdle": True}]}}},
            }
        }
    )
    rc_a_50 = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--min-seats", "50", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a,
        now_dt=now,
    )
    assert rc_a_50 == EXIT_OK
    out_a_50 = json.loads(capsys.readouterr().out)
    assert out_a_50["data"]["total_matched"] == 0
    assert out_a_50["data"]["coverage"]["small_rooms_excluded_count"] == 0
    assert not any("--include-small" in w for w in out_a_50["warnings"])

    # Without --min-seats: accurately hints --include-small and adding it returns the 8-seat room
    rc_a_none = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a,
        now_dt=now,
    )
    assert rc_a_none == EXIT_OK
    out_a_none = json.loads(capsys.readouterr().out)
    assert out_a_none["data"]["coverage"]["small_rooms_excluded_count"] == 1
    assert any("--include-small" in w for w in out_a_none["warnings"])

    rc_a_inc = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--include-small", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a,
        now_dt=now,
    )
    assert rc_a_inc == EXIT_OK
    assert [r["room"] for r in json.loads(capsys.readouterr().out)["data"]["rooms"]] == ["教西A102"]

    # Occupied small room -> count == 0, no misleading warning
    isolated_paths.rooms_file.unlink()
    t_a_occ = FakeTransport(
        entry_a_batch={
            "教学西楼A座": {
                "ok": True,
                "status": 200,
                "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西A102", "unitList": ["1", "2"], "isIdle": True}]}}},
            }
        }
    )
    rc_a_occ = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_a_occ,
        now_dt=now,
    )
    assert rc_a_occ == EXIT_OK
    out_a_occ = json.loads(capsys.readouterr().out)
    assert out_a_occ["data"]["coverage"]["small_rooms_excluded_count"] == 0
    assert not any("--include-small" in w for w in out_a_occ["warnings"])

    # Entry B fallback path
    isolated_paths.rooms_file.unlink()
    t_fb = FakeTransport(
        entry_a_batch={"教学西楼A座": {"ok": False, "status": 503, "error_code": "UPSTREAM_ERROR"}},
        entry_b_post={
            "roomList": [
                {"id": 1, "nameZh": "教西A102", "building": {"id": 130, "nameZh": "教学西楼A座"}, "virtual": False, "seatsForLesson": 8}
            ]
        },
    )
    rc_fb_50 = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--min-seats", "50", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fb,
        now_dt=now,
    )
    assert rc_fb_50 == EXIT_OK
    out_fb_50 = json.loads(capsys.readouterr().out)
    assert out_fb_50["source"] == "jwxt-free-list-fallback"
    assert out_fb_50["data"]["coverage"]["small_rooms_excluded_count"] == 0
    assert not any("--include-small" in w for w in out_fb_50["warnings"])

    rc_fb_none = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fb,
        now_dt=now,
    )
    assert rc_fb_none == EXIT_OK
    out_fb_none = json.loads(capsys.readouterr().out)
    assert out_fb_none["data"]["coverage"]["small_rooms_excluded_count"] == 1
    assert any("--include-small" in w for w in out_fb_none["warnings"])

    rc_fb_inc = run_cli(
        ["rooms", "free", "--building", "教西A", "--units", "7-8", "--include-small", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_fb,
        now_dt=now,
    )
    assert rc_fb_inc == EXIT_OK
    out_fb_inc = json.loads(capsys.readouterr().out)
    assert out_fb_inc["source"] == "jwxt-free-list-fallback"
    assert [r["room"] for r in out_fb_inc["data"]["rooms"]] == ["教西A102"]


def test_cli_broken_pipe_repeated_building_date_aliases_and_dedup_sync_meta(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI hardening: BrokenPipe never pollutes recent_errors; repeated --building/--buildings merge;
    Chinese date aliases work; `rooms sync-meta` reports deduplicated physical room_count via L3."""
    import sys
    from datetime import date as _date
    from nwpu_campus.campus import parse_target_date
    from tests.conftest import make_changan_layout, make_youyi_summer_layout

    # BrokenPipeError on stdout exits 0 silently without recording recent_errors
    class _BrokenStdout:
        def write(self, _s: str) -> int:
            raise BrokenPipeError("broken pipe")

        def flush(self) -> None:
            pass

    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", _BrokenStdout())
        rc_bp = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_bp == EXIT_OK
    state_after_bp, _ = load_sync_state(isolated_paths, allow_write=False)
    assert state_after_bp["recent_errors"] == []

    # Chinese + English date aliases
    base_day = _date(2026, 11, 27)
    assert parse_target_date("今天", today=base_day) == _date(2026, 11, 27)
    assert parse_target_date("明天", today=base_day) == _date(2026, 11, 28)
    assert parse_target_date("后天", today=base_day) == _date(2026, 11, 29)
    assert parse_target_date("after_tomorrow", today=base_day) == _date(2026, 11, 29)

    # Repeated `--buildings` merges targets and `""` clears
    rc_cfg = run_cli(
        ["config", "set", "--campus", "长安", "--buildings", "教西B2", "--buildings", "教西D"],
        paths=isolated_paths,
    )
    assert rc_cfg == EXIT_OK
    out_cfg = json.loads(capsys.readouterr().out)
    assert out_cfg["data"]["default_buildings"] == ["教学西楼B座:B2", "教学西楼D座"]

    rc_clr = run_cli(["config", "set", "--buildings", ""], paths=isolated_paths)
    assert rc_clr == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["default_buildings"] == []

    # Repeated `--building` + Chinese `--date 明天` merges both buildings
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={
                "教学西楼D座": [make_raw_b_room("教西D-101", seats=120)],
                "教学西楼A座": [make_raw_b_room("教西A-101", seats=80)],
            }
        ),
    )
    t_multi = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西D-101", "unitList": ["7", "8"], "isIdle": True}]}}},
            },
            "教学西楼A座": {
                "ok": True,
                "status": 200,
                "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西A-101", "unitList": ["7", "8"], "isIdle": True}]}}},
            },
        }
    )
    rc_multi = run_cli(
        ["rooms", "free", "--building", "教西D", "--building", "教西A", "--date", "明天", "--units", "7-8"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_multi,
        now_dt=dt_campus(2026, 11, 27, 10, 0),
    )
    assert rc_multi == EXIT_OK
    out_multi = json.loads(capsys.readouterr().out)
    assert out_multi["data"]["date"] == "2026-11-28"
    assert out_multi["data"]["coverage"]["requested_buildings"] == ["教学西楼D座", "教学西楼A座"]
    assert {r["room"] for r in out_multi["data"]["rooms"]} == {"教西D101", "教西A101"}

    # `rooms sync-meta` reports deduplicated physical room_count
    weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        ],
    }
    t_sync = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda p, _pr: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学西楼B座"],
            },
            "idle-classroom:week/{campus}": weeks_payload,
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": lambda _p, pr: (
                make_youyi_summer_layout("2026-08-31") if (pr or {}).get("campusId") == 2 else make_changan_layout("2026-08-31")
            ),
            "jwxt:get-buildings": lambda _p, pr: (
                [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 131, "nameZh": "教学西楼B座"}]
            ),
            "jwxt:get-rooms": lambda _p, pr: (
                [{"id": 9, "nameZh": "诚字楼101", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]
                if (pr or {}).get("buildingId") == 125
                else [
                    {"id": 2079, "nameZh": "教西B1-503", "code": "教西B1-503", "seatsForLesson": 35, "enabled": True, "virtual": False, "experiment": False},
                    {"id": 1454, "nameZh": "教西B1-503", "code": "教西B1-503原506", "seatsForLesson": 50, "enabled": True, "virtual": False, "experiment": False},
                ]
            ),
        },
    )
    rc_sync = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_sync,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_sync == EXIT_OK
    out_sync = json.loads(capsys.readouterr().out)
    assert out_sync["data"]["campuses"]["changan"]["room_count"] == 1
    assert out_sync["data"]["campuses"]["youyi"]["room_count"] == 1


def test_date_building_fetcher_always_closes_acquired_transport(isolated_paths: AppPaths) -> None:
    """`_DateBuildingFetcher.run()` owns transport cleanup on every exit path."""
    from datetime import date

    from nwpu_campus.campus import QueryWindow
    from nwpu_campus.rooms import _DateBuildingFetcher
    from nwpu_campus.store import DEFAULT_CONFIG
    from tests.conftest import make_changan_layout, make_youyi_summer_layout

    class TrackingTransport(FakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.enter_count = 0
            self.exit_count = 0

        def __enter__(self) -> TrackingTransport:
            self.enter_count += 1
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            self.exit_count += 1

    sc_window = QueryWindow(
        mode="after_last_unit",
        target_units=[],
        lookahead_units=[],
        is_explicit_noon=False,
        short_circuit=True,
        metadata={"mode": "after_last_unit"},
        warnings=["当日教学节次已结束"],
    )
    target_date = date(2026, 11, 28)
    now_dt = dt_campus(2026, 11, 28, 14, 0)
    sample_meta = make_sample_meta(
        changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-101", seats=120)]}
    )

    # Local short-circuit never acquires transport
    t_local = TrackingTransport()
    calls_local = 0

    def factory_local() -> TrackingTransport:
        nonlocal calls_local
        calls_local += 1
        return t_local

    res_local = _DateBuildingFetcher(
        paths=isolated_paths,
        campus_key="changan",
        target_buildings=["教学西楼D座"],
        target_date=target_date,
        meta=sample_meta,
        config=DEFAULT_CONFIG,
        fresh=False,
        now_dt=now_dt,
        transport_factory=factory_local,
        window_resolver=lambda _m: sc_window,
    ).run()
    assert res_local.short_circuit_window is sc_window
    assert calls_local == 0
    assert t_local.enter_count == 0
    assert t_local.exit_count == 0

    # Normal fetch closes acquired transport once
    t_normal = TrackingTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "payload": {
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "教西D-101", "isIdle": True, "unitList": ["7", "8"]}]}},
                },
            }
        }
    )
    calls_normal = 0

    def factory_normal() -> TrackingTransport:
        nonlocal calls_normal
        calls_normal += 1
        return t_normal

    res_normal = _DateBuildingFetcher(
        paths=isolated_paths,
        campus_key="changan",
        target_buildings=["教学西楼D座"],
        target_date=target_date,
        meta=sample_meta,
        config=DEFAULT_CONFIG,
        fresh=False,
        now_dt=now_dt,
        transport_factory=factory_normal,
    ).run()
    assert "教学西楼D座" in res_normal.building_day_rows
    assert calls_normal == 1
    assert t_normal.enter_count == 1
    assert t_normal.exit_count == 1

    # Short-circuit after cold-start metadata sync closes transport once
    weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-31", "endDateOfWeek": "2026-09-06"},
            {"semesterName": "2026-20271", "weekOfSemester": 13, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        ],
    }
    t_sc = TrackingTransport(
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
    )
    calls_sc = 0

    def factory_sc() -> TrackingTransport:
        nonlocal calls_sc
        calls_sc += 1
        return t_sc

    res_sc = _DateBuildingFetcher(
        paths=isolated_paths,
        campus_key="changan",
        target_buildings=["教学西楼D座"],
        target_date=target_date,
        meta=None,
        config=DEFAULT_CONFIG,
        fresh=False,
        now_dt=now_dt,
        transport_factory=factory_sc,
        window_resolver=lambda _m: sc_window,
    ).run()
    assert res_sc.short_circuit_window is sc_window
    assert res_sc.building_day_rows == {}
    assert calls_sc == 1
    assert t_sc.enter_count == 1
    assert t_sc.exit_count == 1

    # Mid-run UpstreamError closes transport once and propagates
    def fail_entry_a(_path: str, _params: Any) -> Any:
        raise UpstreamError("boom", stage="api_fetch", endpoint_template="idle-classroom:building/{campus}")

    t_err = TrackingTransport(entry_a_get={"idle-classroom:building/{campus}": fail_entry_a})
    calls_err = 0

    def factory_err() -> TrackingTransport:
        nonlocal calls_err
        calls_err += 1
        return t_err

    with pytest.raises(UpstreamError, match="boom"):
        _DateBuildingFetcher(
            paths=isolated_paths,
            campus_key="changan",
            target_buildings=["教学西楼D座"],
            target_date=target_date,
            meta=None,
            config=DEFAULT_CONFIG,
            fresh=False,
            now_dt=now_dt,
            transport_factory=factory_err,
        ).run()
    assert calls_err == 1
    assert t_err.enter_count == 1
    assert t_err.exit_count == 1

