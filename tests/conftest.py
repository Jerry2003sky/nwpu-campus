"""Shared mock fixtures and isolated tmp_path helpers (never touches real Keychain or user dirs)."""

from __future__ import annotations

import base64
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from nwpu_campus import auth as auth_mod
from nwpu_campus.campus import BUILTIN_BUILDINGS, BUILTIN_SCHEDULES
from nwpu_campus.errors import CAMPUS_TZ
from nwpu_campus.paths import AppPaths, resolve_paths
from nwpu_campus.store import META_SCHEMA_VERSION


def collect_all_dict_keys(obj: Any) -> set[str]:
    """Recursively collect every string dict key in a nested JSON structure."""
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                out.add(k)
            out |= collect_all_dict_keys(v)
    elif isinstance(obj, list):
        for it in obj:
            out |= collect_all_dict_keys(it)
    return out


def make_fake_jwt(sub: str, exp: int, sig: str = "FAKE_SIG") -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": exp}).encode()).decode().rstrip("=")
    return f"{header}.{payload}.{sig}"


class FakeCredentialBackend:
    name = "fake-keyring"

    def __init__(self, initial_token: str | None = None) -> None:
        self.token = initial_token
        self.set_calls: list[str] = []
        self.delete_calls: int = 0

    def get_token(self) -> str | None:
        return self.token

    def set_token(self, token: str) -> None:
        self.token = token
        self.set_calls.append(token)

    def delete_token(self) -> None:
        self.token = None
        self.delete_calls += 1


class FakeTransport:
    """In-memory fake for Entry A & Entry B browser fetch()."""

    def __init__(
        self,
        *,
        entry_a_get: dict[str, Any] | None = None,
        entry_a_batch: dict[str, dict[str, Any]] | None = None,
        entry_b_get: dict[str, Any] | None = None,
        entry_b_post: Any = None,
        entry_a_batch_error: Exception | None = None,
        entry_b_error: Exception | None = None,
    ) -> None:
        self.warnings: list[str] = []
        self._entry_a_get = entry_a_get or {}
        self._entry_a_batch = entry_a_batch or {}
        self._entry_b_get = entry_b_get or {}
        self._entry_b_post = entry_b_post
        self._entry_a_batch_error = entry_a_batch_error
        self._entry_b_error = entry_b_error
        self.calls: list[tuple[str, Any]] = []

    def __enter__(self) -> FakeTransport:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def entry_a_get_json(self, path: str, *, params: dict[str, Any] | None = None, endpoint_template: str) -> Any:
        self.calls.append(("entry_a_get", endpoint_template, path))
        if endpoint_template in self._entry_a_get:
            val = self._entry_a_get[endpoint_template]
            return val(path, params) if callable(val) else val
        if path in self._entry_a_get:
            val = self._entry_a_get[path]
            return val(path, params) if callable(val) else val
        raise AssertionError(f"Unexpected entry_a_get call: {endpoint_template} {path}")

    def entry_a_fetch_classrooms_concurrent(
        self, tasks: list[dict[str, Any]], *, concurrency: int = 6
    ) -> dict[str, dict[str, Any]]:
        self.calls.append(("entry_a_batch", [t["building"] for t in tasks]))
        if self._entry_a_batch_error is not None:
            raise self._entry_a_batch_error
        return {t["building"]: self._entry_a_batch.get(t["building"], {"ok": False, "error_code": "UPSTREAM_ERROR"}) for t in tasks}

    def entry_b_get_json(self, path: str, *, params: dict[str, Any] | None = None, endpoint_template: str) -> Any:
        self.calls.append(("entry_b_get", endpoint_template, params))
        if self._entry_b_error is not None:
            raise self._entry_b_error
        if endpoint_template in self._entry_b_get:
            val = self._entry_b_get[endpoint_template]
            return val(path, params) if callable(val) else val
        raise AssertionError(f"Unexpected entry_b_get call: {endpoint_template}")

    def entry_b_post_json(self, path: str, *, payload: dict[str, Any], endpoint_template: str) -> Any:
        self.calls.append(("entry_b_post", endpoint_template, payload))
        if self._entry_b_error is not None:
            raise self._entry_b_error
        if callable(self._entry_b_post):
            return self._entry_b_post(payload)
        return self._entry_b_post


@pytest.fixture
def isolated_paths(tmp_path: Path) -> AppPaths:
    data_dir = tmp_path / "data"
    cache_dir = tmp_path / "cache"
    return resolve_paths(
        env={
            "NWPU_CAMPUS_DATA_DIR": str(data_dir),
            "NWPU_CAMPUS_CACHE_DIR": str(cache_dir),
        }
    )


def make_raw_b_room(
    name_zh: str,
    *,
    seats: int | None = 120,
    enabled: bool | None = True,
    virtual: bool | None = False,
    experiment: bool | None = False,
    room_id: int | None = None,
) -> dict[str, Any]:
    """Build a raw Entry B `get-rooms` fact dict (zero derived keys)."""
    rec: dict[str, Any] = {
        "nameZh": name_zh,
        "seatsForLesson": seats,
        "enabled": enabled,
        "virtual": virtual,
        "experiment": experiment,
    }
    if room_id is not None:
        rec["id"] = room_id
    return rec


def make_sample_meta(
    *,
    jwxt_available: bool = True,
    jwxt_permission_denied: bool | None = None,
    schedule_verified: bool | None = True,
    changan_rooms_by_building: dict[str, list[dict[str, Any]]] | None = None,
    youyi_rooms_by_building: dict[str, list[dict[str, Any]]] | None = None,
    raw_weeks: list[dict[str, Any]] | None = None,
    start_date: str | None = "2026-08-31",
) -> dict[str, Any]:
    """Build a valid raw-fact v2 meta.json fixture (zero derived keys)."""
    default_raw_weeks = raw_weeks if raw_weeks is not None else [
        {"weekOfSemester": 1, "startDateOfWeek": "2026-08-10", "endDateOfWeek": "2026-08-16", "semesterName": "2026-20271"},
        {"weekOfSemester": 16, "startDateOfWeek": "2026-11-23", "endDateOfWeek": "2026-11-29", "semesterName": "2026-20271"},
        {"weekOfSemester": 17, "startDateOfWeek": "2026-11-30", "endDateOfWeek": "2026-12-06", "semesterName": "2026-20271"},
        {"weekOfSemester": 23, "startDateOfWeek": "2027-01-11", "endDateOfWeek": "2027-01-17", "semesterName": "2026-20271"},
    ]
    eff_verified = bool(schedule_verified) if jwxt_available else False
    eff_perm_denied = (not jwxt_available) if jwxt_permission_denied is None else bool(jwxt_permission_denied)

    changan_sched = (
        {**BUILTIN_SCHEDULES["changan"], "startDate": start_date, "courseUnits": [dict(u) for u in BUILTIN_SCHEDULES["changan"]["courseUnits"]]}
        if eff_verified
        else None
    )
    youyi_sched = (
        {**BUILTIN_SCHEDULES["youyi"], "startDate": start_date, "courseUnits": [dict(u) for u in BUILTIN_SCHEDULES["youyi"]["courseUnits"]]}
        if eff_verified
        else None
    )

    changan_entry: dict[str, Any] = {
        "buildings": [b["name"] for b in BUILTIN_BUILDINGS["changan"]],
        "jwxt_building_ids": {b["name"]: int(b["jwxt_id"]) for b in BUILTIN_BUILDINGS["changan"]} if eff_verified else {},
        "weeks": list(default_raw_weeks),
        "schedule": changan_sched,
        "schedule_verified": eff_verified,
        "jwxt_permission_denied": eff_perm_denied,
        "rooms_by_building": changan_rooms_by_building if changan_rooms_by_building is not None else {},
    }
    youyi_entry: dict[str, Any] = {
        "buildings": [b["name"] for b in BUILTIN_BUILDINGS["youyi"]],
        "jwxt_building_ids": {b["name"]: int(b["jwxt_id"]) for b in BUILTIN_BUILDINGS["youyi"]} if eff_verified else {},
        "weeks": list(default_raw_weeks),
        "schedule": youyi_sched,
        "schedule_verified": eff_verified,
        "jwxt_permission_denied": eff_perm_denied,
        "rooms_by_building": youyi_rooms_by_building if youyi_rooms_by_building is not None else {},
    }
    return {
        "schema_version": META_SCHEMA_VERSION,
        "synced_at": "2026-11-28T08:00:00+08:00",
        "campuses": {
            "changan": changan_entry,
            "youyi": youyi_entry,
        },
    }


def dt_campus(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, 0, tzinfo=CAMPUS_TZ)


def make_youyi_summer_layout(start_date: str = "2026-02-23") -> dict[str, Any]:
    """Official Youyi layout with summer schedule active from May 1 (unit 13: 21:20-22:00)."""
    return {
        "startDate": start_date,
        "changeMonth": 5,
        "changeDayOfMonth": 1,
        "courseUnits": [dict(u) for u in BUILTIN_SCHEDULES["youyi"]["courseUnits"]],
    }


def make_changan_layout(start_date: str = "2026-08-31") -> dict[str, Any]:
    return {
        "startDate": start_date,
        "changeMonth": None,
        "changeDayOfMonth": None,
        "courseUnits": [dict(u) for u in BUILTIN_SCHEDULES["changan"]["courseUnits"]],
    }


@pytest.fixture(autouse=True)
def _forbid_real_user_state(tmp_path: Path):
    """Fail any test that would reach the real Keychain/keyring or real user data dirs."""

    def _blocked(*_a: Any, **_k: Any) -> Any:
        # pytest.fail raises BaseException, so product-code `except Exception` cannot swallow it.
        pytest.fail("unit tests must not touch the real system credential store")

    real_run = auth_mod.subprocess.run

    def _guarded_run(cmd: Any, *a: Any, **k: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "/usr/bin/security":
            _blocked()
        return real_run(cmd, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(auth_mod.subprocess, "run", _guarded_run)
        try:
            import keyring
        except ImportError:
            pass
        else:
            for fn in ("get_password", "set_password", "delete_password"):
                mp.setattr(keyring, fn, _blocked)
        mp.setenv("HOME", str(tmp_path / "home"))
        for var in ("NWPU_CAMPUS_DATA_DIR", "NWPU_CAMPUS_CACHE_DIR", "XDG_DATA_HOME", "XDG_CACHE_HOME", "NWPU_CAMPUS_IDTOKEN", "LOCALAPPDATA"):
            mp.delenv(var, raising=False)
        yield
