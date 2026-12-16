"""Architectural & regression tests for the 3-layer raw/clean/compute data pipeline."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

import nwpu_campus.campus as campus_mod
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import EXIT_AMBIGUOUS_TARGET, EXIT_INVALID_ARGS, EXIT_OK, UpstreamError
from nwpu_campus.paths import AppPaths
from nwpu_campus.rooms_clean import clean_entry_b_fallback_rooms, clean_meta_campus, fuse_room_records
from nwpu_campus.store import (
    FORBIDDEN_DERIVED_ENTRY_A_ROW_KEYS,
    FORBIDDEN_DERIVED_ROOM_KEYS,
    FORBIDDEN_DERIVED_WEEK_KEYS,
    SCHEMA_VERSION,
    atomic_write_json,
    load_meta,
    load_rooms_cache,
    save_meta,
    validate_raw_meta,
)
from tests.conftest import (
    FakeCredentialBackend,
    FakeTransport,
    collect_all_dict_keys,
    dt_campus,
    make_changan_layout,
    make_raw_b_room,
    make_sample_meta,
    make_youyi_summer_layout,
)

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "nwpu_campus"


_PKG_MODULES = frozenset(p.stem for p in SRC_DIR.glob("*.py") if p.stem != "__init__")


def _imported_nwpu_modules(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    mod = node.module.split(".")[0]
                    if mod in _PKG_MODULES:
                        found.add(mod)
                else:
                    for alias in node.names:
                        if alias.name in _PKG_MODULES:
                            found.add(alias.name)
            elif node.module == "nwpu_campus":
                for alias in node.names:
                    if alias.name in _PKG_MODULES:
                        found.add(alias.name)
            elif node.module and node.module.startswith("nwpu_campus."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("nwpu_campus."):
                    found.add(alias.name.split(".")[1])
    return found


def _called_func_names(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
    return names


def _string_constants(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    vals: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            vals.add(node.value)
    return vals


def test_strict_one_way_layer_dependencies_via_ast() -> None:
    """Enforce unidirectional module dependency boundaries."""
    # L0 / Infra zero-I/O & pure-HTTP leaves
    assert _imported_nwpu_modules(SRC_DIR / "errors.py") == set()
    assert _imported_nwpu_modules(SRC_DIR / "paths.py") <= {"errors"}
    assert _imported_nwpu_modules(SRC_DIR / "axxt.py") <= {"errors"}
    assert _imported_nwpu_modules(SRC_DIR / "sites.py") <= {"errors"}

    # L1 campus.py: zero storage, zero cleaning, zero compute, zero I/O modules
    assert _imported_nwpu_modules(SRC_DIR / "campus.py") <= {"errors"}

    # L2 store.py: zero domain rules or cleaning/compute imports
    assert _imported_nwpu_modules(SRC_DIR / "store.py") <= {"errors", "paths"}

    # Infra auth & browser layers: strictly acyclic DAG matching docs/architecture.md
    assert _imported_nwpu_modules(SRC_DIR / "auth.py") <= {"errors", "paths", "store", "axxt"}
    assert _imported_nwpu_modules(SRC_DIR / "browser.py") <= {"errors", "paths", "store", "auth", "sites"}

    # L3/L4 pure clean & compute modules: zero I/O, zero store/browser imports
    assert _imported_nwpu_modules(SRC_DIR / "rooms_clean.py") <= {"errors", "campus"}
    assert _imported_nwpu_modules(SRC_DIR / "bus_core.py") <= {"errors", "campus"}
    assert _imported_nwpu_modules(SRC_DIR / "courses_core.py") <= {"errors", "campus"}
    assert _imported_nwpu_modules(SRC_DIR / "catalog_core.py") <= {"errors", "campus", "courses_core"}

    # L4 rooms_compute.py: consumes ONLY clean domain objects; never calls room-name normalization or touches raw wire keys
    assert _imported_nwpu_modules(SRC_DIR / "rooms_compute.py") <= {"errors", "campus", "rooms_clean"}
    compute_calls = _called_func_names(SRC_DIR / "rooms_compute.py")
    assert not (compute_calls & {"parse_room_name", "normalize_room_name", "resolve_symmetric_room_identity"})
    compute_strs = _string_constants(SRC_DIR / "rooms_compute.py")
    assert not (compute_strs & {"classroomName", "nameZh", "countMap", "roomList", "seatsForLesson"})

    # L5 orchestrators stay decoupled across sibling domain modules
    assert "courses" not in _imported_nwpu_modules(SRC_DIR / "catalog.py")
    assert "catalog" not in _imported_nwpu_modules(SRC_DIR / "courses.py")

    # L5 orchestrators & CLI never directly read raw upstream wire keys or raw search query param names
    search_request_param_keys = {
        "courseNameZhLike",
        "courseCodeLike",
        "codeLike",
        "teacherNameLike",
        "campusAssoc",
        "buildingAssoc",
        "queryPage__",
    }
    search_response_wire_keys = {
        "_page_",
        "scheduleText",
        "dateTimePlaceText",
        "teacherAssignmentList",
        "teacherAssignmentString",
        "teacherAssignmentStr",
        "openDepartment",
        "courseType",
        "examMode",
        "teachLang",
        "stdCount",
        "limitCount",
        "requiredPeriodInfo",
    }
    rooms_strs = _string_constants(SRC_DIR / "rooms.py")
    assert not (
        rooms_strs
        & (
            {"classroomName", "unitList", "isIdle", "nameZh", "seatsForLesson", "countMap", "roomList"}
            | search_response_wire_keys
        )
    )
    bus_strs = _string_constants(SRC_DIR / "bus.py")
    assert not (bus_strs & {"Objid", "filteredBusRoutes", "TQYYXZTS", "fcsj", "yyrs", "kyyrs", "sfkyy", "tsxx", "yyjzxx"})
    courses_strs = _string_constants(SRC_DIR / "courses.py")
    assert not (
        courses_strs
        & (
            {"studentTableVm", "activities", "courseName", "weekIndexes", "nameZh", "course_begin", "week_list"}
            | search_request_param_keys
            | search_response_wire_keys
        )
    )
    catalog_strs = _string_constants(SRC_DIR / "catalog.py")
    assert not (
        catalog_strs
        & (
            {"studentTableVm", "activities", "courseName", "weekIndexes", "nameZh", "course_begin", "week_list"}
            | search_request_param_keys
            | search_response_wire_keys
        )
    )
    cli_strs = _string_constants(SRC_DIR / "cli.py")
    assert not (
        cli_strs
        & (
            {
                "rooms_by_building",
                "classroomName",
                "unitList",
                "isIdle",
                "nameZh",
                "seatsForLesson",
                "countMap",
                "roomList",
                "filteredBusRoutes",
                "studentTableVm",
            }
            | search_request_param_keys
            | search_response_wire_keys
        )
    )


def test_stdlib_only_modules_no_zoneinfo_and_no_bare_print() -> None:
    """Enforce zero third-party deps on reusable pure/infra modules, UTC+8 without zoneinfo, and zero bare print() in src."""
    import sys

    stdlib = sys.stdlib_module_names
    pure_stdlib_modules = {
        "errors",
        "paths",
        "axxt",
        "sites",
        "campus",
        "store",
        "rooms_clean",
        "rooms_compute",
        "bus_core",
        "courses_core",
        "catalog_core",
    }
    third_party_violations: list[str] = []
    zoneinfo_violations: list[str] = []
    print_violations: list[str] = []

    for py_path in sorted(SRC_DIR.glob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top == "zoneinfo":
                        zoneinfo_violations.append(f"{py_path.name}:{node.lineno}")
                    if py_path.stem in pure_stdlib_modules and top not in stdlib and top != "nwpu_campus":
                        third_party_violations.append(f"{py_path.name}:{node.lineno}->{top}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                if top == "zoneinfo":
                    zoneinfo_violations.append(f"{py_path.name}:{node.lineno}")
                if py_path.stem in pure_stdlib_modules and top not in stdlib and top != "nwpu_campus":
                    third_party_violations.append(f"{py_path.name}:{node.lineno}->{top}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                print_violations.append(f"{py_path.name}:{node.lineno}")

    assert not third_party_violations, f"pure-stdlib modules must not import third-party deps: {third_party_violations}"
    assert not zoneinfo_violations, f"use fixed UTC+8 timezone instead of zoneinfo (Windows tzdata): {zoneinfo_violations}"
    assert not print_violations, f"bare print() risks polluting stdout JSON contract: {print_violations}"


def test_disk_caches_contain_zero_derived_fields_and_enforce_write_read_validator(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    weeks_payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        ],
    }
    transport = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda p, _pr: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学东楼A座"],
            },
            "idle-classroom:week/{campus}": weeks_payload,
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": lambda _p, pr: (
                make_youyi_summer_layout("2026-08-31") if (pr or {}).get("campusId") == 2 else make_changan_layout("2026-08-31")
            ),
            "jwxt:get-buildings": lambda _p, pr: (
                [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 560, "nameZh": "教学东楼A座"}]
            ),
            "jwxt:get-rooms": lambda _p, pr: (
                [{"id": 1, "nameZh": "诚子楼404", "code": "404", "floor": 1, "seatsForLesson": 15, "enabled": True, "virtual": False, "experiment": False}]
                if (pr or {}).get("buildingId") == 125
                else [
                    {"id": 2, "nameZh": "教学东楼A110（报告厅）", "floor": 1, "seatsForLesson": 120, "enabled": True, "virtual": False, "experiment": False},
                    {"id": 3, "nameZh": "教东JA106", "floor": 1, "seatsForLesson": 156, "enabled": True, "virtual": False, "experiment": False},
                ]
            ),
        },
        entry_a_batch={
            "教学东楼A座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [
                                {"classroomName": "教学东楼A110（报告厅）", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教东JA106", "unitList": ["7", "8"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        },
    )

    rc = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教东A", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in out["data"]["rooms"]] == ["教东JA106"]

    # meta.json is human-readable (indent=2) with zero derived keys
    meta_text = isolated_paths.meta_file.read_text(encoding="utf-8")
    assert meta_text.count("\n") > 10
    meta_disk = json.loads(meta_text)
    meta_keys = collect_all_dict_keys(meta_disk)
    assert not (meta_keys & (FORBIDDEN_DERIVED_ROOM_KEYS | FORBIDDEN_DERIVED_WEEK_KEYS | {"size_hint", "jwxt_available", "metadata_degraded", "rooms"}))
    assert validate_raw_meta(meta_disk) is True

    # rooms.json is compact (single line) with zero derived keys
    rooms_text = isolated_paths.rooms_file.read_text(encoding="utf-8")
    assert rooms_text.count("\n") == 1
    rooms_disk = json.loads(rooms_text)
    day_rows = rooms_disk["campuses"]["changan"]["教学东楼A座"]["2026-11-23"]["days"]["2026-11-28"]["rows"]
    row_keys = collect_all_dict_keys(day_rows)
    assert row_keys == {"classroomName", "isIdle", "unitList"}
    assert not (row_keys & FORBIDDEN_DERIVED_ENTRY_A_ROW_KEYS)

    # Write validator rejects derived fields
    bad_meta = json.loads(meta_text)
    bad_meta["campuses"]["changan"]["rooms_by_building"]["教学东楼A座"][0]["display_name"] = "教东A110"
    with pytest.raises(ValueError):
        save_meta(isolated_paths, bad_meta)

    # Degraded campus state is valid
    degraded_meta = make_sample_meta(jwxt_available=False, jwxt_permission_denied=True)
    assert validate_raw_meta(degraded_meta) is True
    save_meta(isolated_paths, degraded_meta)
    assert load_meta(isolated_paths) == degraded_meta


def test_hot_rule_change_takes_effect_immediately_on_cached_raw_data_with_zero_network(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changing naming or non-study rules immediately updates output on EXISTING cached raw files with 0 network calls."""
    now = dt_campus(2026, 11, 28, 14, 0)
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={
                "教学西楼D座": [
                    make_raw_b_room("教西D-101（未来特例）", seats=120),
                    make_raw_b_room("教西D-102", seats=120),
                ]
            }
        ),
    )

    # Initial fetch populates raw v2 rooms.json
    t_seed = FakeTransport(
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
                                {"classroomName": "教西D-101（未来特例）", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教西D-102", "unitList": ["7", "8"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )
    assert run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_seed,
        now_dt=now,
    ) == EXIT_OK
    r_before = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in r_before["data"]["rooms"]] == ["教西D101", "教西D102"]
    assert r_before["data"]["rooms"][0]["tags"] == ["未来特例"]

    meta_bytes_before = isolated_paths.meta_file.read_bytes()
    rooms_bytes_before = isolated_paths.rooms_file.read_bytes()

    # Now update the rule table in memory WITHOUT touching disk caches!
    monkeypatch.setattr(
        campus_mod,
        "NON_STUDY_PURPOSE_RULES",
        campus_mod.NON_STUDY_PURPOSE_RULES + (("特例禁用", ("未来特例",)),),
    )

    t_offline = FakeTransport()  # Any network call would raise AssertionError!
    assert run_cli(
        ["rooms", "free", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_offline,
        now_dt=now,
    ) == EXIT_OK
    r_after = json.loads(capsys.readouterr().out)
    assert t_offline.calls == []
    assert [r["room"] for r in r_after["data"]["rooms"]] == ["教西D102"]

    assert run_cli(
        ["rooms", "detail", "--room", "教西D101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_offline,
        now_dt=now,
    ) == EXIT_OK
    det_after = json.loads(capsys.readouterr().out)["data"]
    assert det_after["non_study"] is True
    assert det_after["non_study_reason"] == "特例禁用"
    assert isolated_paths.meta_file.read_bytes() == meta_bytes_before
    assert isolated_paths.rooms_file.read_bytes() == rooms_bytes_before


def test_v1_caches_transition_safely_without_crashing_status_or_touching_config_and_sync_state(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Upgrading over existing v1 meta.json & rooms.json never crashes status or rooms and leaves config/sync_state intact."""
    atomic_write_json(
        isolated_paths.config_file,
        {
            "schema_version": SCHEMA_VERSION,
            "default_campus": "youyi",
            "default_buildings": ["诚字楼"],
            "preferred_floors": [2],
            "ttl_frequent_minutes": 90,
            "ttl_all_minutes": 300,
            "debounce_seconds": 15,
            "max_profile_mb": 200,
        },
    )
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": "hash_user_1",
            "qr_account_hash": None,
            "profile_account_hash": "hash_user_1",
            "auth_mode": "token",
            "logged_out": False,
            "session_id": "keep-this-session-id",
            "verified_token_hash": "tok_hash_1",
            "vacation_probe": {"rooms": {}},
            "youyi_season_checked_date": None,
            "recent_errors": [],
        },
    )
    cfg_bytes = isolated_paths.config_file.read_bytes()
    state_bytes = isolated_paths.sync_state_file.read_bytes()

    # Seed realistic v1 caches on disk
    atomic_write_json(
        isolated_paths.meta_file,
        {
            "schema_version": 1,
            "synced_at": "2026-11-28T08:00:00+08:00",
            "jwxt_available": True,
            "metadata_degraded": False,
            "campuses": {
                "youyi": {
                    "buildings": [{"name": "诚字楼", "jwxt_id": 125, "size_hint": 35}],
                    "weeks": [{"week_of_semester": 16, "start_date": "2026-11-23", "end_date": "2026-11-29"}],
                    "rooms": {"youyi:诚子楼404": {"room_key": "youyi:诚子楼404", "display_name": "诚子楼404", "raw_name": "诚子楼404"}},
                }
            },
        },
    )
    atomic_write_json(
        isolated_paths.rooms_file,
        {
            "schema_version": 1,
            "campuses": {
                "youyi": {
                    "诚字楼": {
                        "2026-11-23": {
                            "fetched_at": "2026-11-28T13:50:00+08:00",
                            "days": {
                                "2026-11-28": {
                                    "fetched_at": "2026-11-28T13:50:00+08:00",
                                    "rooms": {"youyi:诚子楼404": {"raw_name": "诚子楼404", "display_name": "诚子楼404", "status": "ok", "free_units": [7, 8]}},
                                }
                            },
                        }
                    }
                }
            },
        },
    )

    # Offline `status` flags v1 caches as incompatible without writing disk
    assert run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["data"]["caches"]["meta"]["exists"] is True
    assert st_out["data"]["caches"]["meta"]["schema_compatible"] is False
    assert st_out["data"]["caches"]["meta"]["synced_at"] is None
    assert st_out["data"]["caches"]["rooms"]["exists"] is True
    assert st_out["data"]["caches"]["rooms"]["schema_compatible"] is False
    assert st_out["data"]["caches"]["rooms"]["cached_buildings"] == 0

    # Normal query rebuilds v2 raw caches without touching config/sync_state
    t_refresh = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda p, _pr: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学西楼D座"],
            },
            "idle-classroom:week/{campus}": {
                "success": True,
                "code": 200,
                "data": [
                    {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                    {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
                ],
            },
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
            "jwxt:get-buildings": lambda _p, pr: (
                [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 133, "nameZh": "教学西楼D座"}]
            ),
            "jwxt:get-rooms": lambda _p, pr: (
                [{"nameZh": "诚子楼404", "seatsForLesson": 15, "enabled": True, "virtual": False, "experiment": False}]
                if (pr or {}).get("buildingId") == 125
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
                    "data": {"countMap": {"6": [{"classroomName": "诚子楼404", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            }
        },
    )
    assert run_cli(
        ["rooms", "free", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_refresh,
        now_dt=dt_campus(2026, 11, 28, 14, 0),
    ) == EXIT_OK
    r_out = json.loads(capsys.readouterr().out)
    assert [r["room"] for r in r_out["data"]["rooms"]] == ["诚字楼404"]
    assert load_meta(isolated_paths) is not None
    assert load_rooms_cache(isolated_paths) is not None
    assert isolated_paths.config_file.read_bytes() == cfg_bytes
    assert isolated_paths.sync_state_file.read_bytes() == state_bytes

    # After rebuild, `status` reports schema_compatible=True
    assert run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    st_v2 = json.loads(capsys.readouterr().out)["data"]["caches"]
    assert st_v2["meta"]["schema_compatible"] is True
    assert st_v2["rooms"]["schema_compatible"] is True


def test_all_special_rooms_naming_fixes_purpose_exclusion_and_detail_lookup(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify special room naming fixes, purpose exclusion, small-room filtering, degraded mode, and detail lookup."""
    now = dt_campus(2026, 11, 28, 14, 0)
    full_meta = make_sample_meta(
        changan_rooms_by_building={
            "教学东楼A座": [
                make_raw_b_room("教学东楼A110（报告厅）", seats=120),
                make_raw_b_room("教东A108（玛丽）", seats=70),
                make_raw_b_room("教东A106操作间MS", seats=20),
                make_raw_b_room("教东JA106", seats=156),
            ],
            "教学东楼C座": [
                make_raw_b_room("教东C-201（注册中心设备室）", seats=1),
                make_raw_b_room("教东C-204（注册中心办公室）", seats=1),
            ],
            "教学西楼A座": [
                make_raw_b_room("教西A102", seats=10),  # Orthogonal small Q&A room
            ],
            "教学西楼B座": [
                make_raw_b_room("教西B501+503", seats=35),
                make_raw_b_room("教西B负一楼安全教育体验馆", seats=100, experiment=True),
            ],
            "教学西楼D座": [
                make_raw_b_room("教西D-101（智慧教室）", seats=120),
            ],
        },
        youyi_rooms_by_building={
            "诚字楼": [
                make_raw_b_room("分析测试中心102", seats=10, experiment=True),
                make_raw_b_room("诚字楼412航模基地实验室", seats=30, experiment=True),
                make_raw_b_room("诚子楼404", seats=15),
            ]
        },
    )
    atomic_write_json(isolated_paths.meta_file, full_meta)

    changan_batch = {
        "教学东楼A座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        "6": [
                            {"classroomName": "教学东楼A110（报告厅）", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "教东A108（玛丽）", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "教东A106操作间MS", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "教东JA106", "unitList": ["7", "8"], "isIdle": True},
                        ]
                    }
                },
            },
        },
        "教学东楼C座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        "6": [
                            {"classroomName": "教东C-201（注册中心设备室）", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "教东C-204（注册中心办公室）", "unitList": ["7", "8"], "isIdle": True},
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
                "data": {"countMap": {"6": [{"classroomName": "教西A102", "unitList": ["7", "8"], "isIdle": True}]}},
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
                        "6": [
                            {"classroomName": "教西B501+503", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "教西B负一楼安全教育体验馆", "unitList": ["7", "8"], "isIdle": True},
                        ]
                    }
                },
            },
        },
        "教学西楼D座": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {"countMap": {"6": [{"classroomName": "教西D-101（智慧教室）", "unitList": ["7", "8"], "isIdle": True}]}},
            },
        },
    }
    youyi_batch = {
        "诚字楼": {
            "ok": True,
            "status": 200,
            "payload": {
                "success": True,
                "code": 200,
                "data": {
                    "countMap": {
                        "6": [
                            {"classroomName": "分析测试中心102", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "诚字楼412航模基地实验室", "unitList": ["7", "8"], "isIdle": True},
                            {"classroomName": "诚子楼404", "unitList": ["7", "8"], "isIdle": True},
                        ]
                    }
                },
            },
        }
    }

    # Default Chang'an query: excludes non-study venues, counts only small Q&A room in small_rooms_excluded_count
    assert run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教东A,教东C,教西A,教西B,教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=changan_batch),
        now_dt=now,
    ) == EXIT_OK
    ca_def = json.loads(capsys.readouterr().out)["data"]
    assert {r["room"] for r in ca_def["rooms"]} == {"教东JA106", "教西B501+503", "教西D101"}
    assert ca_def["coverage"]["small_rooms_excluded_count"] == 1
    d101 = next(r for r in ca_def["rooms"] if r["room"] == "教西D101")
    assert d101["tags"] == ["智慧教室"]

    # `--include-small` reveals small Q&A room while still excluding non-study venues
    assert run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教东A,教东C,教西A,教西B,教西D", "--units", "7-8", "--date", "2026-11-28", "--include-small"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=now,
    ) == EXIT_OK
    ca_small = json.loads(capsys.readouterr().out)["data"]
    assert {r["room"] for r in ca_small["rooms"]} == {"教东JA106", "教西A102", "教西B501+503", "教西D101"}

    # Youyi query with `--include-small`: excludes non-study venues and normalizes `诚子楼404` -> `诚字楼404`
    assert run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--units", "7-8", "--date", "2026-11-28", "--include-small"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(entry_a_batch=youyi_batch),
        now_dt=now,
    ) == EXIT_OK
    yy_out = json.loads(capsys.readouterr().out)["data"]
    assert [r["room"] for r in yy_out["rooms"]] == ["诚字楼404"]
    assert yy_out["coverage"]["small_rooms_excluded_count"] == 0

    # Degraded mode (no jwxt archive): name rules still exclude non-study venues
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(jwxt_available=False, jwxt_permission_denied=True),
    )
    assert run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教东A,教东C,教西B,教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=now,
    ) == EXIT_OK
    ca_deg = json.loads(capsys.readouterr().out)["data"]
    assert {r["room"] for r in ca_deg["rooms"]} == {"教东JA106", "教西B501+503", "教西D101"}

    assert run_cli(
        ["rooms", "free", "--campus", "友谊", "--building", "诚字楼", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=now,
    ) == EXIT_OK
    yy_deg = json.loads(capsys.readouterr().out)["data"]
    assert [r["room"] for r in yy_deg["rooms"]] == ["诚字楼404"]

    # Removed `--include-lab` flag returns exit 2 INVALID_ARGS
    assert run_cli(["rooms", "free", "--include-lab"], paths=isolated_paths) == EXIT_INVALID_ARGS
    _ = capsys.readouterr()

    # `rooms detail` matches unified and raw aliases
    atomic_write_json(isolated_paths.meta_file, full_meta)
    for query_name in ("教东A110", "教学东楼A110"):
        assert run_cli(
            ["rooms", "detail", "--campus", "长安", "--room", query_name, "--date", "2026-11-28"],
            paths=isolated_paths,
            transport_factory_override=lambda: FakeTransport(),
            now_dt=now,
        ) == EXIT_OK
        d = json.loads(capsys.readouterr().out)["data"]
        assert d["room"] == "教东A110"
        assert d["non_study"] is True
        assert d["non_study_reason"] == "报告厅"
        assert d["tags"] == ["报告厅"]
        assert "is_lab" not in d

    for query_name in ("诚字楼404", "诚子楼404"):
        assert run_cli(
            ["rooms", "detail", "--campus", "友谊", "--room", query_name, "--date", "2026-11-28"],
            paths=isolated_paths,
            transport_factory_override=lambda: FakeTransport(),
            now_dt=now,
        ) == EXIT_OK
        d = json.loads(capsys.readouterr().out)["data"]
        assert d["room"] == "诚字楼404"
        assert d["non_study"] is False
        assert d["non_study_reason"] is None

    assert run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教学西楼D101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: FakeTransport(),
        now_dt=now,
    ) == EXIT_OK
    d_smart = json.loads(capsys.readouterr().out)["data"]
    assert d_smart["room"] == "教西D101"
    assert d_smart["tags"] == ["智慧教室"]
    assert d_smart["non_study"] is False


def test_symmetric_fusion_and_collision_preservation() -> None:
    """Entry A & B fusion checks both raw names symmetrically and never silently overwrites colliding rooms."""
    # Symmetric purpose/tags check when only Entry A carries parenthesized remark
    meta_a = make_sample_meta(
        changan_rooms_by_building={"教学东楼A座": [make_raw_b_room("教东A108", seats=70)]}
    )
    recs_a, _ = fuse_room_records(
        "changan",
        ["教学东楼A座"],
        {"教学东楼A座": [{"classroomName": "教东A108（玛丽）", "isIdle": True, "unitList": ["7", "8"]}]},
        {"教学东楼A座": {"stale": False, "fetched_at": "2026-11-28T12:00:00+08:00"}},
        clean_meta_campus(meta_a, "changan"),
    )
    assert len(recs_a) == 1
    assert recs_a[0].non_study is True
    assert recs_a[0].non_study_reason == "专项学院教室"
    assert recs_a[0].tags == ["玛丽"]

    # Distinct upstream rooms sharing one join_key both survive
    meta_col = make_sample_meta(
        changan_rooms_by_building={
            "教学西楼B座": [
                make_raw_b_room("教西B1-101", seats=100),
                make_raw_b_room("教西B1-101（控制室）", seats=10),
            ]
        }
    )
    recs_col, _ = fuse_room_records(
        "changan",
        ["教学西楼B座"],
        {
            "教学西楼B座": [
                {"classroomName": "教西B1-101", "isIdle": True, "unitList": ["7", "8"]},
                {"classroomName": "教西B1-101（控制室）", "isIdle": True, "unitList": ["7", "8"]},
            ]
        },
        {"教学西楼B座": {"stale": False, "fetched_at": "2026-11-28T12:00:00+08:00"}},
        clean_meta_campus(meta_col, "changan"),
    )
    assert len(recs_col) == 2
    by_ns = {r.non_study: r for r in recs_col}
    assert by_ns[False].seats_for_lesson == 100
    assert by_ns[True].seats_for_lesson == 10
    assert by_ns[True].non_study_reason == "操作/机房"

    # Duplicate exact raw_name (`教西B1-503` active + ghost) intersects free_units and takes min(seats)
    meta_dup = make_sample_meta(
        changan_rooms_by_building={
            "教学西楼B座": [
                {"nameZh": "教西B1-503", "id": 2079, "code": "教西B1-503", "seatsForLesson": 35, "enabled": True, "virtual": False, "experiment": False},
                {"nameZh": "教西B1-503", "id": 1454, "code": "教西B1-503原506", "seatsForLesson": 50, "enabled": True, "virtual": False, "experiment": False},
            ]
        }
    )
    recs_dup, _ = fuse_room_records(
        "changan",
        ["教学西楼B座"],
        {
            "教学西楼B座": [
                {"classroomName": "教西B1-503", "isIdle": False, "unitList": ["1", "2", "3", "4", "9", "10", "11", "12", "13"]},
                {"classroomName": "教西B1-503", "isIdle": True, "unitList": [str(u) for u in range(1, 14)]},
            ]
        },
        {"教学西楼B座": {"stale": False, "fetched_at": "2026-12-01T17:49:00+08:00"}},
        clean_meta_campus(meta_dup, "changan"),
    )
    assert len(recs_dup) == 1
    assert recs_dup[0].display_name == "教西B1-503"
    assert recs_dup[0].seats_for_lesson == 35
    assert recs_dup[0].status == "ok"
    assert recs_dup[0].free_units == {1, 2, 3, 4, 9, 10, 11, 12, 13}

    # Entry B `free-list` fallback parity for duplicate upstream DB records
    # Active id=2079 occupied, ghost id=1454 free -> excluded
    clean_dup = clean_meta_campus(meta_dup, "changan")
    fb_tue_ghost_only = clean_entry_b_fallback_rooms(
        "changan",
        ["教学西楼B座"],
        {
            "roomList": [
                {"id": 1454, "nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 50, "virtual": False},
                {"id": 1454, "nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 50, "virtual": False},
            ]
        },
        clean_dup,
        fetched_at="2026-12-01T14:00:00+08:00",
    )
    assert fb_tue_ghost_only == []

    # Both active IDs free -> deduplicated into 1 RoomRecord with min(seats)
    fb_wed_both_free = clean_entry_b_fallback_rooms(
        "changan",
        ["教学西楼B座"],
        {
            "roomList": [
                {"id": 2079, "nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 35, "virtual": False},
                {"id": 1454, "nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 50, "virtual": False},
            ]
        },
        clean_dup,
        fetched_at="2026-12-02T14:00:00+08:00",
    )
    assert len(fb_wed_both_free) == 1
    assert fb_wed_both_free[0].display_name == "教西B1-503"
    assert fb_wed_both_free[0].seats_for_lesson == 35

    # Fallback count check when `free-list` items omit `id`
    assert (
        clean_entry_b_fallback_rooms(
            "changan",
            ["教学西楼B座"],
            {"roomList": [{"nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 50}]},
            clean_dup,
            fetched_at="2026-12-01T14:00:00+08:00",
        )
        == []
    )
    fb_no_id_both = clean_entry_b_fallback_rooms(
        "changan",
        ["教学西楼B座"],
        {
            "roomList": [
                {"nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 35},
                {"nameZh": "教西B1-503", "building": {"nameZh": "教学西楼B座"}, "seatsForLesson": 50},
            ]
        },
        clean_dup,
        fetched_at="2026-12-02T14:00:00+08:00",
    )
    assert len(fb_no_id_both) == 1
    assert fb_no_id_both[0].seats_for_lesson == 35


def test_east_building_zone_query_and_neutral_wing(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """East Building B/D sub-zones (`教东B1`, `教东D2`) filter cleanly with neutral wing priority (no main/side)."""
    now = dt_campus(2026, 11, 28, 14, 0)
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={
                "教学东楼B座": [
                    make_raw_b_room("教东B1-101", seats=80),
                    make_raw_b_room("教东B2-201", seats=80),
                ]
            }
        ),
    )
    t_east = FakeTransport(
        entry_a_batch={
            "教学东楼B座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [
                                {"classroomName": "教东B1-101", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教东B2-201", "unitList": ["7", "8"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )

    assert run_cli(
        ["rooms", "free", "--building", "教东B1", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_east,
        now_dt=now,
    ) == EXIT_OK
    out_b1 = json.loads(capsys.readouterr().out)["data"]
    assert out_b1["coverage"]["zone_filters"] == {"教学东楼B座": ["B1"]}
    assert [r["room"] for r in out_b1["rooms"]] == ["教东B1-101"]
    assert out_b1["rooms"][0]["zone"] == "B1"
    assert "wing" not in out_b1["rooms"][0]


def test_fuzzy_collision_detail_seasonal_and_fallback_building_filter(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Edge cases: fuzzy collision ambiguity, Youyi seasonal unverified detail, degraded meta rebind, and Entry B building filter."""
    now = dt_campus(2026, 11, 28, 14, 0)

    # Fuzzy `rooms detail` hitting colliding rooms raises exit 12 AMBIGUOUS_TARGET
    meta_col = make_sample_meta(
        changan_rooms_by_building={
            "教学西楼B座": [
                make_raw_b_room("教西B1-101", seats=100),
                make_raw_b_room("教西B1-101（控制室）", seats=10),
            ]
        }
    )
    atomic_write_json(isolated_paths.meta_file, meta_col)
    t_col = FakeTransport(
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
                                {"classroomName": "教西B1-101", "unitList": ["7", "8"], "isIdle": True},
                                {"classroomName": "教西B1-101（控制室）", "unitList": ["7", "8"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )
    rc_fuzzy = run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "B1-101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_col,
        now_dt=now,
    )
    assert rc_fuzzy == EXIT_AMBIGUOUS_TARGET
    err_fuzzy = json.loads(capsys.readouterr().out)
    assert err_fuzzy["candidates"] == ["教西B1-101", "教西B1-101（控制室）"]

    # `rooms detail` on Youyi seasonal transition day with failed recheck reports unverified/degraded
    may_meta = make_sample_meta(
        youyi_rooms_by_building={"诚字楼": [make_raw_b_room("诚字楼227", seats=80)]},
    )
    may_meta["campuses"]["youyi"]["weeks"] = [
        {"semesterName": "2026-20272", "weekOfSemester": 1, "startDateOfWeek": "2027-02-22", "endDateOfWeek": "2027-02-28"},
        {"semesterName": "2026-20272", "weekOfSemester": 10, "startDateOfWeek": "2027-04-26", "endDateOfWeek": "2027-05-02"},
    ]
    may_meta["campuses"]["youyi"]["schedule"]["startDate"] = "2027-02-22"
    may_meta["campuses"]["youyi"]["schedule"]["changeMonth"] = None
    atomic_write_json(isolated_paths.meta_file, may_meta)

    def _fail_layout(_p: str, _pr: Any) -> Any:
        raise UpstreamError("503", stage="api_fetch", endpoint_template="jwxt:get-table-layout-campus", http_status=503)

    t_season = FakeTransport(
        entry_b_get={"jwxt:get-table-layout-campus": _fail_layout},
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
        },
    )
    assert run_cli(
        ["rooms", "detail", "--campus", "友谊", "--room", "诚字楼227", "--date", "2027-05-01"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_season,
        now_dt=dt_campus(2027, 5, 1, 14, 0),
    ) == EXIT_OK
    detail_season = json.loads(capsys.readouterr().out)["data"]
    assert detail_season["schedule_verified"] is False
    assert detail_season["metadata_degraded"] is True

    # Account switch unlinking partially-degraded meta triggers full sync_metadata
    partial_deg_meta = make_sample_meta(jwxt_available=False, jwxt_permission_denied=False)
    partial_deg_meta["campuses"]["youyi"]["jwxt_permission_denied"] = True
    atomic_write_json(isolated_paths.meta_file, partial_deg_meta)

    t_fallback = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda p, _pr: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学西楼D座"],
            },
            "idle-classroom:week/{campus}": {
                "success": True,
                "code": 200,
                "data": [
                    {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
                    {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
                ],
            },
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": make_changan_layout("2026-08-31"),
            "jwxt:get-buildings": lambda _p, pr: (
                [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 133, "nameZh": "教学西楼D座"}]
            ),
            "jwxt:get-rooms": lambda _p, pr: (
                [{"nameZh": "诚字楼227", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]
                if (pr or {}).get("buildingId") == 125
                else [{"nameZh": "教西D-101", "seatsForLesson": 260, "enabled": True, "virtual": False, "experiment": False}]
            ),
        },
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {"countMap": {"6": [{"classroomName": "教西D101", "unitList": ["7", "8"], "isIdle": True}]}},
                },
            }
        },
    )

    def _tf_simulating_account_switch_unlink() -> FakeTransport:
        # Simulate resolve_auth() unlinking old account's degraded meta.json on account switch
        isolated_paths.meta_file.unlink(missing_ok=True)
        return t_fallback

    assert run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=_tf_simulating_account_switch_unlink,
        now_dt=now,
    ) == EXIT_OK
    capsys.readouterr()
    synced_meta = load_meta(isolated_paths)
    assert synced_meta is not None
    assert synced_meta["campuses"]["changan"]["schedule_verified"] is True
    assert synced_meta["campuses"]["youyi"]["schedule_verified"] is True
    assert synced_meta["campuses"]["youyi"]["jwxt_permission_denied"] is False

    # Entry B fallback drops rooms outside target_buildings or with unknown building
    fb_meta = make_sample_meta(
        changan_rooms_by_building={
            "教学西楼D座": [make_raw_b_room("教西D-101", seats=260)],
            "教学东楼A座": [make_raw_b_room("教东A101", seats=120)],
        }
    )
    fb_recs = clean_entry_b_fallback_rooms(
        "changan",
        ["教学西楼D座"],
        {
            "roomList": [
                {"nameZh": "教西D-101", "seatsForLesson": 260},  # building omitted -> recovers 教学西楼D座 (in target -> keep)
                {"nameZh": "教东A101", "seatsForLesson": 120},   # building omitted -> recovers 教学东楼A座 (NOT in target -> drop)
                {"nameZh": "图书馆301", "seatsForLesson": 100},  # building omitted + archive miss -> unknown building (drop!)
            ]
        },
        clean_meta_campus(fb_meta, "changan"),
        fetched_at="2026-11-28T14:00:00+08:00",
    )
    assert [r.display_name for r in fb_recs] == ["教西D101"]


def test_malformed_schedule_degrades_gracefully_rooms_week_forbids_derived_keys(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Malformed upstream schedules degrade cleanly to built-in; rooms.json week records forbid derived keys."""
    from datetime import date as _date
    from nwpu_campus.campus import resolve_effective_schedule
    from nwpu_campus.errors import EXIT_UPSTREAM_ERROR
    from nwpu_campus.rooms_compute import layout_has_valid_units
    from nwpu_campus.store import validate_raw_rooms

    # Malformed schedule unit checks
    bad_current_layout = make_changan_layout("2026-08-31")
    bad_current_layout["courseUnits"][1]["time"] = "上午-下午"
    assert layout_has_valid_units(bad_current_layout) is False

    # Off-season bad time (e.g. summer changeTime valid, winter time bad — OR vice versa)
    bad_winter_in_summer = make_youyi_summer_layout("2026-03-02")
    bad_winter_in_summer["courseUnits"][6]["time"] = "坏时间"
    assert layout_has_valid_units(bad_winter_in_summer) is False

    bad_summer_in_winter = make_youyi_summer_layout("2026-03-02")
    bad_summer_in_winter["courseUnits"][6]["changeTime"] = "99:99-10:00"
    assert layout_has_valid_units(bad_summer_in_winter) is False

    # Reversed range rejected
    reversed_layout = make_changan_layout("2026-08-31")
    reversed_layout["courseUnits"][0]["time"] = "10:00-09:00"
    assert layout_has_valid_units(reversed_layout) is False

    # resolve_effective_schedule never raises InvalidArgsError; empty/all-bad schedule raises UpstreamError
    with pytest.raises(UpstreamError):
        resolve_effective_schedule({"courseUnits": [{"value": "1", "time": "上午-下午"}]}, _date(2026, 11, 28))

    # Sync with malformed current-season time degrades cleanly (exit 0)
    weeks_2026 = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16"},
            {"semesterName": "2026-20271", "weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29"},
        ],
    }
    t_bad_sched = FakeTransport(
        entry_a_get={
            "idle-classroom:building/{campus}": lambda p, _pr: {
                "success": True,
                "code": 200,
                "data": ["诚字楼"] if "%E5%8F%8B%E8%B0%8A" in p else ["教学西楼D座"],
            },
            "idle-classroom:week/{campus}": weeks_2026,
        },
        entry_b_get={
            "jwxt:get-table-layout-campus": lambda _p, pr: (
                bad_winter_in_summer if (pr or {}).get("campusId") == 2 else bad_current_layout
            ),
        },
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {"success": True, "code": 200, "data": {"countMap": {"6": [{"classroomName": "教西D-101", "unitList": ["7", "8"], "isIdle": True}]}}},
            }
        },
    )
    rc_free = run_cli(
        ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_bad_sched,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_free == EXIT_OK
    out_free = json.loads(capsys.readouterr().out)
    assert out_free["data"]["schedule_verified"] is False
    assert out_free["data"]["metadata_degraded"] is True
    assert any("内置作息" in w for w in out_free["warnings"])
    saved_meta = load_meta(isolated_paths)
    assert saved_meta is not None
    assert saved_meta["campuses"]["changan"]["schedule_verified"] is False
    assert saved_meta["campuses"]["changan"]["schedule"] is None
    assert saved_meta["campuses"]["youyi"]["schedule_verified"] is False
    assert saved_meta["campuses"]["youyi"]["schedule"] is None

    # Verified meta.json is never overwritten by malformed schedule
    verified_meta = make_sample_meta(
        changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-101", seats=260)]},
        youyi_rooms_by_building={"诚字楼": [make_raw_b_room("诚字楼227", seats=80)]},
    )
    atomic_write_json(isolated_paths.meta_file, verified_meta)
    verified_bytes_before = isolated_paths.meta_file.read_bytes()

    rc_sync_bad = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_bad_sched,
        now_dt=dt_campus(2026, 11, 28, 10, 5),
    )
    assert rc_sync_bad == EXIT_UPSTREAM_ERROR
    out_sync_bad = json.loads(capsys.readouterr().out)
    assert out_sync_bad["error_code"] == "UPSTREAM_ERROR"
    assert out_sync_bad["diagnostic"]["stage"] == "schema_parse"
    assert out_sync_bad["diagnostic"]["endpoint_template"] == "jwxt:get-table-layout-campus"
    assert out_sync_bad["diagnostic"]["schema_diff"]["expected_keys"] == ["courseUnits"]
    assert isolated_paths.meta_file.read_bytes() == verified_bytes_before

    # Once upstream schedule recovers, re-running `rooms sync-meta` succeeds and updates meta cleanly
    t_recovered_sched = FakeTransport(
        entry_a_get=t_bad_sched._entry_a_get,
        entry_b_get={
            "jwxt:get-table-layout-campus": lambda _p, pr: (
                make_youyi_summer_layout("2026-08-31") if (pr or {}).get("campusId") == 2 else make_changan_layout("2026-08-31")
            ),
            "jwxt:get-buildings": lambda _p, pr: (
                [{"id": 125, "nameZh": "诚字楼"}] if (pr or {}).get("campusId") == 2 else [{"id": 133, "nameZh": "教学西楼D座"}]
            ),
            "jwxt:get-rooms": lambda _p, pr: (
                [{"nameZh": "诚字楼227", "seatsForLesson": 80, "enabled": True, "virtual": False, "experiment": False}]
                if (pr or {}).get("buildingId") == 125
                else [{"nameZh": "教西D-101", "seatsForLesson": 260, "enabled": True, "virtual": False, "experiment": False},
                      {"nameZh": "教西D-102", "seatsForLesson": 180, "enabled": True, "virtual": False, "experiment": False}]
            ),
        },
    )
    rc_sync_ok = run_cli(
        ["rooms", "sync-meta"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_recovered_sched,
        now_dt=dt_campus(2026, 11, 28, 10, 10),
    )
    assert rc_sync_ok == EXIT_OK
    out_sync_ok = json.loads(capsys.readouterr().out)
    assert out_sync_ok["data"]["campuses"]["changan"]["room_count"] == 2
    assert load_meta(isolated_paths)["campuses"]["changan"]["schedule_verified"] is True

    # All-invalid on-disk schedule fails `rooms detail` with exit 20 UPSTREAM_ERROR
    corrupt_sched_meta = make_sample_meta(changan_rooms_by_building={"教学西楼D座": [make_raw_b_room("教西D-101", seats=120)]})
    corrupt_sched_meta["campuses"]["changan"]["schedule"]["courseUnits"] = [{"value": "1", "time": "bad-time", "changeTime": "00:00-00:00"}]
    atomic_write_json(isolated_paths.meta_file, corrupt_sched_meta)
    rc_det = run_cli(
        ["rooms", "detail", "--campus", "长安", "--room", "教西D101", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: t_bad_sched,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc_det == EXIT_UPSTREAM_ERROR
    out_det = json.loads(capsys.readouterr().out)
    assert out_det["error_code"] == "UPSTREAM_ERROR"

    # Written rooms.json week records contain strictly `{"days"}` (no derived week keys)
    disk_rooms = json.loads(isolated_paths.rooms_file.read_text(encoding="utf-8"))
    week_rec = disk_rooms["campuses"]["changan"]["教学西楼D座"]["2026-11-23"]
    assert set(week_rec.keys()) == {"days"}
    assert not (set(week_rec.keys()) & FORBIDDEN_DERIVED_WEEK_KEYS)

    # Legacy v2-draft rooms.json with derived week keys is strictly rejected by validator, loader, and `status`
    legacy_rooms = json.loads(json.dumps(disk_rooms))
    legacy_rooms["campuses"]["changan"]["教学西楼D座"]["2026-11-23"]["week_of_semester"] = 16
    legacy_rooms["campuses"]["changan"]["教学西楼D座"]["2026-11-23"]["start_date"] = "2026-11-23"
    legacy_rooms["campuses"]["changan"]["教学西楼D座"]["2026-11-23"]["end_date"] = "2026-11-29"
    assert validate_raw_rooms(legacy_rooms) is False
    atomic_write_json(isolated_paths.rooms_file, legacy_rooms, compact=True)
    assert load_rooms_cache(isolated_paths) is None

    rc_st = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
    assert rc_st == EXIT_OK
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["data"]["caches"]["rooms"]["exists"] is True
    assert st_out["data"]["caches"]["rooms"]["schema_compatible"] is False
