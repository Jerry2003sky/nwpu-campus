"""Tests for paths, Git worktree guard, dual locks, config migration, and sync_state fail-closed recovery."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from nwpu_campus.cli import run_cli
from nwpu_campus.errors import EXIT_INVALID_ARGS, EXIT_OK
from nwpu_campus.paths import CUSTOM_DIR_DISPLAY, AppPaths, FileLock, LockBusyError, resolve_paths
from nwpu_campus.store import (
    ROOMS_SCHEMA_VERSION,
    SCHEMA_VERSION,
    atomic_write_json,
    load_config,
    load_sync_state,
    merge_rooms_building_week,
    record_recent_error,
)
from tests.conftest import FakeTransport, dt_campus, make_raw_b_room, make_sample_meta


def test_cross_platform_path_resolution_and_sanitization(tmp_path: Path) -> None:
    mac = resolve_paths(env={"HOME": str(tmp_path)}, platform="darwin")
    assert mac.data_dir_display == "~/.local/share/nwpu-campus"
    assert mac.cache_dir_display == "~/Library/Caches/nwpu-campus"
    assert mac.data_dir_custom is False
    assert mac.cache_dir_custom is False

    lin = resolve_paths(env={"HOME": str(tmp_path)}, platform="linux")
    assert lin.data_dir_display == "~/.local/share/nwpu-campus"
    assert lin.cache_dir_display == "~/.cache/nwpu-campus"

    win = resolve_paths(env={"HOME": str(tmp_path), "LOCALAPPDATA": r"C:\Users\Alice\AppData\Local"}, platform="win32")
    assert win.data_dir_display == r"%LOCALAPPDATA%\nwpu-campus"
    assert win.cache_dir_display == r"%LOCALAPPDATA%\nwpu-campus\Cache"

    # Custom env dir displays as `<custom-dir>` regardless of location.
    custom_in = resolve_paths(
        env={"HOME": str(tmp_path), "NWPU_CAMPUS_DATA_DIR": str(tmp_path / "FAKE_IN_HOME" / "d")},
        platform="darwin",
    )
    assert custom_in.data_dir_display == CUSTOM_DIR_DISPLAY
    assert custom_in.data_dir_custom is True

    custom_xdg = resolve_paths(
        env={"HOME": str(tmp_path), "XDG_DATA_HOME": "/tmp/FAKE_OUT_HOME/xdg", "XDG_CACHE_HOME": "/tmp/FAKE_OUT_HOME/c"},
        platform="linux",
    )
    assert custom_xdg.data_dir_display == CUSTOM_DIR_DISPLAY
    assert custom_xdg.cache_dir_display == CUSTOM_DIR_DISPLAY


@pytest.mark.parametrize("env_key", ["NWPU_CAMPUS_DATA_DIR", "NWPU_CAMPUS_CACHE_DIR", "XDG_DATA_HOME", "XDG_CACHE_HOME"])
def test_custom_env_inside_git_worktree_blocked_before_write(tmp_path: Path, env_key: str, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "secret_repo_FAKE_NAME"
    (repo / ".git").mkdir(parents=True)
    target = repo / "sub"
    env = {"HOME": str(tmp_path / "clean_home")}
    env[env_key] = str(target)
    paths = resolve_paths(env=env, platform="darwin")

    if "DATA" in env_key:
        rc = run_cli(["config", "set", "--campus", "长安"], paths=paths)
    else:
        rc = run_cli(["system", "reset-browser"], paths=paths)

    assert rc == EXIT_INVALID_ARGS
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error_code"] == "INVALID_ARGS"
    assert "secret_repo_FAKE_NAME" not in out
    assert not (target / "config.json").exists()
    assert not (target / "courses.json").exists()
    assert not (target / "chrome-profile").exists()


def test_default_home_dotfiles_git_repo_warns_without_blocking(tmp_path: Path) -> None:
    fake_home = tmp_path / "dotfiles_home"
    (fake_home / ".git").mkdir(parents=True)
    paths = resolve_paths(env={"HOME": str(fake_home)}, platform="darwin")
    assert paths.data_dir_custom is False
    assert paths.in_git_worktree() is True

    cfg, warns = load_config(paths, create_if_missing=True, allow_write=True)
    assert cfg["default_campus"] == "changan"
    assert warns and any("Git" in w for w in warns)


def test_config_lossless_migration_preserves_youyi_and_buildings(isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]) -> None:
    # Legacy schema_version=0 config with deprecated field.
    atomic_write_json(
        isolated_paths.config_file,
        {
            "schema_version": 0,
            "default_campus": "youyi",
            "default_buildings": ["诚字楼"],
            "deprecated_flag": True,
        },
    )
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            youyi_rooms_by_building={
                "诚字楼": [make_raw_b_room("诚字楼227", seats=80)]
            }
        ),
    )

    transport = FakeTransport(
        entry_a_batch={
            "诚字楼": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [{"classroomName": "诚字楼227", "unitList": ["7", "8", "9"], "isIdle": True}]
                        }
                    },
                },
            }
        }
    )

    # Query WITHOUT --campus or --building: must hit Youyi + 诚字楼 and upgrade config losslessly!
    rc = run_cli(
        ["rooms", "free", "--units", "7-8", "--date", "2026-11-28"],
        paths=isolated_paths,
        transport_factory_override=lambda: transport,
        now_dt=dt_campus(2026, 11, 28, 10, 0),
    )
    assert rc == EXIT_OK
    resp = json.loads(capsys.readouterr().out)
    assert resp["data"]["campus_key"] == "youyi"
    assert resp["data"]["coverage"]["requested_buildings"] == ["诚字楼"]
    assert [r["room"] for r in resp["data"]["rooms"]] == ["诚字楼227"]

    migrated = json.loads(isolated_paths.config_file.read_text(encoding="utf-8"))
    assert migrated["schema_version"] == SCHEMA_VERSION
    assert migrated["default_campus"] == "youyi"
    assert migrated["default_buildings"] == ["诚字楼"]
    assert "deprecated_flag" not in migrated


def test_corrupt_config_backs_up_to_bak(isolated_paths: AppPaths) -> None:
    isolated_paths.data_dir.mkdir(parents=True, exist_ok=True)
    isolated_paths.config_file.write_text("{corrupt json", encoding="utf-8")

    cfg, warns = load_config(isolated_paths, allow_write=True)
    assert cfg["default_campus"] == "changan"
    assert (isolated_paths.data_dir / "config.json.bak").exists()
    assert any("config.json.bak" in w for w in warns)


def test_sync_state_upgrade_preserves_logged_out_and_rotates_session_id(isolated_paths: AppPaths) -> None:
    atomic_write_json(
        isolated_paths.sync_state_file,
        {
            "schema_version": 0,
            "active_account_hash": None,
            "qr_account_hash": None,
            "profile_account_hash": None,
            "auth_mode": None,
            "logged_out": True,
            "session_id": "old-session-id",
            "verified_token_hash": None,
            "debounce": {"k": "2026-11-28T10:00:00+08:00"},
        },
    )
    state, warns = load_sync_state(isolated_paths, allow_write=True)
    assert not warns
    assert state["schema_version"] == SCHEMA_VERSION
    assert state["logged_out"] is True
    assert state["session_id"] != "old-session-id"
    assert "debounce" not in state


def test_corrupt_sync_state_fail_closed_wipes_private_caches_and_profile(isolated_paths: AppPaths) -> None:
    isolated_paths.data_dir.mkdir(parents=True, exist_ok=True)
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("cookie", encoding="utf-8")
    atomic_write_json(isolated_paths.bus_file, {"schema_version": 1, "account_hash": "abc", "trips": []})
    atomic_write_json(
        isolated_paths.courses_file,
        {"schema_version": 1, "my_courses": {"account_hash": "abc", "items": [1]}, "catalog": {"362": {}}},
    )
    isolated_paths.sync_state_file.write_text("NOT_JSON", encoding="utf-8")

    state, warns = load_sync_state(isolated_paths, allow_write=True)
    assert state["logged_out"] is True
    assert state["active_account_hash"] is None
    assert state["session_id"] is not None
    assert any("fail-closed" in w for w in warns)
    assert not isolated_paths.bus_file.exists()
    assert not isolated_paths.chrome_profile_dir.exists()
    # Public catalog preserved while my_courses wiped
    courses = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    assert courses["my_courses"] is None
    assert courses["catalog"] == {"362": {}}


def test_file_lock_non_blocking_and_rooms_partial_merge_and_recent_errors_cap(isolated_paths: AppPaths) -> None:
    with FileLock(isolated_paths.store_lock_file):
        with pytest.raises(LockBusyError):
            with FileLock(isolated_paths.store_lock_file, blocking=False):
                pass

    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼D座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-28T10:00:00+08:00",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T10:00:00+08:00",
                    "rows": [{"classroomName": "教西D101", "isIdle": True, "unitList": ["1", "2"]}],
                }
            },
        },
    )
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼B座",
        "2026-11-23",
        {
            "fetched_at": "2026-11-28T10:05:00+08:00",
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T10:05:00+08:00",
                    "rows": [{"classroomName": "教西B2-201", "isIdle": True, "unitList": ["1", "2"]}],
                }
            },
        },
    )
    # Empty days must NOT create a zombie week entry
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学东楼A座",
        "2026-11-23",
        {"fetched_at": "2026-11-28T10:06:00+08:00", "days": {}},
    )
    rooms = json.loads(isolated_paths.rooms_file.read_text(encoding="utf-8"))
    assert set(rooms["campuses"]["changan"].keys()) == {"教学西楼D座", "教学西楼B座"}

    for i in range(5):
        record_recent_error(isolated_paths, {"stage": "api_fetch", "error_code": "UPSTREAM_ERROR", "elapsed_ms": i})
    state, _ = load_sync_state(isolated_paths, allow_write=False)
    assert len(state["recent_errors"]) == 3
    assert [e["elapsed_ms"] for e in state["recent_errors"]] == [2, 3, 4]


def test_unknown_flag_never_leaks_to_stdout_stderr_or_recent_errors(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    before_state, _ = load_sync_state(isolated_paths, allow_write=False)
    before_errors = list(before_state.get("recent_errors") or [])

    canary_flag = "--secret-canary-token-flag"
    rc = run_cli(["rooms", "free", canary_flag, "--debug"], paths=isolated_paths)
    assert rc == EXIT_INVALID_ARGS
    cap = capsys.readouterr()

    assert canary_flag not in cap.out
    assert canary_flag not in cap.err
    payload = json.loads(cap.out)
    assert payload["error_code"] == "INVALID_ARGS"
    assert payload["diagnostic"]["command"] == "rooms free --debug"

    after_state, _ = load_sync_state(isolated_paths, allow_write=False)
    assert list(after_state.get("recent_errors") or []) == before_errors



def test_config_set_campus_switch_clears_buildings_and_validates_atomically(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # Set Changan + 教西D
    rc1 = run_cli(["config", "set", "--campus", "长安", "--buildings", "教西D"], paths=isolated_paths)
    assert rc1 == EXIT_OK
    r1 = json.loads(capsys.readouterr().out)
    assert r1["data"]["default_campus"] == "changan"
    assert r1["data"]["default_buildings"] == ["教学西楼D座"]

    # Same campus without --buildings preserves default_buildings
    rc_same = run_cli(["config", "set", "--campus", "长安"], paths=isolated_paths)
    assert rc_same == EXIT_OK
    r_same = json.loads(capsys.readouterr().out)
    assert r_same["data"]["default_buildings"] == ["教学西楼D座"]
    assert not any("清空" in w for w in r_same["warnings"])

    # Invalid building for target campus rejects atomically
    rc_bad = run_cli(["config", "set", "--campus", "友谊", "--buildings", "教西D"], paths=isolated_paths)
    assert rc_bad == EXIT_INVALID_ARGS
    _ = capsys.readouterr()
    cfg_after_bad, _ = load_config(isolated_paths, create_if_missing=False, allow_write=False)
    assert cfg_after_bad["default_campus"] == "changan"
    assert cfg_after_bad["default_buildings"] == ["教学西楼D座"]

    # Switching campus without --buildings clears old buildings with warning
    rc_sw = run_cli(["config", "set", "--campus", "友谊"], paths=isolated_paths)
    assert rc_sw == EXIT_OK
    r_sw = json.loads(capsys.readouterr().out)
    assert r_sw["data"]["default_campus"] == "youyi"
    assert r_sw["data"]["default_buildings"] == []
    assert any("清空" in w for w in r_sw["warnings"])

    # Switching back when default_buildings is empty emits no warning
    rc_back = run_cli(["config", "set", "--campus", "长安"], paths=isolated_paths)
    assert rc_back == EXIT_OK
    r_back = json.loads(capsys.readouterr().out)
    assert r_back["data"]["default_campus"] == "changan"
    assert not any("清空" in w for w in r_back["warnings"])

    # Interleaved campus switch vs building update serialized by store.lock
    t2_acquired = threading.Event()
    t1_ready = threading.Event()
    t1_rc: list[int] = []

    def _run_t1_switch_youyi() -> None:
        t1_ready.set()
        t1_rc.append(run_cli(["config", "set", "--campus", "友谊"], paths=isolated_paths))

    with FileLock(isolated_paths.store_lock_file, secure_parent=True):
        t2_acquired.set()
        th = threading.Thread(target=_run_t1_switch_youyi)
        th.start()
        assert t1_ready.wait(timeout=5.0)
        threading.Event().wait(0.08)
        # Commit Changan + 教西D while Thread 1 is blocked on store.lock.
        atomic_write_json(
            isolated_paths.config_file,
            {
                "schema_version": SCHEMA_VERSION,
                "default_campus": "changan",
                "default_buildings": ["教学西楼D座"],
                "ttl_frequent_minutes": 90,
                "ttl_all_minutes": 300,
                "debounce_seconds": 15,
                "max_profile_mb": 200,
            },
        )
    th.join(timeout=5.0)
    assert t1_rc == [EXIT_OK]
    r_inter = json.loads(capsys.readouterr().out)
    assert r_inter["data"]["default_campus"] == "youyi"
    assert r_inter["data"]["default_buildings"] == []
    assert any("清空" in w for w in r_inter["warnings"])

    # After switching to Youyi, setting a Changan building fails atomically
    rc_cross_rej = run_cli(["config", "set", "--buildings", "教西D"], paths=isolated_paths)
    assert rc_cross_rej == EXIT_INVALID_ARGS
    _ = capsys.readouterr()
    final_cfg, _ = load_config(isolated_paths, create_if_missing=False, allow_write=False)
    assert final_cfg["default_campus"] == "youyi"
    assert final_cfg["default_buildings"] == []


def test_config_set_preferred_floors_and_zone_buildings(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    rc1 = run_cli(
        ["config", "set", "--campus", "长安", "--buildings", "教西大楼", "--preferred-floors", "2-3"],
        paths=isolated_paths,
    )
    assert rc1 == EXIT_OK
    r1 = json.loads(capsys.readouterr().out)
    assert r1["data"]["default_buildings"] == ["教学西楼A座", "教学西楼B座:B2", "教学西楼C座:C2", "教学西楼D座"]
    assert r1["data"]["preferred_floors"] == [2, 3]

    # Invalid preferred floor -> exit 2 and preserves existing config
    rc_bad = run_cli(["config", "set", "--preferred-floors", "99"], paths=isolated_paths)
    assert rc_bad == EXIT_INVALID_ARGS
    _ = capsys.readouterr()
    cfg_after_bad, _ = load_config(isolated_paths, create_if_missing=False, allow_write=False)
    assert cfg_after_bad["preferred_floors"] == [2, 3]

    # Empty string clears preferred_floors without touching default_buildings
    rc_clr_f = run_cli(["config", "set", "--preferred-floors", ""], paths=isolated_paths)
    assert rc_clr_f == EXIT_OK
    r_clr_f = json.loads(capsys.readouterr().out)
    assert r_clr_f["data"]["preferred_floors"] == []
    assert r_clr_f["data"]["default_buildings"] == ["教学西楼A座", "教学西楼B座:B2", "教学西楼C座:C2", "教学西楼D座"]

    # Empty string clears default_buildings
    rc_clr_b = run_cli(["config", "set", "--buildings", ""], paths=isolated_paths)
    assert rc_clr_b == EXIT_OK
    r_clr_b = json.loads(capsys.readouterr().out)
    assert r_clr_b["data"]["default_buildings"] == []

    # Ordered preferred_floors preserves priority order (e.g. 3,2 -> [3, 2]) and deduplicates
    rc_ord = run_cli(
        ["config", "set", "--buildings", "教西D,教西C2,教西B2", "--preferred-floors", "3,2,3"],
        paths=isolated_paths,
    )
    assert rc_ord == EXIT_OK
    r_ord = json.loads(capsys.readouterr().out)
    assert r_ord["data"]["default_buildings"] == ["教学西楼D座", "教学西楼C座:C2", "教学西楼B座:B2"]
    assert r_ord["data"]["preferred_floors"] == [3, 2]
    cfg_reloaded, _ = load_config(isolated_paths, create_if_missing=False, allow_write=False)
    assert cfg_reloaded["preferred_floors"] == [3, 2]


def test_windows_file_lock_retries_beyond_10s_and_keeps_1_byte_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import os
    import types
    import nwpu_campus.paths as paths_mod

    lock_file = tmp_path / "browser.lock"
    calls: list[tuple[int, int]] = []
    sleeps: list[float] = []
    remaining_failures = [15]  # Simulates >10s lock contention (15 retries before success)

    class _FakeMsvcrt(types.SimpleNamespace):
        LK_LOCK = 1
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(_fd: int, mode: int, nbytes: int) -> None:
            calls.append((mode, nbytes))
            if mode == _FakeMsvcrt.LK_NBLCK and remaining_failures[0] > 0:
                remaining_failures[0] -= 1
                raise PermissionError(errno.EACCES, "lock busy")

    monkeypatch.setattr(paths_mod, "msvcrt", _FakeMsvcrt, raising=False)
    monkeypatch.setattr(paths_mod.time, "sleep", lambda s: sleeps.append(s))

    def _run_nt(fn: Any) -> Any:
        with monkeypatch.context() as m:
            m.setattr(os, "name", "nt")
            return fn()

    # Blocking lock waits across 15 LK_NBLCK contentions
    def _blocking_acquire_release() -> None:
        with FileLock(lock_file, blocking=True):
            pass

    _run_nt(_blocking_acquire_release)
    assert len(sleeps) == 15
    assert all(m in (_FakeMsvcrt.LK_NBLCK, _FakeMsvcrt.LK_UNLCK) for m, _ in calls)
    assert lock_file.stat().st_size == 1

    # Repeated acquisitions keep lock file at 1 byte
    _run_nt(_blocking_acquire_release)
    _run_nt(_blocking_acquire_release)
    assert lock_file.stat().st_size == 1

    # Non-blocking lock raises LockBusyError with zero sleeps
    sleeps.clear()
    remaining_failures[0] = 5
    with pytest.raises(LockBusyError):
        _run_nt(lambda: FileLock(lock_file, blocking=False).acquire())
    assert sleeps == []

    # Non-retryable OSError fails immediately without sleeping
    def _ebadf_locking(_fd: int, _mode: int, _nbytes: int) -> None:
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(_FakeMsvcrt, "locking", staticmethod(_ebadf_locking))
    with pytest.raises(OSError) as exc_info:
        _run_nt(lambda: FileLock(lock_file, blocking=True).acquire())
    assert exc_info.value.errno == errno.EBADF
    assert sleeps == []


def test_rooms_prunes_old_weeks_across_all_campuses_and_drops_debounce(
    isolated_paths: AppPaths,
) -> None:
    from datetime import date, timedelta
    from nwpu_campus.store import default_sync_state

    # Seed 40 historical weeks + recent + current + pre-fetched future week on changan D,
    # plus an inactive old building on changan A and old+current weeks on youyi 诚字楼.
    today = date(2026, 11, 28)
    d_weeks: dict[str, Any] = {}
    base_old = date(2026, 1, 5)
    for i in range(40):
        ws = base_old + timedelta(days=7 * i)
        d_weeks[ws.isoformat()] = {
            "days": {
                ws.isoformat(): {
                    "fetched_at": f"{ws.isoformat()}T10:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西D-101", "isIdle": True, "unitList": ["1"]}],
                }
            },
        }
    for ws_s in ("2026-11-16", "2026-11-30"):
        d_weeks[ws_s] = {
            "days": {
                ws_s: {
                    "fetched_at": "2026-11-28T09:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西D-101", "isIdle": True, "unitList": ["1"]}],
                }
            },
        }

    atomic_write_json(
        isolated_paths.rooms_file,
        {
            "schema_version": ROOMS_SCHEMA_VERSION,
            "campuses": {
                "changan": {
                    "教学西楼D座": d_weeks,
                    "教学东楼A座": {
                        "2026-09-07": {
                            "days": {},
                        }
                    },
                },
                "youyi": {
                    "诚字楼": {
                        "2026-08-31": {
                            "days": {},
                        },
                        "2026-11-23": {
                            "days": {},
                        },
                    }
                },
            },
        },
        compact=True,
    )

    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼D座",
        "2026-11-23",
        {
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T14:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教西D-301", "isIdle": True, "unitList": ["7", "8"]}],
                }
            },
        },
        today=today,
    )

    raw_rooms_text = isolated_paths.rooms_file.read_text(encoding="utf-8")
    assert raw_rooms_text.count("\n") == 1
    disk = json.loads(raw_rooms_text)
    # Old weeks (< 2026-11-21) pruned across ALL campuses & buildings; recent, current, and future pre-fetched preserved!
    assert set(disk["campuses"]["changan"]["教学西楼D座"].keys()) == {"2026-11-16", "2026-11-23", "2026-11-30"}
    assert "教学东楼A座" not in disk["campuses"]["changan"]
    assert set(disk["campuses"]["youyi"]["诚字楼"].keys()) == {"2026-11-23"}

    # Legacy `debounce` key is omitted from default_sync_state and stripped on load
    assert "debounce" not in default_sync_state()
    atomic_write_json(
        isolated_paths.sync_state_file,
        {**default_sync_state(), "debounce": {"rooms:changan:教学西楼D座:2026-11-28": "2026-11-28T14:00:00+08:00"}},
    )
    loaded, _ = load_sync_state(isolated_paths, allow_write=False)
    assert "debounce" not in loaded


def test_same_campus_historical_week_refresh_preserves_peer_buildings(
    isolated_paths: AppPaths,
) -> None:
    from datetime import date

    today = date(2026, 11, 28)
    # Seed an unrelated campus with the same historical week to confirm protection is same-campus scoped.
    atomic_write_json(
        isolated_paths.rooms_file,
        {
            "schema_version": ROOMS_SCHEMA_VERSION,
            "campuses": {
                "youyi": {
                    "诚字楼": {
                        "2026-11-02": {
                            "days": {},
                        }
                    }
                }
            },
        },
        compact=True,
    )

    buildings = ("教学西楼A座", "教学西楼B座", "教学西楼C座")
    for idx, building in enumerate(buildings, start=1):
        merge_rooms_building_week(
            isolated_paths,
            "changan",
            building,
            "2026-11-02",
            {
                "days": {
                    "2026-11-02": {
                        "fetched_at": f"2026-11-28T14:00:0{idx}+08:00",
                        "source": "idle-classroom",
                        "rows": [{"classroomName": f"{building}101", "isIdle": True, "unitList": ["1", "2"]}],
                    }
                },
            },
            today=today,
        )

    disk_hist = json.loads(isolated_paths.rooms_file.read_text(encoding="utf-8"))
    changan_hist = disk_hist["campuses"]["changan"]
    assert set(changan_hist.keys()) == set(buildings)
    for building in buildings:
        assert set(changan_hist[building].keys()) == {"2026-11-02"}
    assert "诚字楼" not in disk_hist["campuses"]["youyi"]

    # Writing the current week prunes 2026-11-02 across all three buildings.
    merge_rooms_building_week(
        isolated_paths,
        "changan",
        "教学西楼A座",
        "2026-11-23",
        {
            "days": {
                "2026-11-28": {
                    "fetched_at": "2026-11-28T15:00:00+08:00",
                    "source": "idle-classroom",
                    "rows": [{"classroomName": "教学西楼A座101", "isIdle": True, "unitList": ["7", "8"]}],
                }
            },
        },
        today=today,
    )

    disk_curr = json.loads(isolated_paths.rooms_file.read_text(encoding="utf-8"))
    changan_curr = disk_curr["campuses"]["changan"]
    assert set(changan_curr.keys()) == {"教学西楼A座"}
    assert set(changan_curr["教学西楼A座"].keys()) == {"2026-11-23"}


def test_auto_derived_cli_and_config_registries() -> None:
    import argparse

    from nwpu_campus.cli import _DECLARED_FLAGS, _KNOWN_SUBCOMMANDS, _build_parser, _collect_declared_cli_tokens
    from nwpu_campus.store import DEFAULT_CONFIG, RECOGNIZED_CONFIG_KEYS

    # Parser-derived CLI whitelist includes all nested subcommands and flags automatically.
    flags, subs = _collect_declared_cli_tokens(_build_parser())
    assert flags == _DECLARED_FLAGS
    assert subs == _KNOWN_SUBCOMMANDS
    assert {
        "status",
        "rooms",
        "free",
        "detail",
        "sync-meta",
        "bus",
        "trips",
        "reservations",
        "courses",
        "mine",
        "sync-catalog",
        "search",
        "config",
        "show",
        "set",
        "auth",
        "login",
        "logout",
        "system",
        "reset-browser",
    } <= subs

    # Adding a new nested subcommand on a parser is picked up without touching any mirror set.
    p = argparse.ArgumentParser(prog="nwpu-campus")
    sp = p.add_subparsers(dest="group")
    bus = sp.add_parser("bus")
    bus_sp = bus.add_subparsers(dest="action")
    nxt = bus_sp.add_parser("next")
    nxt.add_argument("--route")
    p_flags, p_subs = _collect_declared_cli_tokens(p)
    assert {"bus", "next"} <= p_subs
    assert "--route" in p_flags

    # Config recognized keys stay derived from DEFAULT_CONFIG minus schema_version.
    assert RECOGNIZED_CONFIG_KEYS == frozenset(DEFAULT_CONFIG.keys()) - {"schema_version"}
    assert "schema_version" not in RECOGNIZED_CONFIG_KEYS


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission semantics")
def test_atomic_write_json_secure_uses_exclusive_0600_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """atomic_write_json(secure=True) creates POSIX temp files atomically via O_CREAT|O_EXCL at mode 0o600."""
    import os
    import stat

    import nwpu_campus.store as store_mod

    real_open = os.open
    open_calls: list[tuple[str, int, int]] = []

    def _spy_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
        open_calls.append((str(path), flags, mode))
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(store_mod.os, "open", _spy_open)
    target = tmp_path / "secret_state.json"
    atomic_write_json(target, {"token_meta": "ok"}, secure=True)

    assert len(open_calls) == 1
    tmp_name, flags, mode = open_calls[0]
    assert ".tmp." in Path(tmp_name).name
    assert (flags & os.O_CREAT) and (flags & os.O_EXCL) and (flags & os.O_WRONLY)
    assert mode == 0o600
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text(encoding="utf-8")) == {"token_meta": "ok"}


@pytest.mark.parametrize(
    "argv",
    [[], ["rooms"], ["bus"], ["courses"], ["config"], ["auth"], ["system"]],
)
def test_cli_missing_subcommand_or_action_returns_invalid_args(
    argv: list[str], isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Empty root command and all 6 command groups missing an action return deterministic INVALID_ARGS."""
    rc = run_cli(argv, paths=isolated_paths)
    assert rc == EXIT_INVALID_ARGS
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error_code"] == "INVALID_ARGS"


def test_cli_config_show_ttl_bounds_empty_set_and_auth_logout(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover CLI config show, empty config set, TTL 5/1440 bounds, and auth logout [--all]."""
    from tests.conftest import FakeCredentialBackend, make_fake_jwt

    # config show returns defaults offline without creating config.json
    assert run_cli(["config", "show"], paths=isolated_paths) == EXIT_OK
    out_show = json.loads(capsys.readouterr().out)
    assert out_show["ok"] is True and out_show["source"] == "local-config"
    assert out_show["data"]["default_campus"] == "changan"
    assert not isolated_paths.config_file.exists()

    # Empty config set -> INVALID_ARGS
    assert run_cli(["config", "set"], paths=isolated_paths) == EXIT_INVALID_ARGS
    assert json.loads(capsys.readouterr().out)["error_code"] == "INVALID_ARGS"

    # TTL lower/upper bounds accepted (5, 1440) and out-of-range rejected (4, 1441)
    for bad_args in (
        ["config", "set", "--ttl-frequent", "4"],
        ["config", "set", "--ttl-frequent", "1441"],
        ["config", "set", "--ttl-all", "4"],
        ["config", "set", "--ttl-all", "1441"],
    ):
        assert run_cli(bad_args, paths=isolated_paths) == EXIT_INVALID_ARGS
        assert json.loads(capsys.readouterr().out)["error_code"] == "INVALID_ARGS"

    assert run_cli(["config", "set", "--ttl-frequent", "5", "--ttl-all", "1440"], paths=isolated_paths) == EXIT_OK
    out_ttl = json.loads(capsys.readouterr().out)
    assert out_ttl["data"]["ttl_frequent_minutes"] == 5
    assert out_ttl["data"]["ttl_all_minutes"] == 1440

    # auth logout vs auth logout --all via CLI
    tok = make_fake_jwt("2099000001", 4102444800, "LOGOUT_CLI")
    backend = FakeCredentialBackend(initial_token=tok)
    atomic_write_json(isolated_paths.bus_file, {"schema_version": SCHEMA_VERSION, "account_hash": "a1"})
    atomic_write_json(isolated_paths.meta_file, make_sample_meta())

    assert run_cli(["auth", "logout"], paths=isolated_paths, credential_backend=backend) == EXIT_OK
    out_lo = json.loads(capsys.readouterr().out)
    assert out_lo["data"]["logged_out"] is True and out_lo["data"]["removed_all_caches"] is False
    assert backend.token is None
    assert not isolated_paths.bus_file.exists()
    assert isolated_paths.meta_file.exists()

    assert run_cli(["auth", "logout", "--all"], paths=isolated_paths, credential_backend=backend) == EXIT_OK
    out_lo_all = json.loads(capsys.readouterr().out)
    assert out_lo_all["data"]["logged_out"] is True and out_lo_all["data"]["removed_all_caches"] is True
    assert not isolated_paths.meta_file.exists()


def test_invalid_utf8_files_keep_status_readonly_allow_logout_and_backup_config(
    isolated_paths: AppPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Truncated UTF-8 in caches/sync_state/config degrades cleanly without tracebacks, status disk writes, or config data loss."""
    import nwpu_campus.cli as cli_mod
    from nwpu_campus.errors import EXIT_INTERNAL_ERROR, EXIT_UPSTREAM_ERROR, UpstreamError
    from tests.conftest import FakeCredentialBackend, make_fake_jwt

    # Truncate right inside a multi-byte UTF-8 Chinese character
    raw_full = json.dumps(
        {"default_campus": "youyi", "default_buildings": ["教学西楼D座"]},
        ensure_ascii=False,
    ).encode("utf-8")
    cut = raw_full.index("教学".encode("utf-8")) + 1
    bad_utf8 = raw_full[:cut]
    with pytest.raises(UnicodeDecodeError):
        bad_utf8.decode("utf-8")

    # status on invalid UTF-8 courses.json returns ok JSON with schema_compatible=False and zero disk mutations
    isolated_paths.data_dir.mkdir(parents=True, exist_ok=True)
    isolated_paths.courses_file.write_bytes(bad_utf8)
    before_files = sorted(p.name for p in isolated_paths.data_dir.iterdir())
    assert run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend()) == EXIT_OK
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["ok"] is True
    assert st_out["data"]["caches"]["courses"]["exists"] is True
    assert st_out["data"]["caches"]["courses"]["schema_compatible"] is False
    assert sorted(p.name for p in isolated_paths.data_dir.iterdir()) == before_files
    assert isolated_paths.courses_file.read_bytes() == bad_utf8
    assert not isolated_paths.store_lock_file.exists()
    assert not isolated_paths.sync_state_file.exists()

    # auth logout succeeds on invalid UTF-8 courses.json, wiping profile and deleting keyring token
    tok = make_fake_jwt("2099000001", 4102444800, "BAD_UTF8_LO")
    kr1 = FakeCredentialBackend(initial_token=tok)
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("c1", encoding="utf-8")
    assert run_cli(["auth", "logout"], paths=isolated_paths, credential_backend=kr1) == EXIT_OK
    lo1 = json.loads(capsys.readouterr().out)
    assert lo1["ok"] is True and lo1["data"]["logged_out"] is True
    assert kr1.get_token() is None
    assert not isolated_paths.chrome_profile_dir.exists()
    assert not isolated_paths.courses_file.exists()
    st_lo1, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_lo1["logged_out"] is True

    # auth logout succeeds on invalid UTF-8 sync_state.json without traceback and preserves valid public catalog
    kr2 = FakeCredentialBackend(initial_token=tok)
    isolated_paths.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    (isolated_paths.chrome_profile_dir / "Cookies").write_text("c2", encoding="utf-8")
    atomic_write_json(
        isolated_paths.courses_file,
        {"schema_version": 1, "my_courses": None, "catalog": {"362": {}}},
        compact=True,
    )
    isolated_paths.sync_state_file.write_bytes(bad_utf8)
    assert run_cli(["auth", "logout"], paths=isolated_paths, credential_backend=kr2) == EXIT_OK
    lo2 = json.loads(capsys.readouterr().out)
    assert lo2["ok"] is True and lo2["data"]["logged_out"] is True
    assert kr2.get_token() is None
    assert not isolated_paths.chrome_profile_dir.exists()
    st_lo2, _ = load_sync_state(isolated_paths, allow_write=False)
    assert st_lo2["logged_out"] is True
    kept_courses = json.loads(isolated_paths.courses_file.read_text(encoding="utf-8"))
    assert kept_courses["my_courses"] is None and kept_courses["catalog"] == {"362": {}}

    # load_sync_state fail-closed reset also handles invalid UTF-8 sync_state.json
    isolated_paths.sync_state_file.write_bytes(bad_utf8)
    fc_state, fc_warns = load_sync_state(isolated_paths, allow_write=True)
    assert fc_state["logged_out"] is True and any("fail-closed" in w for w in fc_warns)

    # config set backs up corrupt UTF-8 config.json before writing and warns
    isolated_paths.config_file.write_bytes(bad_utf8)
    assert run_cli(["config", "set", "--ttl-all", "30"], paths=isolated_paths) == EXIT_OK
    cfg_ok = json.loads(capsys.readouterr().out)
    assert cfg_ok["ok"] is True and cfg_ok["data"]["ttl_all_minutes"] == 30
    assert any("config.json.bak" in w for w in cfg_ok["warnings"])
    bak_file = isolated_paths.data_dir / "config.json.bak"
    assert bak_file.read_bytes() == bad_utf8

    # config set aborts and preserves original corrupt config.json when backup fails
    bak_file.unlink()
    bak_file.mkdir()
    isolated_paths.config_file.write_bytes(bad_utf8)
    assert run_cli(["config", "set", "--ttl-all", "45"], paths=isolated_paths) == EXIT_INTERNAL_ERROR
    cfg_fail = json.loads(capsys.readouterr().out)
    assert cfg_fail["ok"] is False and cfg_fail["error_code"] == "INTERNAL_ERROR"
    assert isolated_paths.config_file.read_bytes() == bad_utf8
    bak_file.rmdir()

    # status exception paths (both AppError and unexpected Exception) never invoke record_recent_error
    record_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli_mod, "record_recent_error", lambda _p, diag: record_calls.append(diag))
    for injected_exc, expected_rc in (
        (UpstreamError("boom", stage="compute"), EXIT_UPSTREAM_ERROR),
        (RuntimeError("unexpected"), EXIT_INTERNAL_ERROR),
    ):
        monkeypatch.setattr(
            cli_mod,
            "cache_freshness_summary",
            lambda _p, exc=injected_exc: (_ for _ in ()).throw(exc),
        )
        rc_err = run_cli(["status"], paths=isolated_paths, credential_backend=FakeCredentialBackend())
        assert rc_err == expected_rc
        err_doc = json.loads(capsys.readouterr().out)
        assert err_doc["ok"] is False
    assert record_calls == []


def test_load_config_rechecks_under_lock_preventing_concurrent_backup_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Concurrent corrupt-config recoveries back up original bytes only once and preserve a racing `config set` update."""
    import threading

    import nwpu_campus.store as store_mod

    raw_full = json.dumps(
        {"default_campus": "youyi", "default_buildings": ["教学西楼D座"]},
        ensure_ascii=False,
    ).encode("utf-8")
    bad_utf8 = raw_full[: raw_full.index("教学".encode("utf-8")) + 1]

    def _mk_paths(name: str) -> AppPaths:
        d = tmp_path / f"{name}_data"
        c = tmp_path / f"{name}_cache"
        d.mkdir(parents=True, exist_ok=True)
        return AppPaths(d, c, True, True, "<custom-dir>", "<custom-dir>")

    # Case 1: two overlapping load_config calls on corrupt config -> only one backup; .bak keeps original corrupt bytes
    p1 = _mk_paths("two_loads")
    p1.config_file.write_bytes(bad_utf8)
    real_read = store_mod._read_raw_json
    real_backup = store_mod._backup_corrupt_config_unlocked
    barrier = threading.Barrier(2)
    backup_calls: list[int] = []
    initial_reads_seen = 0
    seen_lock = threading.Lock()

    def _sync_read_two(path: Path) -> tuple[bool, Any]:
        nonlocal initial_reads_seen
        try:
            return real_read(path)
        except json.JSONDecodeError:
            should_wait = False
            with seen_lock:
                if path == p1.config_file and initial_reads_seen < 2:
                    initial_reads_seen += 1
                    should_wait = True
            if should_wait:
                barrier.wait(timeout=5.0)
            raise

    def _spy_backup(paths: AppPaths) -> None:
        backup_calls.append(1)
        real_backup(paths)

    with monkeypatch.context() as mp:
        mp.setattr(store_mod, "_read_raw_json", _sync_read_two)
        mp.setattr(store_mod, "_backup_corrupt_config_unlocked", _spy_backup)
        results: list[tuple[dict[str, Any], list[str]]] = []
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                results.append(load_config(p1, allow_write=True))
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert errors == []
    assert len(results) == 2
    assert len(backup_calls) == 1
    assert sum(1 for _cfg, ws in results if any("config.json.bak" in w for w in ws)) == 1
    assert (p1.data_dir / "config.json.bak").read_bytes() == bad_utf8
    assert json.loads(p1.config_file.read_text(encoding="utf-8"))["ttl_all_minutes"] == 300

    # Case 2: load_config reads corrupt outside lock while `config set --ttl-all 37` holds lock & repairs -> 37 & original .bak preserved
    p2 = _mk_paths("race_set")
    p2.config_file.write_bytes(bad_utf8)
    load_saw_corrupt = threading.Event()
    set_holding_lock = threading.Event()
    backup_calls_2: list[int] = []

    def _spy_backup_set(paths: AppPaths) -> None:
        backup_calls_2.append(1)
        set_holding_lock.set()
        assert load_saw_corrupt.wait(timeout=5.0)
        real_backup(paths)

    def _read_notify_corrupt(path: Path) -> tuple[bool, Any]:
        try:
            return real_read(path)
        except json.JSONDecodeError:
            if path == p2.config_file and threading.current_thread().name == "load-thread":
                load_saw_corrupt.set()
            raise

    with monkeypatch.context() as mp:
        mp.setattr(store_mod, "_backup_corrupt_config_unlocked", _spy_backup_set)
        mp.setattr(store_mod, "_read_raw_json", _read_notify_corrupt)
        set_rc: list[int] = []
        load_res: list[tuple[dict[str, Any], list[str]]] = []
        race_errs: list[BaseException] = []

        def _run_set() -> None:
            try:
                set_rc.append(run_cli(["config", "set", "--ttl-all", "37"], paths=p2))
            except BaseException as exc:
                race_errs.append(exc)

        def _run_load() -> None:
            try:
                assert set_holding_lock.wait(timeout=5.0)
                load_res.append(load_config(p2, allow_write=True))
            except BaseException as exc:
                race_errs.append(exc)

        ts = threading.Thread(target=_run_set, name="set-thread")
        tl = threading.Thread(target=_run_load, name="load-thread")
        ts.start()
        tl.start()
        ts.join(timeout=5.0)
        tl.join(timeout=5.0)

    _ = capsys.readouterr()
    assert race_errs == []
    assert set_rc == [EXIT_OK]
    assert len(backup_calls_2) == 1
    assert len(load_res) == 1
    assert load_res[0][0]["ttl_all_minutes"] == 37
    assert load_res[0][1] == []
    assert (p2.data_dir / "config.json.bak").read_bytes() == bad_utf8
    assert json.loads(p2.config_file.read_text(encoding="utf-8"))["ttl_all_minutes"] == 37


