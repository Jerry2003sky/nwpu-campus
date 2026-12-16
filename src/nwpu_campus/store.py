"""Local JSON storage: atomic writes, raw-fact cache validation, pruning, and session guards.

Layer 2 (zero domain rules): config/sync_state use SCHEMA_VERSION; meta/rooms store raw upstream facts only.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from nwpu_campus.errors import (
    CAMPUS_TZ,
    AccountChangedError,
    AuthRequiredError,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths, FileLock, ensure_dir, now_campus, reap_orphan_chrome

# Separate schema versions so regenerable cache layout bumps never affect user/control files.
SCHEMA_VERSION = 1
META_SCHEMA_VERSION = 2
ROOMS_SCHEMA_VERSION = 2
BUS_SCHEMA_VERSION = 1
COURSES_SCHEMA_VERSION = 1

MAX_RECENT_ERRORS = 3
SEARCH_CACHE_TTL_DAYS = 7
SEARCH_CACHE_MAX_ENTRIES = 30

FORBIDDEN_DERIVED_ROOM_KEYS = frozenset(
    {
        "room_key",
        "display_name",
        "canonical_name",
        "floor",
        "tags",
        "zone",
        "wing",
        "is_lab",
        "non_study",
        "non_study_reason",
    }
)
FORBIDDEN_DERIVED_WEEK_KEYS = frozenset(
    {
        "week_of_semester",
        "start_date",
        "end_date",
        "semester_name",
        "week_num_source",
    }
)
FORBIDDEN_DERIVED_ENTRY_A_ROW_KEYS = FORBIDDEN_DERIVED_ROOM_KEYS | frozenset({"raw_name", "status", "free_units"})
FORBIDDEN_DERIVED_BUS_KEYS = frozenset(
    {
        "booking_status",
        "remaining",
        "open_at",
        "deadline_at",
        "departure_at",
        "origin_campus",
        "dest_campus",
        "stale",
        "closed_reason",
    }
)
FORBIDDEN_DERIVED_COURSE_KEYS = frozenset(
    {
        "campus_key",
        "room_join_key",
        "canonical_room",
        "canonical_building",
        "is_online",
        "start_time_resolved",
        "end_time_resolved",
    }
)
FORBIDDEN_DERIVED_CATALOG_ROW_KEYS = FORBIDDEN_DERIVED_COURSE_KEYS | frozenset(
    {
        "parsed_segments",
        "weekIndexes",
        "weekday",
        "start_unit",
        "end_unit",
        "floor",
        "zone",
    }
)
FORBIDDEN_DERIVED_CATALOG_BUILDING_KEYS = frozenset(
    {
        "parsed_rows",
        "unparsed_rows",
        "indexed_scope",
    }
)

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "default_campus": "changan",
    "default_buildings": [],
    "preferred_floors": [],
    "ttl_frequent_minutes": 90,
    "ttl_all_minutes": 300,
    "debounce_seconds": 15,
    "max_profile_mb": 200,
}

RECOGNIZED_CONFIG_KEYS = frozenset(DEFAULT_CONFIG.keys()) - {"schema_version"}


def default_sync_state(*, logged_out: bool = False, session_id: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "active_account_hash": None,
        "qr_account_hash": None,
        "profile_account_hash": None,
        "auth_mode": None,
        "logged_out": logged_out,
        "session_id": session_id,
        "verified_token_hash": None,
        "vacation_probe": {"rooms": {}},
        "youyi_season_checked_date": None,
        "recent_errors": [],
    }


def clear_auth_identity_state(
    state: dict[str, Any],
    *,
    logged_out: bool | None = None,
    clear_recent_errors: bool = False,
) -> None:
    """Clear auth ownership fields and rotate session_id in place, preserving per-caller semantics."""
    state["active_account_hash"] = None
    state["qr_account_hash"] = None
    state["profile_account_hash"] = None
    state["auth_mode"] = None
    state["verified_token_hash"] = None
    if logged_out is not None:
        state["logged_out"] = logged_out
    if clear_recent_errors:
        state["recent_errors"] = []
    state["session_id"] = str(uuid.uuid4())
    state["schema_version"] = SCHEMA_VERSION


def atomic_write_json(
    path: Path,
    data: dict[str, Any],
    *,
    secure: bool = True,
    compact: bool = False,
) -> None:
    """Atomically write JSON via temp file + fsync + os.replace (`compact=True` for bulk caches)."""
    ensure_dir(path.parent, secure=secure)
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_path = path.parent / tmp_name
    if compact:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        if secure and os.name != "nt":
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            fp_ctx = os.fdopen(fd, "w", encoding="utf-8")
        else:
            fp_ctx = open(tmp_path, "w", encoding="utf-8")
        with fp_ctx as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_raw_json(path: Path) -> tuple[bool, Any]:
    """Return (exists, parsed_json_or_sentinel). Raises JSONDecodeError on corrupt or non-UTF-8 JSON."""
    if not path.exists():
        return False, None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return True, json.load(fp)
    except UnicodeDecodeError as exc:
        raise json.JSONDecodeError("invalid UTF-8 bytes", "", exc.start) from exc


def _backup_corrupt_config_unlocked(paths: AppPaths) -> None:
    """Atomically copy corrupt config.json raw bytes to config.json.bak before overwriting. Caller holds store.lock."""
    bak = paths.data_dir / "config.json.bak"
    raw_bytes = paths.config_file.read_bytes()
    tmp_path = paths.data_dir / f".{bak.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        if os.name != "nt":
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            fp_ctx = os.fdopen(fd, "wb")
        else:
            fp_ctx = open(tmp_path, "wb")
        with fp_ctx as fp:
            fp.write(raw_bytes)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, bak)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sanitize_config_fields(raw: dict[str, Any]) -> dict[str, Any]:
    merged = dict(DEFAULT_CONFIG)
    campus = raw.get("default_campus")
    if isinstance(campus, str) and campus in ("changan", "youyi"):
        merged["default_campus"] = campus

    buildings = raw.get("default_buildings")
    if isinstance(buildings, list) and all(isinstance(x, str) for x in buildings):
        merged["default_buildings"] = list(buildings)

    pref_floors = raw.get("preferred_floors")
    if isinstance(pref_floors, list):
        merged["preferred_floors"] = list(
            dict.fromkeys(f for f in pref_floors if isinstance(f, int) and not isinstance(f, bool) and 1 <= f <= 30)
        )

    for int_key, lo, hi in (
        ("ttl_frequent_minutes", 5, 1440),
        ("ttl_all_minutes", 5, 1440),
        ("debounce_seconds", 0, 120),
        ("max_profile_mb", 50, 2048),
    ):
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
            merged[int_key] = val

    merged["schema_version"] = SCHEMA_VERSION
    return merged


def _config_needs_migration(raw: dict[str, Any]) -> bool:
    return (
        raw.get("schema_version") != SCHEMA_VERSION
        or any(k not in raw for k in DEFAULT_CONFIG)
        or any(k not in DEFAULT_CONFIG for k in raw)
    )


def load_config(
    paths: AppPaths,
    *,
    create_if_missing: bool = False,
    allow_write: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """Load config.json with lossless forward migration and corrupt-file .bak recovery."""
    warnings: list[str] = []
    if allow_write:
        warnings.extend(paths.check_writable_data_dir())

    if not paths.config_file.exists():
        cfg = dict(DEFAULT_CONFIG)
        if create_if_missing and allow_write:
            with FileLock(paths.store_lock_file, secure_parent=True):
                if not paths.config_file.exists():
                    atomic_write_json(paths.config_file, cfg)
                else:
                    try:
                        _, latest_raw = _read_raw_json(paths.config_file)
                        if isinstance(latest_raw, dict):
                            return _sanitize_config_fields(latest_raw), warnings
                    except (OSError, json.JSONDecodeError):
                        pass
        return cfg, warnings

    try:
        _, raw = _read_raw_json(paths.config_file)
        if not isinstance(raw, dict):
            raise ValueError("config root is not a JSON object")
    except (OSError, json.JSONDecodeError, ValueError):
        cfg = dict(DEFAULT_CONFIG)
        if not allow_write:
            warnings.append("config.json 损坏无法解析（当前为只读模式，未自动覆盖）。")
            return cfg, warnings

        with FileLock(paths.store_lock_file, secure_parent=True):
            # Re-read under store.lock so concurrent recovery or `config set` isn't clobbered.
            if not paths.config_file.exists():
                if create_if_missing:
                    atomic_write_json(paths.config_file, cfg)
                return cfg, warnings
            try:
                _, latest_raw = _read_raw_json(paths.config_file)
                if not isinstance(latest_raw, dict):
                    raise ValueError("config root is not a JSON object")
            except (OSError, json.JSONDecodeError, ValueError):
                try:
                    _backup_corrupt_config_unlocked(paths)
                except OSError:
                    warnings.append("config.json 损坏无法解析，且备份为 config.json.bak 失败，已保留原文件并暂用默认配置。")
                    return cfg, warnings
                atomic_write_json(paths.config_file, cfg)
                warnings.append("config.json 损坏无法解析，已备份为 config.json.bak 并重建默认配置。")
                return cfg, warnings

            migrated = _sanitize_config_fields(latest_raw)
            if _config_needs_migration(latest_raw):
                atomic_write_json(paths.config_file, migrated)
            return migrated, warnings

    migrated = _sanitize_config_fields(raw)
    if _config_needs_migration(raw) and allow_write:
        with FileLock(paths.store_lock_file, secure_parent=True):
            if paths.config_file.exists():
                try:
                    _, latest_raw = _read_raw_json(paths.config_file)
                    if isinstance(latest_raw, dict):
                        migrated = _sanitize_config_fields(latest_raw)
                        if _config_needs_migration(latest_raw):
                            atomic_write_json(paths.config_file, migrated)
                        return migrated, warnings
                except (OSError, json.JSONDecodeError):
                    pass
            atomic_write_json(paths.config_file, migrated)
    return migrated, warnings


def update_config(
    paths: AppPaths,
    mutator: Callable[[dict[str, Any]], tuple[dict[str, Any], list[str]]],
) -> tuple[dict[str, Any], list[str]]:
    """Atomically read, validate/mutate, and write config.json under a single store.lock."""
    warnings = paths.check_writable_data_dir()
    with FileLock(paths.store_lock_file, secure_parent=True):
        current: dict[str, Any] = dict(DEFAULT_CONFIG)
        corrupt_existing = False
        if paths.config_file.exists():
            try:
                _, raw = _read_raw_json(paths.config_file)
                if isinstance(raw, dict):
                    current = _sanitize_config_fields(raw)
                else:
                    corrupt_existing = True
            except json.JSONDecodeError:
                corrupt_existing = True
        updates, extra_warns = mutator(dict(current))
        for key, value in updates.items():
            if key in RECOGNIZED_CONFIG_KEYS:
                current[key] = value
        merged = _sanitize_config_fields(current)
        if corrupt_existing:
            _backup_corrupt_config_unlocked(paths)
            warnings.append("config.json 损坏无法解析，已备份为 config.json.bak 并基于默认配置写入新设置。")
        atomic_write_json(paths.config_file, merged)
        return merged, list(extra_warns) + warnings


def save_config(paths: AppPaths, updates: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    return update_config(paths, lambda _cur: (updates, []))


def clear_private_caches_unlocked(paths: AppPaths) -> None:
    """Delete account-scoped caches (bus.json and courses.json['my_courses']). Caller holds store.lock."""
    try:
        paths.bus_file.unlink(missing_ok=True)
    except OSError:
        pass
    if paths.courses_file.exists():
        keep_catalog: dict[str, Any] = {}
        keep_search_entries: dict[str, Any] = {}
        try:
            _, raw = _read_raw_json(paths.courses_file)
            if isinstance(raw, dict) and raw.get("schema_version") == COURSES_SCHEMA_VERSION:
                if validate_raw_courses_catalog(raw.get("catalog")):
                    keep_catalog = raw["catalog"]
                if validate_raw_search_cache(raw.get("search_cache")):
                    raw_sc = raw.get("search_cache")
                    if isinstance(raw_sc, dict) and isinstance(raw_sc.get("entries"), dict):
                        keep_search_entries = raw_sc["entries"]
        except (OSError, json.JSONDecodeError):
            keep_catalog = {}
            keep_search_entries = {}
        if keep_catalog or keep_search_entries:
            doc: dict[str, Any] = {
                "schema_version": COURSES_SCHEMA_VERSION,
                "my_courses": None,
                "catalog": keep_catalog,
            }
            if keep_search_entries:
                doc["search_cache"] = {"entries": keep_search_entries}
            atomic_write_json(paths.courses_file, doc, compact=True)
        else:
            try:
                paths.courses_file.unlink(missing_ok=True)
            except OSError:
                pass


def clear_public_caches_unlocked(paths: AppPaths) -> None:
    """Delete public regenerable caches. Caller holds store.lock."""
    for fpath in (paths.meta_file, paths.rooms_file, paths.courses_file):
        try:
            fpath.unlink(missing_ok=True)
        except OSError:
            pass


def clear_chrome_profile_unlocked(paths: AppPaths) -> None:
    """Reap any orphaned Chrome holding chrome-profile and strictly remove the directory. Caller holds browser.lock."""
    reap_orphan_chrome(paths.chrome_profile_dir)
    profile_dir = paths.chrome_profile_dir
    if not (profile_dir.exists() or profile_dir.is_symlink()):
        return
    exc_type: str | None = None
    try:
        if profile_dir.is_symlink() or profile_dir.is_file():
            profile_dir.unlink()
        else:
            shutil.rmtree(profile_dir)
    except FileNotFoundError:
        if not (profile_dir.exists() or profile_dir.is_symlink()):
            return
        exc_type = "FileNotFoundError"
    except OSError as exc:
        exc_type = type(exc).__name__
    if exc_type is not None or profile_dir.exists() or profile_dir.is_symlink():
        raise UpstreamError(
            "未能完整删除专用浏览器目录（可能被其他进程占用或权限不足），目录中可能仍有残留文件。",
            hint="请先手动关闭可能占用专用浏览器目录的后台进程或检查目录权限后重试。",
            stage="browser_launch",
            exception_type=exc_type or "OSError",
        ) from None


def _is_valid_opt_str(val: Any) -> bool:
    return val is None or isinstance(val, str)


def _upgrade_sync_state(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Attempt safe upgrade of an older sync_state.json; return None if uninterpretable."""
    ver = raw.get("schema_version")
    if not isinstance(ver, int) or isinstance(ver, bool):
        return None
    if ver > SCHEMA_VERSION:
        return None
    logged_out = raw.get("logged_out")
    if not isinstance(logged_out, bool):
        return None

    active_hash = raw.get("active_account_hash")
    qr_hash = raw.get("qr_account_hash")
    profile_hash = raw.get("profile_account_hash")
    auth_mode = raw.get("auth_mode")
    verified_hash = raw.get("verified_token_hash")

    if not all(_is_valid_opt_str(v) for v in (active_hash, qr_hash, profile_hash, auth_mode, verified_hash)):
        return None
    if auth_mode not in (None, "token", "qr"):
        return None

    if ver == SCHEMA_VERSION:
        vp = raw.get("vacation_probe") if isinstance(raw.get("vacation_probe"), dict) else {}
        vp_rooms = vp.get("rooms") if isinstance(vp.get("rooms"), dict) else {}
        recent = raw.get("recent_errors") if isinstance(raw.get("recent_errors"), list) else []
        session_id = raw.get("session_id") if isinstance(raw.get("session_id"), str) else None
        youyi_checked = raw.get("youyi_season_checked_date") if isinstance(raw.get("youyi_season_checked_date"), str) else None
        return {
            "schema_version": SCHEMA_VERSION,
            "active_account_hash": active_hash,
            "qr_account_hash": qr_hash,
            "profile_account_hash": profile_hash,
            "auth_mode": auth_mode,
            "logged_out": logged_out,
            "session_id": session_id,
            "verified_token_hash": verified_hash,
            "vacation_probe": {"rooms": dict(vp_rooms)},
            "youyi_season_checked_date": youyi_checked,
            "recent_errors": list(recent)[-MAX_RECENT_ERRORS:],
        }

    # Older schema: preserve logged_out & ownership, reset temp state, rotate session_id.
    return {
        "schema_version": SCHEMA_VERSION,
        "active_account_hash": active_hash,
        "qr_account_hash": qr_hash,
        "profile_account_hash": profile_hash,
        "auth_mode": auth_mode,
        "logged_out": logged_out,
        "session_id": str(uuid.uuid4()),
        "verified_token_hash": verified_hash,
        "vacation_probe": {"rooms": {}},
        "youyi_season_checked_date": None,
        "recent_errors": [],
    }


def _fail_closed_sync_state(paths: AppPaths, *, allow_write: bool) -> dict[str, Any]:
    """Fail-closed reset on corrupt/unreadable sync_state.json."""
    state = default_sync_state(logged_out=True, session_id=str(uuid.uuid4()))
    if allow_write:
        paths.check_writable_data_dir()
        paths.check_writable_cache_dir()
        with FileLock(paths.browser_lock_file, secure_parent=True):
            with FileLock(paths.store_lock_file, secure_parent=True):
                atomic_write_json(paths.sync_state_file, state)
                clear_private_caches_unlocked(paths)
                clear_chrome_profile_unlocked(paths)
    return state


def load_sync_state_with_status(
    paths: AppPaths,
    *,
    allow_write: bool = True,
) -> tuple[dict[str, Any], list[str], str | None]:
    """Load sync_state.json with upgrade or fail-closed recovery, returning `(state, warnings, recovery_reason)`."""
    warnings: list[str] = []
    if not paths.sync_state_file.exists():
        return default_sync_state(logged_out=False, session_id=None), warnings, None

    try:
        _, raw = _read_raw_json(paths.sync_state_file)
        if not isinstance(raw, dict):
            raise ValueError("sync_state root is not a JSON object")
    except (OSError, json.JSONDecodeError, ValueError):
        state = _fail_closed_sync_state(paths, allow_write=allow_write)
        if allow_write:
            warnings.append("sync_state.json 损坏或无法解析，已按 fail-closed 策略重置认证状态并尝试清理私有缓存与浏览器会话。")
        else:
            warnings.append("检测到 sync_state.json 损坏或无法解析（只读检查未改动本地文件与缓存），请重新登录。")
        return state, warnings, "corrupt"

    upgraded = _upgrade_sync_state(raw)
    if upgraded is None:
        state = _fail_closed_sync_state(paths, allow_write=allow_write)
        if allow_write:
            warnings.append("sync_state.json 版本格式无法安全迁移，已按 fail-closed 策略重置认证状态并尝试清理私有缓存与浏览器会话。")
        else:
            warnings.append("检测到 sync_state.json 版本格式无法安全迁移（只读检查未改动本地文件与缓存），请重新登录。")
        return state, warnings, "unmigratable"

    if raw.get("schema_version") != SCHEMA_VERSION and allow_write:
        warnings.extend(paths.check_writable_data_dir())
        with FileLock(paths.store_lock_file, secure_parent=True):
            atomic_write_json(paths.sync_state_file, upgraded)

    return upgraded, warnings, None


def load_sync_state(
    paths: AppPaths,
    *,
    allow_write: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """Load sync_state.json with upgrade or fail-closed recovery."""
    state, warnings, _ = load_sync_state_with_status(paths, allow_write=allow_write)
    return state, warnings


def read_sync_state_unlocked(paths: AppPaths) -> dict[str, Any]:
    """Read sync_state.json while caller already holds store.lock (no recursive lock)."""
    if not paths.sync_state_file.exists():
        return default_sync_state(logged_out=False, session_id=None)
    try:
        _, raw = _read_raw_json(paths.sync_state_file)
        if isinstance(raw, dict):
            upgraded = _upgrade_sync_state(raw)
            if upgraded is not None:
                return upgraded
    except (OSError, json.JSONDecodeError):
        pass
    return default_sync_state(logged_out=True, session_id=str(uuid.uuid4()))


def update_sync_state(
    paths: AppPaths,
    mutator: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Read-modify-write sync_state.json atomically under store.lock."""
    paths.check_writable_data_dir()
    with FileLock(paths.store_lock_file, secure_parent=True):
        state = read_sync_state_unlocked(paths)
        mutator(state)
        state["schema_version"] = SCHEMA_VERSION
        atomic_write_json(paths.sync_state_file, state)
        return state


def record_recent_error(paths: AppPaths, diagnostic_dict: dict[str, Any]) -> None:
    """Best-effort rolling append of sanitized diagnostic (max 3 entries, non-blocking)."""
    try:
        paths.check_writable_data_dir()
    except Exception:
        return
    try:
        with FileLock(paths.store_lock_file, blocking=False, secure_parent=True):
            state = read_sync_state_unlocked(paths)
            recent = list(state.get("recent_errors") or [])
            recent.append(diagnostic_dict)
            state["recent_errors"] = recent[-MAX_RECENT_ERRORS:]
            atomic_write_json(paths.sync_state_file, state)
    except Exception:
        pass


def check_commit_session_guard_unlocked(
    paths: AppPaths,
    started_account_hash: str | None,
    started_session_id: str | None,
) -> None:
    """Re-verify active_account_hash & session_id inside store.lock before committing private data."""
    state = read_sync_state_unlocked(paths)
    active = state.get("active_account_hash")
    if active is None or state.get("logged_out") is True:
        raise AuthRequiredError(
            "查询期间当前会话已退出登录，旧账号结果已丢弃且未写入磁盘。",
            hint="请运行 nwpu-campus auth login 重新登录。",
            stage="store_write",
            record_error=False,
        )
    if active != started_account_hash or state.get("session_id") != started_session_id:
        raise AccountChangedError(
            "查询期间账号已切换，旧账号结果已丢弃且未写入磁盘。",
            hint="请直接重试本次查询以获取当前账号的数据（无需重新登录）。",
            stage="store_write",
            record_error=False,
        )


def _is_valid_raw_entry_b_room(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    name = row.get("nameZh")
    if not isinstance(name, str) or not name.strip():
        return False
    if any(k in row for k in FORBIDDEN_DERIVED_ROOM_KEYS):
        return False
    return True


def _is_valid_raw_entry_a_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    name = row.get("classroomName")
    if not isinstance(name, str) or not name.strip():
        return False
    if any(k in row for k in FORBIDDEN_DERIVED_ENTRY_A_ROW_KEYS):
        return False
    return True


def validate_raw_meta(doc: Any) -> bool:
    """Validate raw-fact meta.json (v2); allows degraded campuses to avoid cold-start loops and rejects derived keys."""
    if not isinstance(doc, dict) or doc.get("schema_version") != META_SCHEMA_VERSION:
        return False
    synced_at = doc.get("synced_at")
    if not isinstance(synced_at, str) or not synced_at.strip():
        return False
    campuses = doc.get("campuses")
    if not isinstance(campuses, dict):
        return False

    for c_key, cm in campuses.items():
        if not isinstance(c_key, str) or not isinstance(cm, dict):
            return False
        if "rooms" in cm:
            return False
        buildings = cm.get("buildings")
        if not isinstance(buildings, list) or not all(isinstance(b, str) and b.strip() for b in buildings):
            return False
        jwxt_ids = cm.get("jwxt_building_ids")
        if not isinstance(jwxt_ids, dict) or not all(
            isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
            for k, v in jwxt_ids.items()
        ):
            return False
        weeks = cm.get("weeks")
        if not isinstance(weeks, list):
            return False
        for w in weeks:
            if not isinstance(w, dict) or any(k in w for k in FORBIDDEN_DERIVED_WEEK_KEYS):
                return False

        sched_verified = cm.get("schedule_verified")
        perm_denied = cm.get("jwxt_permission_denied")
        if not isinstance(sched_verified, bool) or not isinstance(perm_denied, bool):
            return False

        schedule = cm.get("schedule")
        if sched_verified:
            if not isinstance(schedule, dict):
                return False
            units = schedule.get("courseUnits")
            if not isinstance(units, list) or not units:
                return False
        else:
            if schedule is not None:
                return False

        rooms_by_bldg = cm.get("rooms_by_building")
        if not isinstance(rooms_by_bldg, dict):
            return False
        for bname, rlist in rooms_by_bldg.items():
            if not isinstance(bname, str) or not isinstance(rlist, list):
                return False
            if not all(_is_valid_raw_entry_b_room(r) for r in rlist):
                return False
    return True


def validate_raw_rooms(doc: Any) -> bool:
    """Shared write-time & read-time structural validator for raw-fact rooms.json (v2)."""
    if not isinstance(doc, dict) or doc.get("schema_version") != ROOMS_SCHEMA_VERSION:
        return False
    campuses = doc.get("campuses")
    if not isinstance(campuses, dict):
        return False

    for c_key, c_map in campuses.items():
        if not isinstance(c_key, str) or not isinstance(c_map, dict):
            return False
        for b_key, w_map in c_map.items():
            if not isinstance(b_key, str) or not isinstance(w_map, dict):
                return False
            for ws_key, w_rec in w_map.items():
                if not isinstance(ws_key, str) or not isinstance(w_rec, dict):
                    return False
                if any(k in w_rec for k in FORBIDDEN_DERIVED_WEEK_KEYS) or set(w_rec.keys()) != {"days"}:
                    return False
                days = w_rec.get("days")
                if not isinstance(days, dict):
                    return False
                for d_str, d_ent in days.items():
                    if not isinstance(d_str, str) or not isinstance(d_ent, dict):
                        return False
                    if "rooms" in d_ent:
                        return False
                    if not isinstance(d_ent.get("fetched_at"), str) or not isinstance(d_ent.get("source"), str):
                        return False
                    rows = d_ent.get("rows")
                    if not isinstance(rows, list) or not rows:
                        return False
                    if not all(_is_valid_raw_entry_a_row(r) for r in rows):
                        return False
    return True


def summarize_meta_flags(meta: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Derive `(jwxt_available, jwxt_permission_denied, metadata_degraded)` from per-campus raw meta."""
    if not isinstance(meta, dict):
        return False, False, True
    campuses = [cm for cm in (meta.get("campuses") or {}).values() if isinstance(cm, dict)]
    if not campuses:
        return False, False, True
    jwxt_available = any(cm.get("schedule_verified") is True for cm in campuses)
    jwxt_permission_denied = all(cm.get("jwxt_permission_denied") is True for cm in campuses)
    metadata_degraded = any(cm.get("schedule_verified") is not True for cm in campuses)
    return jwxt_available, jwxt_permission_denied, metadata_degraded


def load_meta(paths: AppPaths) -> dict[str, Any] | None:
    """Read and validate raw meta.json (v2). Missing, corrupt, or v1 cache cleanly returns None."""
    if not paths.meta_file.exists():
        return None
    try:
        _, raw = _read_raw_json(paths.meta_file)
    except (OSError, json.JSONDecodeError):
        return None
    return raw if validate_raw_meta(raw) else None


def save_meta(paths: AppPaths, meta_data: dict[str, Any]) -> None:
    """Self-validate raw meta.json (v2) with reader validator before persisting atomically."""
    paths.check_writable_data_dir()
    payload = dict(meta_data)
    payload["schema_version"] = META_SCHEMA_VERSION
    if not validate_raw_meta(payload):
        raise ValueError("Refusing to write meta.json that fails raw structural validation")
    with FileLock(paths.store_lock_file, secure_parent=True):
        atomic_write_json(paths.meta_file, payload, compact=False)


def load_rooms_cache(paths: AppPaths) -> dict[str, Any] | None:
    """Read and validate raw rooms.json (v2). Missing, corrupt, or v1 cache cleanly returns None."""
    if not paths.rooms_file.exists():
        return None
    try:
        _, raw = _read_raw_json(paths.rooms_file)
    except (OSError, json.JSONDecodeError):
        return None
    return raw if validate_raw_rooms(raw) else None


def read_raw_week_day_entry(
    week_rec: dict[str, Any] | None,
    day_date_str: str,
) -> tuple[list[dict[str, Any]] | None, str | None, str]:
    """Read a single day's raw Entry A rows + per-day fetched_at/source from a validated week record."""
    if not isinstance(week_rec, dict):
        return None, None, "idle-classroom"
    days = week_rec.get("days")
    if not isinstance(days, dict):
        return None, None, "idle-classroom"
    raw_day = days.get(day_date_str)
    if not isinstance(raw_day, dict):
        return None, None, "idle-classroom"

    rows = raw_day.get("rows")
    day_fetched = raw_day.get("fetched_at") if isinstance(raw_day.get("fetched_at"), str) else None
    day_source = str(raw_day.get("source") or "idle-classroom")
    if isinstance(rows, list) and rows and day_fetched and all(_is_valid_raw_entry_a_row(r) for r in rows):
        return rows, day_fetched, day_source
    return None, None, day_source


def _week_end_date(week_start_str: str) -> date | None:
    try:
        return date.fromisoformat(week_start_str) + timedelta(days=6)
    except ValueError:
        return None


def _resolve_prune_reference_date(
    today: date | None,
    summary_fetched: str | None,
    week_start_date: str,
) -> date:
    if today is not None:
        return today
    fetched_dt = parse_iso_dt(summary_fetched)
    if fetched_dt is not None:
        return fetched_dt.date()
    try:
        return date.fromisoformat(week_start_date)
    except ValueError:
        return now_campus().date()


def merge_rooms_building_week(
    paths: AppPaths,
    campus_key: str,
    building_key: str,
    week_start_date: str,
    week_record: dict[str, Any],
    *,
    today: date | None = None,
) -> None:
    """Atomically merge raw per-day Entry A rows into compact rooms.json (v2) and prune expired weeks."""
    paths.check_writable_data_dir()
    with FileLock(paths.store_lock_file, secure_parent=True):
        current = load_rooms_cache(paths)
        if current is None:
            current = {"schema_version": ROOMS_SCHEMA_VERSION, "campuses": {}}
        campuses = current["campuses"]
        campus_map = campuses.setdefault(campus_key, {})
        bldg_map = campus_map.setdefault(building_key, {})

        existing_week = bldg_map.get(week_start_date)
        merged_days: dict[str, Any] = {}

        if isinstance(existing_week, dict) and isinstance(existing_week.get("days"), dict):
            for d_str in list(existing_week["days"].keys()):
                if not isinstance(d_str, str):
                    continue
                d_rows, d_fetched, d_source = read_raw_week_day_entry(existing_week, d_str)
                if d_rows and d_fetched:
                    merged_days[d_str] = {
                        "fetched_at": d_fetched,
                        "source": d_source,
                        "rows": d_rows,
                    }

        new_fetched = week_record.get("fetched_at") if isinstance(week_record.get("fetched_at"), str) else None
        new_source = str(week_record.get("source") or "idle-classroom")
        incoming_days = week_record.get("days") if isinstance(week_record.get("days"), dict) else {}
        for d_str, raw_d in incoming_days.items():
            if not isinstance(d_str, str) or not isinstance(raw_d, dict):
                continue
            d_rows = raw_d.get("rows")
            d_fetched = raw_d.get("fetched_at") if isinstance(raw_d.get("fetched_at"), str) else new_fetched
            d_source = str(raw_d.get("source") or new_source)
            if isinstance(d_rows, list) and d_rows and d_fetched and all(_is_valid_raw_entry_a_row(r) for r in d_rows):
                merged_days[d_str] = {
                    "fetched_at": d_fetched,
                    "source": d_source,
                    "rows": d_rows,
                }

        day_timestamps = [
            entry["fetched_at"]
            for entry in merged_days.values()
            if isinstance(entry, dict) and isinstance(entry.get("fetched_at"), str)
        ]
        summary_fetched = max(day_timestamps) if day_timestamps else new_fetched

        if merged_days:
            bldg_map[week_start_date] = {"days": merged_days}
        else:
            bldg_map.pop(week_start_date, None)
            if not bldg_map:
                campus_map.pop(building_key, None)

        # Prune weeks older than 7d across all campuses, except peer buildings on the active write's campus/week.
        ref_today = _resolve_prune_reference_date(today, summary_fetched, week_start_date)
        cutoff = ref_today - timedelta(days=7)
        for c_key, c_map in list(campuses.items()):
            if not isinstance(c_map, dict):
                continue
            for b_key, w_map in list(c_map.items()):
                if not isinstance(w_map, dict):
                    continue
                for ws_key in list(w_map.keys()):
                    if c_key == campus_key and ws_key == week_start_date:
                        continue
                    end_d = _week_end_date(ws_key)
                    if end_d is not None and end_d < cutoff:
                        del w_map[ws_key]
                if not w_map:
                    del c_map[b_key]

        if not validate_raw_rooms(current):
            raise ValueError("Refusing to write rooms.json that fails raw structural validation")
        atomic_write_json(paths.rooms_file, current, compact=True)


def validate_raw_bus(doc: Any) -> bool:
    """Shared write-time & read-time structural validator for raw-fact bus.json (zero derived keys)."""
    if not isinstance(doc, dict) or doc.get("schema_version") != BUS_SCHEMA_VERSION:
        return False
    acc = doc.get("account_hash")
    if not isinstance(acc, str) or not acc.strip():
        return False

    routes = doc.get("routes")
    if routes is not None:
        if not isinstance(routes, dict):
            return False
        if not isinstance(routes.get("fetched_at"), str) or not isinstance(routes.get("source"), str):
            return False
        items = routes.get("items")
        if not isinstance(items, list) or any(
            not isinstance(it, dict) or any(k in it for k in FORBIDDEN_DERIVED_BUS_KEYS) for it in items
        ):
            return False
        res_days = routes.get("reservation_days")
        if res_days is not None and not isinstance(res_days, dict):
            return False

    trips = doc.get("trips")
    if not isinstance(trips, dict):
        return False
    for d_str, r_map in trips.items():
        if not isinstance(d_str, str) or not isinstance(r_map, dict):
            return False
        for r_id, block in r_map.items():
            if not isinstance(r_id, str) or not isinstance(block, dict):
                return False
            if not isinstance(block.get("fetched_at"), str) or not isinstance(block.get("source"), str):
                return False
            rows = block.get("rows")
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or any(k in row for k in FORBIDDEN_DERIVED_BUS_KEYS) for row in rows
            ):
                return False

    reservations = doc.get("reservations")
    if reservations is not None:
        if not isinstance(reservations, dict):
            return False
        if not isinstance(reservations.get("fetched_at"), str) or not isinstance(reservations.get("source"), str):
            return False
        rows = reservations.get("rows")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or any(k in row for k in FORBIDDEN_DERIVED_BUS_KEYS) for row in rows
        ):
            return False

    return True


def load_bus_cache(
    paths: AppPaths,
    *,
    expected_account_hash: str | None = None,
) -> dict[str, Any] | None:
    """Read and validate raw bus.json; returns None if missing, corrupt, incompatible, or wrong account."""
    if not paths.bus_file.exists():
        return None
    try:
        _, raw = _read_raw_json(paths.bus_file)
    except (OSError, json.JSONDecodeError):
        return None
    if not validate_raw_bus(raw):
        return None
    if expected_account_hash is not None and raw.get("account_hash") != expected_account_hash:
        return None
    return raw


def merge_bus_cache_unlocked(
    paths: AppPaths,
    account_hash: str,
    *,
    routes: dict[str, Any] | None = None,
    trip_updates: dict[str, dict[str, dict[str, Any]]] | None = None,
    reservations: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Merge raw bus sections into account-bound bus.json (indent=2) and prune past dates. Caller holds store.lock."""
    current = load_bus_cache(paths, expected_account_hash=account_hash)
    if current is None:
        current = {
            "schema_version": BUS_SCHEMA_VERSION,
            "account_hash": account_hash,
            "routes": None,
            "trips": {},
            "reservations": None,
        }
    else:
        current = {
            "schema_version": BUS_SCHEMA_VERSION,
            "account_hash": account_hash,
            "routes": current.get("routes"),
            "trips": {
                d: dict(rmap) for d, rmap in (current.get("trips") or {}).items() if isinstance(rmap, dict)
            },
            "reservations": current.get("reservations"),
        }

    if routes is not None:
        current["routes"] = routes
    if trip_updates:
        for d_str, r_map in trip_updates.items():
            slot = current["trips"].setdefault(d_str, {})
            for r_id, block in r_map.items():
                slot[r_id] = block
    if reservations is not None:
        current["reservations"] = reservations

    ref_today = today if today is not None else now_campus().date()
    cutoff = ref_today - timedelta(days=1)
    updated_dates = set((trip_updates or {}).keys())
    for d_str in list(current["trips"].keys()):
        if d_str in updated_dates:
            continue
        try:
            d_obj = date.fromisoformat(d_str)
        except ValueError:
            del current["trips"][d_str]
            continue
        if d_obj < cutoff:
            del current["trips"][d_str]

    if not validate_raw_bus(current):
        raise ValueError("Refusing to write bus.json that fails raw structural validation")
    atomic_write_json(paths.bus_file, current, compact=False)
    return current


def _is_valid_opt_number(val: Any) -> bool:
    return val is None or (isinstance(val, (int, float)) and not isinstance(val, bool))


def _is_valid_raw_catalog_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    if any(k in row for k in FORBIDDEN_DERIVED_CATALOG_ROW_KEYS):
        return False
    cname = row.get("courseName")
    if not isinstance(cname, str):
        return False
    teachers = row.get("teachers")
    if teachers is not None and (not isinstance(teachers, list) or any(not isinstance(t, str) for t in teachers)):
        return False
    dtp = row.get("dateTimePlaceText")
    if dtp is not None and not isinstance(dtp, str):
        return False
    for opt_str_key in ("code", "courseCode", "campus", "openDepartment", "courseType", "examMode", "teachLang"):
        if not _is_valid_opt_str(row.get(opt_str_key)):
            return False
    if not _is_valid_opt_number(row.get("credits")) or not _is_valid_opt_number(row.get("totalHours")):
        return False
    return True


def _is_valid_raw_catalog_building(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    if any(k in block for k in FORBIDDEN_DERIVED_CATALOG_BUILDING_KEYS):
        return False
    if not isinstance(block.get("complete"), bool):
        return False
    synced_at = block.get("synced_at")
    if not isinstance(synced_at, str) or not synced_at.strip():
        return False
    total_rows = block.get("total_rows")
    if not isinstance(total_rows, int) or isinstance(total_rows, bool) or total_rows < 0:
        return False
    rows = block.get("rows")
    if not isinstance(rows, list):
        return False
    return all(_is_valid_raw_catalog_row(r) for r in rows)


def validate_raw_courses_catalog(catalog: Any) -> bool:
    """Validate public `catalog` subtree of courses.json independently from `my_courses` (zero derived keys)."""
    if not isinstance(catalog, dict):
        return False
    for sem_id, sem_block in catalog.items():
        if not isinstance(sem_id, str) or not sem_id.strip() or not isinstance(sem_block, dict):
            return False
        for key, val in sem_block.items():
            if not isinstance(key, str) or not key.strip():
                return False
            if key == "semester":
                if not isinstance(val, dict):
                    return False
                if any(k in val for k in FORBIDDEN_DERIVED_COURSE_KEYS):
                    return False
                sid = val.get("id")
                if sid is not None and (not isinstance(sid, int) or isinstance(sid, bool)):
                    return False
                continue
            if not isinstance(val, dict):
                return False
            for bldg_key, bldg_block in val.items():
                if not isinstance(bldg_key, str) or not bldg_key.strip():
                    return False
                if not _is_valid_raw_catalog_building(bldg_block):
                    return False
    return True


def validate_raw_my_courses(mc: Any) -> bool:
    """Validate private `my_courses` subtree strictly by source (`jwxt` vs `axxt`), zero derived keys."""
    if not isinstance(mc, dict):
        return False
    acc = mc.get("account_hash")
    if not isinstance(acc, str) or not acc.strip():
        return False
    if not isinstance(mc.get("fetched_at"), str) or not mc["fetched_at"].strip():
        return False
    source = mc.get("source")
    if source not in ("jwxt", "axxt"):
        return False
    if not isinstance(mc.get("semester"), dict):
        return False

    sems = mc.get("semesters")
    jwxt_acts = mc.get("jwxt_activities")
    axxt_weeks = mc.get("axxt_weeks")
    axxt_by_week = mc.get("axxt_items_by_week")

    if source == "jwxt":
        if not isinstance(sems, list) or any(not isinstance(s, dict) for s in sems):
            return False
        if not isinstance(jwxt_acts, list) or any(
            not isinstance(a, dict) or any(k in a for k in FORBIDDEN_DERIVED_COURSE_KEYS) for a in jwxt_acts
        ):
            return False
        if axxt_weeks is not None or axxt_by_week is not None:
            return False
        return True

    if not isinstance(sems, list) or any(not isinstance(s, str) for s in sems):
        return False
    if jwxt_acts is not None:
        return False
    if not isinstance(axxt_weeks, list) or any(not isinstance(w, dict) for w in axxt_weeks):
        return False
    if not isinstance(axxt_by_week, dict):
        return False
    for wk_key, entry in axxt_by_week.items():
        if not isinstance(wk_key, str) or not isinstance(entry, dict):
            return False
        wk_fetched = entry.get("fetched_at")
        items = entry.get("items")
        if not isinstance(wk_fetched, str) or not wk_fetched.strip() or not isinstance(items, list):
            return False
        if any(not isinstance(it, dict) or any(k in it for k in FORBIDDEN_DERIVED_COURSE_KEYS) for it in items):
            return False
    return True


def validate_raw_search_cache(search_cache: Any) -> bool:
    """Validate public `search_cache` subtree of courses.json independently (optional for backward compat)."""
    if search_cache is None:
        return True
    if not isinstance(search_cache, dict):
        return False
    entries = search_cache.get("entries")
    if not isinstance(entries, dict):
        return False
    for key, ent in entries.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(ent, dict):
            return False
        sem_id = ent.get("semester_id")
        if not isinstance(sem_id, int) or isinstance(sem_id, bool) or sem_id <= 0:
            return False
        sem_meta = ent.get("semester")
        if sem_meta is not None:
            if not isinstance(sem_meta, dict) or any(k in sem_meta for k in FORBIDDEN_DERIVED_COURSE_KEYS):
                return False
        fetched_at = ent.get("fetched_at")
        if not isinstance(fetched_at, str) or not fetched_at.strip():
            return False
        total_rows = ent.get("total_rows")
        if not isinstance(total_rows, int) or isinstance(total_rows, bool) or total_rows < 0:
            return False
        rows = ent.get("rows")
        if not isinstance(rows, list) or not all(_is_valid_raw_catalog_row(r) for r in rows):
            return False
    return True


def validate_raw_courses(doc: Any) -> bool:
    """Shared write-time & read-time structural validator for raw-fact courses.json (zero derived keys)."""
    if not isinstance(doc, dict) or doc.get("schema_version") != COURSES_SCHEMA_VERSION:
        return False
    if not validate_raw_courses_catalog(doc.get("catalog")):
        return False
    if not validate_raw_search_cache(doc.get("search_cache")):
        return False
    mc = doc.get("my_courses")
    return mc is None or validate_raw_my_courses(mc)


def _load_courses_raw_parts(
    paths: AppPaths,
    *,
    include_search_cache: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], bool]:
    if not paths.courses_file.exists():
        return None, {}, {}, False
    try:
        _, raw = _read_raw_json(paths.courses_file)
    except (OSError, json.JSONDecodeError):
        return None, {}, {}, False
    if not isinstance(raw, dict) or raw.get("schema_version") != COURSES_SCHEMA_VERSION:
        return None, {}, {}, False
    raw_cat = raw.get("catalog")
    catalog = dict(raw_cat) if validate_raw_courses_catalog(raw_cat) else {}
    raw_mc = raw.get("my_courses")
    my_courses = raw_mc if validate_raw_my_courses(raw_mc) else None
    search_entries: dict[str, Any] = {}
    if include_search_cache:
        raw_sc = raw.get("search_cache")
        if isinstance(raw_sc, dict) and validate_raw_search_cache(raw_sc):
            search_entries = dict(raw_sc.get("entries") or {})
    return my_courses, catalog, search_entries, True


def load_courses_all_parts(paths: AppPaths) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], bool]:
    """Independently load valid `(my_courses, catalog, search_cache_entries, version_ok)` without cross-corruption."""
    return _load_courses_raw_parts(paths, include_search_cache=True)


def load_courses_parts(paths: AppPaths) -> tuple[dict[str, Any] | None, dict[str, Any], bool]:
    """Independently load valid `(my_courses, catalog, version_ok)` without validating `search_cache`."""
    my_courses, catalog, _search_entries, ver_ok = _load_courses_raw_parts(paths, include_search_cache=False)
    return my_courses, catalog, ver_ok


def load_courses_cache(paths: AppPaths) -> dict[str, Any] | None:
    """Read and validate raw courses.json; returns None if missing, corrupt, or incompatible."""
    if not paths.courses_file.exists():
        return None
    try:
        _, raw = _read_raw_json(paths.courses_file)
    except (OSError, json.JSONDecodeError):
        return None
    return raw if validate_raw_courses(raw) else None


def merge_my_courses_unlocked(
    paths: AppPaths,
    my_courses_block: dict[str, Any],
    *,
    merge_axxt_weeks: bool = True,
) -> dict[str, Any]:
    """Atomically update `my_courses` in compact courses.json under store.lock, preserving `catalog`, `search_cache`, and sibling axxt weeks."""
    existing_mc, existing_catalog, existing_search_entries, _ver_ok = load_courses_all_parts(paths)
    final_mc = dict(my_courses_block)

    if (
        merge_axxt_weeks
        and final_mc.get("source") == "axxt"
        and existing_mc is not None
        and existing_mc.get("source") == "axxt"
        and existing_mc.get("account_hash") == final_mc.get("account_hash")
        and (existing_mc.get("semester") or {}).get("name") == (final_mc.get("semester") or {}).get("name")
    ):
        merged_by_week: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (existing_mc.get("axxt_items_by_week") or {}).items()
        }
        incoming_by_week = final_mc.get("axxt_items_by_week") or {}
        for wk_key, entry in incoming_by_week.items():
            if wk_key in merged_by_week:
                ext_dt = parse_iso_dt(merged_by_week[wk_key].get("fetched_at"))
                inc_dt = parse_iso_dt(entry.get("fetched_at"))
                if ext_dt is not None and inc_dt is not None and inc_dt < ext_dt:
                    continue
            merged_by_week[wk_key] = dict(entry)
        final_mc["axxt_items_by_week"] = merged_by_week

        # Keep newer week calendar / semester list when an older concurrent request commits late.
        ext_top_dt = parse_iso_dt(existing_mc.get("fetched_at"))
        inc_top_dt = parse_iso_dt(final_mc.get("fetched_at"))
        if ext_top_dt is not None and inc_top_dt is not None and inc_top_dt < ext_top_dt:
            final_mc["axxt_weeks"] = existing_mc.get("axxt_weeks")
            final_mc["semesters"] = existing_mc.get("semesters")

        ts_candidates = [final_mc["fetched_at"]] + [
            str(ent["fetched_at"]) for ent in merged_by_week.values() if isinstance(ent.get("fetched_at"), str)
        ]
        parsed_pairs = [(parse_iso_dt(ts), ts) for ts in ts_candidates]
        valid_pairs = [(dt, ts) for dt, ts in parsed_pairs if dt is not None]
        if valid_pairs:
            final_mc["fetched_at"] = max(valid_pairs, key=lambda pair: pair[0])[1]

    doc: dict[str, Any] = {
        "schema_version": COURSES_SCHEMA_VERSION,
        "my_courses": final_mc,
        "catalog": existing_catalog,
    }
    if existing_search_entries:
        doc["search_cache"] = {"entries": existing_search_entries}
    if not validate_raw_courses(doc):
        raise ValueError("Refusing to write courses.json that fails raw structural validation")
    atomic_write_json(paths.courses_file, doc, compact=True)
    return doc


def merge_catalog_building(
    paths: AppPaths,
    semester_id: int | str,
    campus_key: str,
    building_key: str,
    building_block: dict[str, Any],
    *,
    semester_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically commit one completed building's raw catalog rows under store.lock, preserving `my_courses`."""
    paths.check_writable_data_dir()
    sem_key = str(semester_id).strip()
    if not sem_key:
        raise ValueError("semester_id must be non-empty")

    with FileLock(paths.store_lock_file, secure_parent=True):
        existing_mc, existing_catalog, existing_search_entries, _ver_ok = load_courses_all_parts(paths)
        catalog: dict[str, Any] = {
            sk: {
                ck: (dict(cv) if isinstance(cv, dict) else cv)
                for ck, cv in sb.items()
            }
            for sk, sb in existing_catalog.items()
            if isinstance(sb, dict)
        }
        sem_block = catalog.setdefault(sem_key, {})
        if isinstance(semester_meta, dict) and semester_meta:
            merged_sem = dict(sem_block.get("semester")) if isinstance(sem_block.get("semester"), dict) else {}
            for k, v in semester_meta.items():
                if v is not None and (not isinstance(v, str) or v.strip()):
                    merged_sem[k] = v
            if merged_sem:
                sem_block["semester"] = merged_sem
        campus_map = sem_block.setdefault(campus_key, {})
        campus_map[building_key] = dict(building_block)

        doc: dict[str, Any] = {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": existing_mc,
            "catalog": catalog,
        }
        if existing_search_entries:
            doc["search_cache"] = {"entries": existing_search_entries}
        if not validate_raw_courses(doc):
            raise ValueError("Refusing to write courses.json that fails raw structural validation")
        atomic_write_json(paths.courses_file, doc, compact=True)
        return doc


def merge_search_cache(
    paths: AppPaths,
    entry_key: str,
    entry_block: dict[str, Any],
    *,
    now: datetime | None = None,
    ttl_days: int = SEARCH_CACHE_TTL_DAYS,
    max_entries: int = SEARCH_CACHE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Atomically commit one raw course-search result under store.lock with TTL and size eviction."""
    paths.check_writable_data_dir()
    if not isinstance(entry_key, str) or not entry_key.strip():
        raise ValueError("entry_key must be non-empty")
    ref_now = now if now is not None else now_campus()
    cutoff = ref_now - timedelta(days=max(1, ttl_days))

    with FileLock(paths.store_lock_file, secure_parent=True):
        existing_mc, existing_catalog, existing_entries, _ver_ok = load_courses_all_parts(paths)
        entries: dict[str, dict[str, Any]] = {}
        for k, v in existing_entries.items():
            if not isinstance(v, dict):
                continue
            dt = parse_iso_dt(v.get("fetched_at"))
            if dt is None or dt < cutoff:
                continue
            entries[k] = dict(v)

        entries[entry_key] = dict(entry_block)

        if len(entries) > max(1, max_entries):
            def _sort_key(item: tuple[str, dict[str, Any]]) -> tuple[int, float]:
                k, val = item
                dt = parse_iso_dt(val.get("fetched_at"))
                return (1 if k == entry_key else 0, dt.timestamp() if dt is not None else 0.0)

            ordered = sorted(entries.items(), key=_sort_key, reverse=True)
            entries = dict(ordered[: max(1, max_entries)])

        doc: dict[str, Any] = {
            "schema_version": COURSES_SCHEMA_VERSION,
            "my_courses": existing_mc,
            "catalog": existing_catalog,
            "search_cache": {"entries": entries},
        }
        if not validate_raw_courses(doc):
            raise ValueError("Refusing to write courses.json that fails raw structural validation")
        atomic_write_json(paths.courses_file, doc, compact=True)
        return doc


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CAMPUS_TZ)
        return dt.astimezone(CAMPUS_TZ)
    except ValueError:
        return None


def is_vacation_probe_cooled_down(
    state: dict[str, Any],
    campus_key: str,
    *,
    now: datetime | None = None,
    cooldown_days: int = 7,
) -> bool:
    vp = state.get("vacation_probe")
    if not isinstance(vp, dict):
        return False
    rooms_vp = vp.get("rooms")
    if not isinstance(rooms_vp, dict):
        return False
    last_ts = parse_iso_dt(rooms_vp.get(campus_key))
    if last_ts is None:
        return False
    current = now if now is not None else now_campus()
    return (current - last_ts) < timedelta(days=cooldown_days)


def mark_vacation_probe(paths: AppPaths, campus_key: str, *, now: datetime | None = None) -> None:
    ts = (now if now is not None else now_campus()).isoformat(timespec="seconds")

    def _mutate(st: dict[str, Any]) -> None:
        vp = st.setdefault("vacation_probe", {})
        if not isinstance(vp, dict):
            vp = {}
            st["vacation_probe"] = vp
        rooms_vp = vp.setdefault("rooms", {})
        if not isinstance(rooms_vp, dict):
            rooms_vp = {}
            vp["rooms"] = rooms_vp
        rooms_vp[campus_key] = ts

    update_sync_state(paths, _mutate)


def cache_freshness_summary(paths: AppPaths) -> dict[str, Any]:
    """Read-only offline inspection of cache files for `nwpu-campus status` (never writes disk)."""
    summary: dict[str, Any] = {}

    meta = load_meta(paths)
    if meta is not None:
        jwxt_avail, _perm_denied, meta_degraded = summarize_meta_flags(meta)
        summary["meta"] = {
            "exists": True,
            "schema_compatible": True,
            "synced_at": meta.get("synced_at"),
            "metadata_degraded": meta_degraded,
            "jwxt_available": jwxt_avail,
        }
    else:
        meta_exists = paths.meta_file.exists()
        meta_info: dict[str, Any] = {"exists": meta_exists, "synced_at": None}
        if meta_exists:
            meta_info["schema_compatible"] = False
        summary["meta"] = meta_info

    rooms = load_rooms_cache(paths)
    if rooms is not None and isinstance(rooms.get("campuses"), dict):
        latest: str | None = None
        building_count = 0
        for bldgs in rooms["campuses"].values():
            if not isinstance(bldgs, dict):
                continue
            for weeks in bldgs.values():
                if not isinstance(weeks, dict):
                    continue
                if weeks:
                    building_count += 1
                for rec in weeks.values():
                    if not isinstance(rec, dict):
                        continue
                    days = rec.get("days")
                    if isinstance(days, dict):
                        for d_entry in days.values():
                            if isinstance(d_entry, dict) and isinstance(d_entry.get("fetched_at"), str):
                                if latest is None or d_entry["fetched_at"] > latest:
                                    latest = d_entry["fetched_at"]
        summary["rooms"] = {
            "exists": True,
            "schema_compatible": True,
            "cached_buildings": building_count,
            "latest_fetched_at": latest,
        }
    else:
        rooms_exists = paths.rooms_file.exists()
        rooms_info: dict[str, Any] = {
            "exists": rooms_exists,
            "cached_buildings": 0,
            "latest_fetched_at": None,
        }
        if rooms_exists:
            rooms_info["schema_compatible"] = False
        summary["rooms"] = rooms_info

    bus_doc = load_bus_cache(paths)
    if bus_doc is not None:
        latest_bus: str | None = None
        routes_blk = bus_doc.get("routes")
        if isinstance(routes_blk, dict) and isinstance(routes_blk.get("fetched_at"), str):
            latest_bus = routes_blk["fetched_at"]
        res_blk = bus_doc.get("reservations")
        if isinstance(res_blk, dict) and isinstance(res_blk.get("fetched_at"), str):
            if latest_bus is None or res_blk["fetched_at"] > latest_bus:
                latest_bus = res_blk["fetched_at"]
        trips_map = bus_doc.get("trips") if isinstance(bus_doc.get("trips"), dict) else {}
        for r_map in trips_map.values():
            if not isinstance(r_map, dict):
                continue
            for blk in r_map.values():
                if isinstance(blk, dict) and isinstance(blk.get("fetched_at"), str):
                    if latest_bus is None or blk["fetched_at"] > latest_bus:
                        latest_bus = blk["fetched_at"]
        summary["bus"] = {
            "exists": True,
            "schema_compatible": True,
            "cached_dates": len(trips_map),
            "updated_at": latest_bus,
        }
    else:
        bus_exists = paths.bus_file.exists()
        bus_info: dict[str, Any] = {"exists": bus_exists, "updated_at": None}
        if bus_exists:
            bus_info["schema_compatible"] = False
        summary["bus"] = bus_info

    if paths.courses_file.exists():
        raw_courses: Any = None
        try:
            _, raw_courses = _read_raw_json(paths.courses_file)
        except (OSError, json.JSONDecodeError):
            raw_courses = None
        if isinstance(raw_courses, dict) and raw_courses.get("schema_version") == COURSES_SCHEMA_VERSION:
            catalog_ok = validate_raw_courses_catalog(raw_courses.get("catalog"))
            raw_mc = raw_courses.get("my_courses")
            mc_ok = raw_mc is None or validate_raw_my_courses(raw_mc)
            raw_sc = raw_courses.get("search_cache")
            sc_ok = validate_raw_search_cache(raw_sc)
            sc_entries = raw_sc.get("entries") if (isinstance(raw_sc, dict) and sc_ok and isinstance(raw_sc.get("entries"), dict)) else {}
            mc = raw_mc if (isinstance(raw_mc, dict) and mc_ok) else None
            catalog = raw_courses["catalog"] if catalog_ok else {}
            catalog_complete_buildings = 0
            catalog_latest: str | None = None
            for sem_block in catalog.values():
                if not isinstance(sem_block, dict):
                    continue
                for ck, c_map in sem_block.items():
                    if ck == "semester" or not isinstance(c_map, dict):
                        continue
                    for b_blk in c_map.values():
                        if isinstance(b_blk, dict) and b_blk.get("complete") is True:
                            catalog_complete_buildings += 1
                            st = b_blk.get("synced_at")
                            if isinstance(st, str) and (catalog_latest is None or st > catalog_latest):
                                catalog_latest = st
            summary["courses"] = {
                "exists": True,
                "schema_compatible": catalog_ok and mc_ok and sc_ok,
                "my_courses_compatible": mc_ok,
                "catalog_compatible": catalog_ok,
                "search_cache_compatible": sc_ok,
                "has_my_courses": isinstance(mc, dict),
                "source": mc.get("source") if isinstance(mc, dict) else None,
                "catalog_semesters": len(catalog),
                "catalog_complete_buildings": catalog_complete_buildings,
                "catalog_updated_at": catalog_latest,
                "search_cache_entries": len(sc_entries),
                "updated_at": mc.get("fetched_at") if isinstance(mc, dict) else None,
            }
        else:
            summary["courses"] = {
                "exists": True,
                "schema_compatible": False,
                "my_courses_compatible": False,
                "catalog_compatible": False,
                "search_cache_compatible": False,
                "catalog_semesters": 0,
                "catalog_complete_buildings": 0,
                "catalog_updated_at": None,
                "search_cache_entries": 0,
                "updated_at": None,
            }
    else:
        summary["courses"] = {"exists": False, "updated_at": None}
    return summary
