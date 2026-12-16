"""Tests for campus bus module: 5-state priority, event-aware TTL, account isolation, reservations, and CLI."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from nwpu_campus.auth import commit_account_switch, hash_account_id, perform_logout
from nwpu_campus.bus_core import compute_effective_expires_at, evaluate_trip_row, clean_bus_routes
from nwpu_campus.cli import run_cli
from nwpu_campus.errors import (
    EXIT_AUTH,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_UPSTREAM_ERROR,
    AuthRequiredError,
    UpstreamError,
)
from nwpu_campus.paths import AppPaths, FileLock
from nwpu_campus.store import (
    FORBIDDEN_DERIVED_BUS_KEYS,
    load_bus_cache,
    load_sync_state,
    mark_vacation_probe,
    validate_raw_bus,
)
from tests.conftest import FakeCredentialBackend, collect_all_dict_keys, dt_campus, make_fake_jwt

FUTURE_EXP = 4102444800


SAMPLE_ROUTES_RESP: dict[str, Any] = {
    "isSuccess": True,
    "data": {
        "filteredBusRoutes": [
            {
                "Objid": "R_CA_YY",
                "Type": "通勤车",
                "Name": "长安到友谊",
                "StartStation": "长安校区南门",
                "EndStation": "友谊校区",
                "StudentCharge": "5",
                "TeacherStaffCharge": "0",
            },
            {
                "Objid": "R_YY_CA",
                "Type": "通勤车",
                "Name": "友谊到长安",
                "StartStation": "友谊校区",
                "EndStation": "长安校区",
                "StudentCharge": "5",
                "TeacherStaffCharge": "0",
            },
        ],
        "reservationDays": {"YYWYXZTS": "7", "TQYYXZTS": "2", "JCTQYYXZTS": "60"},
        "isNeedServerTime": True,
    },
    "IsOpenDialog": False,
}


class FakeBusTransport:
    def __init__(
        self,
        *,
        routes_resp: Any = None,
        trips_by_route: dict[str, Any] | None = None,
        appts_by_status: dict[str, Any] | None = None,
        on_fetch_hook: Any = None,
    ) -> None:
        self.warnings: list[str] = []
        self._routes_resp = SAMPLE_ROUTES_RESP if routes_resp is None else routes_resp
        self._trips_by_route = trips_by_route or {}
        self._appts_by_status = appts_by_status or {}
        self._on_fetch_hook = on_fetch_hook
        self.calls: list[tuple[str, Any]] = []

    def __enter__(self) -> FakeBusTransport:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def hq_bus_get_routes(self, *, bus_type: str = "通勤车") -> dict[str, Any]:
        self.calls.append(("routes", bus_type))
        if isinstance(self._routes_resp, Exception):
            raise self._routes_resp
        return self._routes_resp

    def hq_bus_get_reserve_info_list(self, date_slash: str, route_id: str, *, bus_type: str = "通勤车") -> dict[str, Any]:
        self.calls.append(("trips", (date_slash, route_id)))
        if self._on_fetch_hook is not None:
            self._on_fetch_hook(date_slash, route_id)
        val = self._trips_by_route.get(route_id)
        if isinstance(val, Exception):
            raise val
        if callable(val):
            return val(date_slash, route_id)
        if val is None:
            return {"isSuccess": True, "data": []}
        return val

    def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
        self.calls.append(("reservations", status))
        val = self._appts_by_status.get(status)
        if isinstance(val, Exception):
            raise val
        if val is None:
            return {"isSuccess": True, "data": {"list": []}}
        return val


def test_five_state_priority_matrix_including_live_verified_full() -> None:
    route = clean_bus_routes(SAMPLE_ROUTES_RESP["data"]["filteredBusRoutes"])[0]
    assert route.origin_campus == "changan"  # "长安校区南门" -> changan
    assert route.dest_campus == "youyi"

    target_d = dt_campus(2026, 12, 2, 14, 5).date()
    now = dt_campus(2026, 12, 2, 14, 5)

    # Priority 1: departed overrides stale & sfkyy=True
    dep = evaluate_trip_row(
        {"objId": "1", "fcsj": "14:00", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 13:30截止预约"},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=False,
        fetched_at_str="2026-12-02T13:00:00+08:00",
    )
    assert dep is not None and dep["booking_status"] == "closed" and dep["closed_reason"] == "departed" and dep["stale"] is False

    # Priority 2: past_deadline overrides stale & sfkyy=True
    past_dl = evaluate_trip_row(
        {"objId": "2", "fcsj": "14:30", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 14:00截止预约"},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=False,
        fetched_at_str="2026-12-02T13:00:00+08:00",
    )
    assert past_dl is not None and past_dl["booking_status"] == "closed" and past_dl["closed_reason"] == "past_deadline"

    # Priority 3: stale cache with remaining seats -> unknown_stale
    stale_trip = evaluate_trip_row(
        {"objId": "3", "fcsj": "18:00", "yyrs": 23, "kyyrs": "30", "sfkyy": True, "yyjzxx": "2026-12-02 17:30截止预约"},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=False,
        fetched_at_str="2026-12-02T11:31:00+08:00",
    )
    assert stale_trip is not None and stale_trip["booking_status"] == "unknown_stale" and stale_trip["stale"] is True

    # Priority 4a: not_open_yet (including after expected open_at when server still returns sfkyy=false)
    not_open = evaluate_trip_row(
        {"objId": "4", "fcsj": "07:00", "yyrs": 0, "kyyrs": "30", "sfkyy": False, "tsxx": "2026-12-02 11:30 开放预约", "yyjzxx": None},
        route,
        dt_campus(2026, 12, 4, 0, 0).date(),
        now_dt=dt_campus(2026, 12, 2, 11, 31),
        data_is_fresh=True,
        fetched_at_str="2026-12-02T11:31:00+08:00",
    )
    assert not_open is not None and not_open["booking_status"] == "not_open_yet" and not_open["stale"] is False
    assert not_open["status_note"] is not None

    # Priority 4b (live-verified!): yyrs == int(kyyrs) with sfkyy=False -> full (NOT closed)
    full_trip = evaluate_trip_row(
        {"objId": "5", "fcsj": "21:00", "yyrs": 70, "kyyrs": "70", "sfkyy": False, "yyjzxx": "2026-12-02 20:30截止预约"},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=True,
        fetched_at_str="2026-12-02T14:05:00+08:00",
    )
    assert full_trip is not None and full_trip["booking_status"] == "full" and full_trip["remaining"] == 0

    # Priority 4c: sfkyy=False with remaining > 0 and no open_at -> closed_by_server
    closed_srv = evaluate_trip_row(
        {"objId": "6", "fcsj": "21:00", "yyrs": 10, "kyyrs": "70", "sfkyy": False, "yyjzxx": "2026-12-02 20:30截止预约"},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=True,
        fetched_at_str="2026-12-02T14:05:00+08:00",
    )
    assert closed_srv is not None and closed_srv["booking_status"] == "closed" and closed_srv["closed_reason"] == "closed_by_server"

    # Priority 4d: open + deadline_unknown when yyjzxx missing
    open_no_dl = evaluate_trip_row(
        {"objId": "7", "fcsj": "21:00", "yyrs": 10, "kyyrs": "70", "sfkyy": True, "yyjzxx": None},
        route,
        target_d,
        now_dt=now,
        data_is_fresh=True,
        fetched_at_str="2026-12-02T14:05:00+08:00",
    )
    assert open_no_dl is not None and open_no_dl["booking_status"] == "open" and open_no_dl["deadline_unknown"] is True


def test_bus_docs_acceptance_scenarios_1130_release_and_1140_stale_fallback(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover 11:30 release invalidation, 11:40 stale fallback, raw-fact disk validation, and vacation independence."""
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_SIG")
    backend = FakeCredentialBackend(tok)

    # Active 7-day vacation_probe.rooms MUST NOT block bus queries
    mark_vacation_probe(isolated_paths, "changan", now=dt_campus(2026, 12, 2, 10, 0))

    # Scenario A: 11:29 fetches 2026-12-04 trip opening at 11:30 -> effective_expires_at snaps to 11:30!
    rows_not_open = [
        {"objId": "T1", "fcsj": "07:00", "yyrs": 0, "kyyrs": "30", "sfkyy": False, "tsxx": "2026-12-02 11:30 开放预约", "yyjzxx": None}
    ]
    assert compute_effective_expires_at(rows_not_open, dt_campus(2026, 12, 2, 11, 29), ttl_minutes=3) == dt_campus(2026, 12, 2, 11, 30)

    t1 = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": rows_not_open}})
    rc1 = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: t1,
        now_dt=dt_campus(2026, 12, 2, 11, 29),
    )
    assert rc1 == EXIT_OK
    out1 = json.loads(capsys.readouterr().out)
    assert out1["from_cache"] is False
    assert out1["data"]["trips"][0]["booking_status"] == "not_open_yet"
    assert out1["data"]["summary"]["next_open_at"] == "2026-12-02T11:30:00+08:00"

    # Verify bus.json on disk is indent=2, account-bound, and zero derived keys
    bus_text = isolated_paths.bus_file.read_text(encoding="utf-8")
    assert bus_text.count("\n") > 10
    bus_disk = json.loads(bus_text)
    assert validate_raw_bus(bus_disk) is True
    assert bus_disk["account_hash"] == hash_account_id("2099000001")
    assert not (collect_all_dict_keys(bus_disk) & FORBIDDEN_DERIVED_BUS_KEYS)

    # At 11:30:05 (after 11:30 release point, even though < 3m TTL), cache expires and re-fetches!
    # Server still reports sfkyy=False -> must stay not_open_yet with stale=False (NOT unknown_stale)!
    t2 = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": rows_not_open}})
    rc2 = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: t2,
        now_dt=dt_campus(2026, 12, 2, 11, 30) + timedelta(seconds=5),
    )
    assert rc2 == EXIT_OK
    out2 = json.loads(capsys.readouterr().out)
    assert out2["from_cache"] is False
    assert len(t2.calls) == 1  # routes reused from 24h cache, only trips refreshed
    assert out2["data"]["trips"][0]["booking_status"] == "not_open_yet"
    assert out2["data"]["trips"][0]["stale"] is False

    # Scenario B: 11:31 live fetch gets 7 seats open; at 11:40 TTL expired and live fetch fails -> unknown_stale & excluded from --available-only!
    rows_open_7 = [
        {"objId": "T1", "fcsj": "07:00", "yyrs": 23, "kyyrs": "30", "sfkyy": True, "tsxx": "距离发车...", "yyjzxx": "2026-12-04 06:30截止预约"}
    ]
    t3 = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": rows_open_7}})
    rc3 = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: t3,
        now_dt=dt_campus(2026, 12, 2, 11, 31),
    )
    assert rc3 == EXIT_OK
    out3 = json.loads(capsys.readouterr().out)
    assert out3["data"]["trips"][0]["booking_status"] == "open"
    assert out3["data"]["trips"][0]["remaining"] == 7

    t4_fail = FakeBusTransport(trips_by_route={"R_CA_YY": UpstreamError("503 outage", stage="api_fetch", http_status=503)})
    rc4 = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--available-only"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: t4_fail,
        now_dt=dt_campus(2026, 12, 2, 11, 40),
    )
    assert rc4 == EXIT_OK
    out4 = json.loads(capsys.readouterr().out)
    assert out4["from_cache"] is True
    assert out4["data"]["any_stale"] is True
    assert out4["data"]["trips"] == []  # excluded from --available-only!
    assert any("unknown_stale" in w for w in out4["warnings"])

    # Without --available-only, stale trip is shown honestly as unknown_stale
    rc5 = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(
            trips_by_route={"R_CA_YY": UpstreamError("503 outage", stage="api_fetch", http_status=503)}
        ),
        now_dt=dt_campus(2026, 12, 2, 11, 40),
    )
    assert rc5 == EXIT_OK
    out5 = json.loads(capsys.readouterr().out)
    assert out5["data"]["trips"][0]["booking_status"] == "unknown_stale"
    assert out5["data"]["trips"][0]["stale"] is True


def test_bus_filters_departed_default_and_invalid_args(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_FILT")
    backend = FakeCredentialBackend(tok)
    rows_today = [
        {"objId": "T_OLD", "fcsj": "08:00", "yyrs": 30, "kyyrs": "30", "sfkyy": False, "yyjzxx": "2026-12-02 07:30截止预约"},
        {"objId": "T_FULL", "fcsj": "16:30", "yyrs": 50, "kyyrs": "50", "sfkyy": False, "yyjzxx": "2026-12-02 16:00截止预约"},
        {"objId": "T_OPEN", "fcsj": "17:30", "yyrs": 20, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 17:00截止预约"},
        {"objId": "T_LATE", "fcsj": "21:00", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 20:30截止预约"},
    ]
    tr = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": rows_today}})

    rc = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "today", "--after", "16:00", "--before", "18:30"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 14, 0),
    )
    assert rc == EXIT_OK
    doc = json.loads(capsys.readouterr().out)["data"]
    assert [t["trip_id"] for t in doc["trips"]] == ["T_FULL", "T_OPEN"]
    assert doc["trips"][0]["booking_status"] == "full"
    assert doc["trips"][1]["booking_status"] == "open"
    assert doc["summary"]["departed_filtered_count"] == 1

    # --include-departed reveals 08:00 from cache (0 network)
    rc_dep = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "today", "--include-departed"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": AssertionError("should hit cache")}),
        now_dt=dt_campus(2026, 12, 2, 14, 1),
    )
    assert rc_dep == EXIT_OK
    doc_dep = json.loads(capsys.readouterr().out)["data"]
    assert [t["trip_id"] for t in doc_dep["trips"]] == ["T_OLD", "T_FULL", "T_OPEN", "T_LATE"]
    assert doc_dep["trips"][0]["closed_reason"] == "departed"

    # Same origin/dest -> exit 2 INVALID_ARGS
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "长安"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 14, 1),
    ) == EXIT_INVALID_ARGS
    _ = capsys.readouterr()

    # --after > --before -> exit 2 INVALID_ARGS
    assert run_cli(
        ["bus", "trips", "--after", "19:00", "--before", "18:00"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 14, 1),
    ) == EXIT_INVALID_ARGS
    _ = capsys.readouterr()


def test_bus_account_isolation_and_midflight_logout_guard(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_ACC_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "BUS_ACC_B")
    backend_a = FakeCredentialBackend(tok_a)

    # Mid-flight logout while fetching bus trips -> discards result, exit 10 AUTH_REQUIRED, no bus.json, no recent_errors
    def _logout_midflight(_date_slash: str, _rid: str) -> None:
        perform_logout(isolated_paths, credential_backend=backend_a, env={})

    tr_logout = FakeBusTransport(
        trips_by_route={"R_CA_YY": {"isSuccess": True, "data": [{"objId": "T1", "fcsj": "18:00", "yyrs": 1, "kyyrs": "30", "sfkyy": True}]}},
        on_fetch_hook=_logout_midflight,
    )
    rc_mid = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_logout,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_mid == EXIT_AUTH
    err_mid = json.loads(capsys.readouterr().out)
    assert err_mid["error_code"] == "AUTH_REQUIRED"
    assert not isolated_paths.bus_file.exists()

    # Account B logs in and writes bus.json; switching to Account A must NOT read Account B's bus.json
    backend_b = FakeCredentialBackend(tok_b)
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000002"),
        token=tok_b,
        credential_backend=backend_b,
    )
    tr_b = FakeBusTransport(
        trips_by_route={"R_CA_YY": {"isSuccess": True, "data": [{"objId": "TB", "fcsj": "18:00", "yyrs": 5, "kyyrs": "30", "sfkyy": True}]}}
    )
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_b,
        transport_factory_override=lambda: tr_b,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()
    assert load_bus_cache(isolated_paths, expected_account_hash=hash_account_id("2099000002")) is not None
    assert load_bus_cache(isolated_paths, expected_account_hash=hash_account_id("2099000001")) is None


def test_bus_reservations_dedup_cache_and_fallback(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_RES")
    backend = FakeCredentialBackend(tok)

    tr = FakeBusTransport(
        appts_by_status={
            "待核验": {
                "isSuccess": True,
                "data": {
                    "list": [
                        {
                            "yydh": "ORD001",
                            "yyzt": "待核验",
                            "xlmc": "长安到友谊",
                            "ccrq": "2026/12/3",
                            "fcsj": "8:00",
                            "fy": "5",
                            "yktyfddh": "13800000000",  # sensitive phone must NOT be persisted
                        }
                    ]
                },
            },
            "": {
                "isSuccess": True,
                "data": {
                    "list": [
                        {"yydh": "ORD001", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00", "fy": "5"},
                        {"yydh": "ORD002", "yyzt": "已核验", "xlmc": "友谊到长安", "ccrq": "2026-12-01", "fcsj": "18:00", "fy": "5"},
                    ]
                },
            },
        }
    )

    rc = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc == EXIT_OK
    res = json.loads(capsys.readouterr().out)
    assert res["from_cache"] is False
    assert res["data"]["total_count"] == 2
    assert res["data"]["pending_count"] == 1
    assert [r["order_no"] for r in res["data"]["reservations"]] == ["ORD002", "ORD001"]
    assert res["data"]["reservations"][1]["origin_campus"] == "changan"
    assert res["data"]["reservations"][1]["date"] == "2026-12-03"
    assert res["data"]["reservations"][1]["depart_time"] == "08:00"
    assert "13800000000" not in isolated_paths.bus_file.read_text(encoding="utf-8")

    # Within TTL -> cache hit with 0 network calls
    tr_none = FakeBusTransport(appts_by_status={"待核验": AssertionError("should hit cache")})
    rc2 = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_none,
        now_dt=dt_campus(2026, 12, 2, 12, 1),
    )
    assert rc2 == EXIT_OK
    res2 = json.loads(capsys.readouterr().out)
    assert res2["from_cache"] is True
    assert res2["data"]["stale"] is False

    # Expired + upstream failure -> falls back with stale=True
    tr_fail = FakeBusTransport(appts_by_status={"待核验": UpstreamError("503", stage="api_fetch", http_status=503)})
    rc3 = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_fail,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc3 == EXIT_OK
    res3 = json.loads(capsys.readouterr().out)
    assert res3["from_cache"] is True
    assert res3["data"]["stale"] is True


def test_bus_fallback_and_partial_live_respect_midflight_session_changes(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_SESS_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "BUS_SESS_B")
    backend_a = FakeCredentialBackend(tok_a)

    # Seed trips & reservations cache for Account A
    seed_tr = FakeBusTransport(
        trips_by_route={
            "R_CA_YY": {
                "isSuccess": True,
                "data": [{"objId": "TRIP_SECRET_1", "fcsj": "18:00", "yyrs": 5, "kyyrs": "30", "sfkyy": True}],
            }
        },
        appts_by_status={
            "待核验": {
                "isSuccess": True,
                "data": {"list": [{"yydh": "ORD_A1", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
            },
            "": {
                "isSuccess": True,
                "data": {"list": [{"yydh": "ORD_A1", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
            },
        },
    )
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: seed_tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()
    assert run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: seed_tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Trips refresh fails after mid-flight logout -> exit 10 AUTH_REQUIRED (no old trips)
    tr_logout_fail = FakeBusTransport(
        trips_by_route={"R_CA_YY": UpstreamError("503", stage="api_fetch", http_status=503)},
        on_fetch_hook=lambda _d, _r: perform_logout(isolated_paths, credential_backend=backend_a, env={}),
    )
    rc_lo = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_logout_fail,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_lo == EXIT_AUTH
    out_lo = json.loads(capsys.readouterr().out)
    assert out_lo["error_code"] == "AUTH_REQUIRED"
    assert "TRIP_SECRET_1" not in json.dumps(out_lo)

    # Re-login Account A and re-seed; mid-flight switch to Account B during failed trips refresh -> ACCOUNT_CHANGED
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000001"),
        token=tok_a,
        credential_backend=backend_a,
    )
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: seed_tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    backend_b = FakeCredentialBackend(tok_b)
    tr_switch_fail = FakeBusTransport(
        trips_by_route={"R_CA_YY": UpstreamError("503", stage="api_fetch", http_status=503)},
        on_fetch_hook=lambda _d, _r: commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000002"),
            token=tok_b,
            credential_backend=backend_b,
        ),
    )
    rc_sw = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_switch_fail,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_sw == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"

    # Same-account re-login (session_id rotation) during failed reservations refresh -> ACCOUNT_CHANGED
    commit_account_switch(
        isolated_paths,
        auth_mode="token",
        account_hash=hash_account_id("2099000001"),
        token=tok_a,
        credential_backend=backend_a,
    )
    assert run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: seed_tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    class _RotateSessionOnResTransport(FakeBusTransport):
        def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
            if status == "待核验":
                commit_account_switch(
                    isolated_paths,
                    auth_mode="token",
                    account_hash=hash_account_id("2099000001"),
                    token=tok_a,
                    credential_backend=backend_a,
                )
            raise UpstreamError("503", stage="api_fetch", http_status=503)

    rc_rot = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _RotateSessionOnResTransport(),
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_rot == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"

    # Partial live reservations return after mid-flight logout -> AUTH_REQUIRED
    class _PartialLogoutResTransport(FakeBusTransport):
        def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
            if status == "待核验":
                return {
                    "isSuccess": True,
                    "data": {"list": [{"yydh": "ORD_PARTIAL", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
                }
            perform_logout(isolated_paths, credential_backend=backend_a, env={})
            raise UpstreamError("503", stage="api_fetch", http_status=503)

    rc_pl = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _PartialLogoutResTransport(),
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_pl == EXIT_AUTH
    out_pl = json.loads(capsys.readouterr().out)
    assert out_pl["error_code"] == "AUTH_REQUIRED"
    assert "ORD_PARTIAL" not in json.dumps(out_pl)


def test_bus_trips_reevaluates_freshness_on_unified_post_fetch_clock(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_CLK")
    backend = FakeCredentialBackend(tok)

    # Case A: cached route 1 expires across 3-min TTL while route 2 fetches live -> route 1 marked unknown_stale, no extra fetch
    seed_r1 = FakeBusTransport(
        trips_by_route={
            "R_CA_YY": {
                "isSuccess": True,
                "data": [{"objId": "T_R1", "fcsj": "18:00", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 17:30截止预约"}],
            }
        }
    )
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: seed_r1,
        now_dt=dt_campus(2026, 12, 2, 11, 31),
    ) == EXIT_OK
    _ = capsys.readouterr()

    clock = [dt_campus(2026, 12, 2, 11, 33) + timedelta(seconds=50)]

    def _fetch_r2_advances_clock(_d: str, _rid: str) -> dict[str, Any]:
        clock[0] = dt_campus(2026, 12, 2, 11, 34) + timedelta(seconds=10)
        return {
            "isSuccess": True,
            "data": [{"objId": "T_R2", "fcsj": "18:30", "yyrs": 5, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 18:00截止预约"}],
        }

    tr_cross = FakeBusTransport(trips_by_route={"R_YY_CA": _fetch_r2_advances_clock})
    rc_a = run_cli(
        ["bus", "trips", "--date", "2026-12-02"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_cross,
        now_fn=lambda: clock[0],
    )
    assert rc_a == EXIT_OK
    out_a = json.loads(capsys.readouterr().out)
    assert [c for c in tr_cross.calls if c[0] == "trips"] == [("trips", ("2026/12/2", "R_YY_CA"))]
    assert out_a["data"]["any_stale"] is True
    assert out_a["data"]["route_freshness"]["长安到友谊"]["stale"] is True
    assert out_a["data"]["route_freshness"]["友谊到长安"]["stale"] is False
    by_id = {t["trip_id"]: t for t in out_a["data"]["trips"]}
    assert by_id["T_R1"]["booking_status"] == "unknown_stale" and by_id["T_R1"]["stale"] is True
    assert by_id["T_R2"]["booking_status"] == "open" and by_id["T_R2"]["stale"] is False
    assert any("查询期间" in w for w in out_a["warnings"])

    # Case B: live-fetched route 1 crosses 11:30 release point during route 2 fetch -> route 1 marked stale & excluded by --available-only
    clock_b = [dt_campus(2026, 12, 2, 11, 29) + timedelta(seconds=50)]

    def _r1_not_open(_d: str, _rid: str) -> dict[str, Any]:
        return {
            "isSuccess": True,
            "data": [{"objId": "T_REL", "fcsj": "07:00", "yyrs": 0, "kyyrs": "30", "sfkyy": False, "tsxx": "2026-12-02 11:30 开放预约"}],
        }

    def _r2_cross_1130(_d: str, _rid: str) -> dict[str, Any]:
        clock_b[0] = dt_campus(2026, 12, 2, 11, 30) + timedelta(seconds=5)
        return {
            "isSuccess": True,
            "data": [{"objId": "T_R2_OPEN", "fcsj": "07:30", "yyrs": 2, "kyyrs": "30", "sfkyy": True}],
        }

    rc_b = run_cli(
        ["bus", "trips", "--date", "2026-12-04", "--available-only"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(
            trips_by_route={"R_CA_YY": _r1_not_open, "R_YY_CA": _r2_cross_1130}
        ),
        now_fn=lambda: clock_b[0],
    )
    assert rc_b == EXIT_OK
    out_b = json.loads(capsys.readouterr().out)
    assert out_b["data"]["any_stale"] is True
    assert out_b["data"]["route_freshness"]["长安到友谊"]["stale"] is True
    assert [t["trip_id"] for t in out_b["data"]["trips"]] == ["T_R2_OPEN"]

    # Case C: crossing departure_at & deadline_at during multi-route fetch resolves departed and past_deadline
    clock_c = [dt_campus(2026, 12, 2, 13, 29) + timedelta(seconds=50)]

    def _r1_boundary(_d: str, _rid: str) -> dict[str, Any]:
        return {
            "isSuccess": True,
            "data": [
                {"objId": "T_DEP", "fcsj": "13:30", "yyrs": 10, "kyyrs": "30", "sfkyy": True, "yyjzxx": "2026-12-02 13:00截止预约"},
                {"objId": "T_DL", "fcsj": "14:00", "yyrs": 10, "kyyrs": "30", "sfkyy": True, "yyjzxx": "2026-12-02 13:30截止预约"},
            ],
        }

    def _r2_cross_1330(_d: str, _rid: str) -> dict[str, Any]:
        clock_c[0] = dt_campus(2026, 12, 2, 13, 30) + timedelta(seconds=5)
        return {"isSuccess": True, "data": []}

    rc_c = run_cli(
        ["bus", "trips", "--date", "2026-12-02", "--include-departed", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(
            trips_by_route={"R_CA_YY": _r1_boundary, "R_YY_CA": _r2_cross_1330}
        ),
        now_fn=lambda: clock_c[0],
    )
    assert rc_c == EXIT_OK
    out_c = json.loads(capsys.readouterr().out)
    by_id_c = {t["trip_id"]: t for t in out_c["data"]["trips"]}
    assert by_id_c["T_DEP"]["booking_status"] == "closed" and by_id_c["T_DEP"]["closed_reason"] == "departed"
    assert by_id_c["T_DL"]["booking_status"] == "closed" and by_id_c["T_DL"]["closed_reason"] == "past_deadline"


def test_bus_reservations_partial_failure_does_not_overwrite_cache(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_PARTIAL")
    backend = FakeCredentialBackend(tok)

    # First query with no prior cache: pending succeeds, all fails -> returns partial live without persisting partial snapshot
    tr_partial = FakeBusTransport(
        appts_by_status={
            "待核验": {
                "isSuccess": True,
                "data": {"list": [{"yydh": "ORD001", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
            },
            "": UpstreamError("503", stage="api_fetch", http_status=503),
        }
    )
    rc1 = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_partial,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc1 == EXIT_OK
    res1 = json.loads(capsys.readouterr().out)
    assert res1["from_cache"] is False
    assert [r["order_no"] for r in res1["data"]["reservations"]] == ["ORD001"]
    assert res1["warnings"]
    disk1 = load_bus_cache(isolated_paths)
    assert disk1 is None or disk1.get("reservations") is None

    # Seed complete snapshot (ORD001 + ORD002) at 12:00
    tr_full = FakeBusTransport(
        appts_by_status={
            "待核验": {
                "isSuccess": True,
                "data": {"list": [{"yydh": "ORD001", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
            },
            "": {
                "isSuccess": True,
                "data": {
                    "list": [
                        {"yydh": "ORD001", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"},
                        {"yydh": "ORD002", "yyzt": "已核验", "xlmc": "友谊到长安", "ccrq": "2026-12-01", "fcsj": "18:00"},
                    ]
                },
            },
        }
    )
    assert run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_full,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    # Expired partial failure at 12:10 -> returns live partial, preserves previous complete disk snapshot intact
    rc2 = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr_partial,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc2 == EXIT_OK
    res2 = json.loads(capsys.readouterr().out)
    assert res2["from_cache"] is False
    assert [r["order_no"] for r in res2["data"]["reservations"]] == ["ORD001"]
    assert any("未覆盖" in w for w in res2["warnings"])

    disk2 = load_bus_cache(isolated_paths)
    assert disk2 is not None and disk2["reservations"] is not None
    assert disk2["reservations"]["fetched_at"] == "2026-12-02T12:00:00+08:00"
    assert {r["yydh"] for r in disk2["reservations"]["rows"]} == {"ORD001", "ORD002"}


def test_bus_no_cache_upstream_error_yields_to_midflight_session_changes(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_NC_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "BUS_NC_B")
    backend_a = FakeCredentialBackend(tok_a)
    backend_b = FakeCredentialBackend(tok_b)

    def _bind_a() -> None:
        commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000001"),
            token=tok_a,
            credential_backend=backend_a,
        )

    # 1. bus trips (no cache): mid-flight logout during routes fetch + UpstreamError -> exit 10 AUTH_REQUIRED, 0 recent_errors
    _bind_a()

    class _LogoutRoutesFail(FakeBusTransport):
        def hq_bus_get_routes(self, *, bus_type: str = "通勤车") -> dict[str, Any]:
            perform_logout(isolated_paths, credential_backend=backend_a, env={})
            raise UpstreamError("routes 503", stage="api_fetch", http_status=503)

    rc_r = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _LogoutRoutesFail(),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_r == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 2. bus trips (no trip cache): mid-flight logout during trips fetch + UpstreamError -> exit 10 AUTH_REQUIRED, 0 recent_errors
    _bind_a()
    tr_trip_lo = FakeBusTransport(
        trips_by_route={"R_CA_YY": UpstreamError("trips 503", stage="api_fetch", http_status=503)},
        on_fetch_hook=lambda _d, _r: perform_logout(isolated_paths, credential_backend=backend_a, env={}),
    )
    rc_t_lo = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_trip_lo,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_t_lo == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 3. bus trips (no trip cache): mid-flight account switch + UpstreamError -> exit 10 ACCOUNT_CHANGED, 0 recent_errors
    _bind_a()
    tr_trip_sw = FakeBusTransport(
        trips_by_route={"R_CA_YY": UpstreamError("trips 503", stage="api_fetch", http_status=503)},
        on_fetch_hook=lambda _d, _r: commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000002"),
            token=tok_b,
            credential_backend=backend_b,
        ),
    )
    rc_t_sw = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_trip_sw,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_t_sw == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 4. bus reservations (no cache): mid-flight logout + UpstreamError -> exit 10 AUTH_REQUIRED, 0 recent_errors
    _bind_a()

    class _LogoutResFail(FakeBusTransport):
        def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]:
            perform_logout(isolated_paths, credential_backend=backend_a, env={})
            raise UpstreamError("res 503", stage="api_fetch", http_status=503)

    rc_res_lo = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _LogoutResFail(),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_res_lo == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 5. Valid session + no cache + UpstreamError stays exit 20 UPSTREAM_ERROR
    _bind_a()
    rc_valid_err = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: FakeBusTransport(
            appts_by_status={"待核验": UpstreamError("res 503", stage="api_fetch", http_status=503)}
        ),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_valid_err == EXIT_UPSTREAM_ERROR
    assert json.loads(capsys.readouterr().out)["error_code"] == "UPSTREAM_ERROR"

    # 6. Routes refresh AuthRequiredError is NOT swallowed even when cached routes & trips exist
    seed_tr = FakeBusTransport(
        trips_by_route={
            "R_CA_YY": {
                "isSuccess": True,
                "data": [{"objId": "T_SEED", "fcsj": "18:00", "yyrs": 1, "kyyrs": "30", "sfkyy": True}],
            }
        }
    )
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: seed_tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    tr_routes_auth = FakeBusTransport(
        routes_resp=AuthRequiredError("qr expired", stage="cas_sso", record_error=False),
    )
    rc_ra = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_routes_auth,
        now_dt=dt_campus(2026, 12, 2, 12, 1),
    )
    assert rc_ra == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"


def test_bus_trips_groups_by_direction_with_default_campus_first(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_ORDER")
    backend = FakeCredentialBackend(tok)

    # Upstream returns 友谊到长安 first, matching live hq-bus order; default_campus=长安 should put 长安到友谊 first.
    reversed_routes = {
        "isSuccess": True,
        "data": {
            "filteredBusRoutes": list(reversed(SAMPLE_ROUTES_RESP["data"]["filteredBusRoutes"])),
            "reservationDays": SAMPLE_ROUTES_RESP["data"]["reservationDays"],
        },
    }
    tr = FakeBusTransport(
        routes_resp=reversed_routes,
        trips_by_route={
            "R_CA_YY": {
                "isSuccess": True,
                "data": [
                    {"objId": "CA_2230", "fcsj": "22:30", "yyrs": 8, "kyyrs": "20", "sfkyy": True},
                    {"objId": "CA_1230", "fcsj": "12:30", "yyrs": 39, "kyyrs": "40", "sfkyy": True},
                ],
            },
            "R_YY_CA": {
                "isSuccess": True,
                "data": [
                    {"objId": "YY_1430", "fcsj": "14:30", "yyrs": 31, "kyyrs": "50", "sfkyy": True},
                    {"objId": "YY_0640", "fcsj": "06:40", "yyrs": 22, "kyyrs": "30", "sfkyy": True},
                ],
            },
        },
    )

    rc = run_cli(
        ["bus", "trips", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: tr,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc == EXIT_OK
    doc = json.loads(capsys.readouterr().out)["data"]
    assert [r["route_id"] for r in doc["routes"]] == ["R_CA_YY", "R_YY_CA"]
    assert [t["trip_id"] for t in doc["trips"]] == ["CA_1230", "CA_2230", "YY_0640", "YY_1430"]

    # Switch default_campus to 友谊 -> 友谊到长安 comes first (served from cache).
    assert run_cli(["config", "set", "--campus", "友谊"], paths=isolated_paths) == EXIT_OK
    _ = capsys.readouterr()
    rc_yy = run_cli(
        ["bus", "trips", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": AssertionError("cache hit")}),
        now_dt=dt_campus(2026, 12, 2, 12, 1),
    )
    assert rc_yy == EXIT_OK
    doc_yy = json.loads(capsys.readouterr().out)["data"]
    assert [r["route_id"] for r in doc_yy["routes"]] == ["R_YY_CA", "R_CA_YY"]
    assert [t["trip_id"] for t in doc_yy["trips"]] == ["YY_0640", "YY_1430", "CA_1230", "CA_2230"]


def test_bus_session_checks_run_after_transport_lock_release(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify reservation fallback and bus trips failure guards execute AFTER releasing browser.lock."""
    tok_a = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_LOCK_A")
    tok_b = make_fake_jwt("2099000002", FUTURE_EXP, "BUS_LOCK_B")
    backend_a = FakeCredentialBackend(tok_a)
    backend_b = FakeCredentialBackend(tok_b)

    class _LockReleasingBusTransport(FakeBusTransport):
        def __init__(self, *, on_after_unlock: Any = None, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._lock: FileLock | None = None
            self._on_after_unlock = on_after_unlock

        def __enter__(self) -> _LockReleasingBusTransport:
            self._lock = FileLock(isolated_paths.browser_lock_file, secure_parent=True)
            self._lock.acquire()
            return self

        def __exit__(self, *_args: object) -> None:
            if self._lock is not None:
                self._lock.release()
                self._lock = None
            if self._on_after_unlock is not None:
                self._on_after_unlock()

    def _bind_a() -> None:
        commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000001"),
            token=tok_a,
            credential_backend=backend_a,
        )

    def _seed_reservation() -> None:
        _bind_a()
        tr_seed = FakeBusTransport(
            appts_by_status={
                "待核验": {
                    "isSuccess": True,
                    "data": {"list": [{"yydh": "ORD_LOCK_A", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
                },
                "": {
                    "isSuccess": True,
                    "data": {"list": [{"yydh": "ORD_LOCK_A", "yyzt": "待核验", "xlmc": "长安到友谊", "ccrq": "2026-12-03", "fcsj": "08:00"}]},
                },
            }
        )
        assert run_cli(
            ["bus", "reservations"],
            paths=isolated_paths,
            credential_backend=backend_a,
            transport_factory_override=lambda: tr_seed,
            now_dt=dt_campus(2026, 12, 2, 12, 0),
        ) == EXIT_OK
        _ = capsys.readouterr()

    # 1. Reservation fallback: logout completes right after browser.lock release -> exit 10 AUTH_REQUIRED, no old order
    _seed_reservation()
    tr_res_lo = _LockReleasingBusTransport(
        appts_by_status={"待核验": UpstreamError("503", stage="api_fetch", http_status=503)},
        on_after_unlock=lambda: perform_logout(isolated_paths, credential_backend=backend_a, env={}),
    )
    rc_res_lo = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_res_lo,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_res_lo == EXIT_AUTH
    out_res_lo = json.loads(capsys.readouterr().out)
    assert out_res_lo["error_code"] == "AUTH_REQUIRED"
    assert "ORD_LOCK_A" not in json.dumps(out_res_lo)

    # 2. Reservation fallback: account switch right after browser.lock release -> exit 10 ACCOUNT_CHANGED, no old order
    _seed_reservation()
    tr_res_sw = _LockReleasingBusTransport(
        appts_by_status={"待核验": UpstreamError("503", stage="api_fetch", http_status=503)},
        on_after_unlock=lambda: commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000002"),
            token=tok_b,
            credential_backend=backend_b,
        ),
    )
    rc_res_sw = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_res_sw,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_res_sw == EXIT_AUTH
    out_res_sw = json.loads(capsys.readouterr().out)
    assert out_res_sw["error_code"] == "ACCOUNT_CHANGED"
    assert "ORD_LOCK_A" not in json.dumps(out_res_sw)

    # 3. Reservation fallback with session still active -> normal stale fallback
    _seed_reservation()
    tr_res_ok = _LockReleasingBusTransport(
        appts_by_status={"待核验": UpstreamError("503", stage="api_fetch", http_status=503)},
    )
    rc_res_ok = run_cli(
        ["bus", "reservations"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_res_ok,
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    )
    assert rc_res_ok == EXIT_OK
    out_res_ok = json.loads(capsys.readouterr().out)
    assert out_res_ok["data"]["stale"] is True and out_res_ok["data"]["reservations"][0]["order_no"] == "ORD_LOCK_A"

    # 4. Bus trips (no routes cache): logout after browser.lock release -> exit 10 AUTH_REQUIRED, 0 recent_errors
    _bind_a()
    tr_rt_lo = _LockReleasingBusTransport(
        routes_resp=UpstreamError("routes 503", stage="api_fetch", http_status=503),
        on_after_unlock=lambda: perform_logout(isolated_paths, credential_backend=backend_a, env={}),
    )
    rc_rt_lo = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_rt_lo,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_rt_lo == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "AUTH_REQUIRED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 5. Bus trips (no trips cache): account switch after browser.lock release -> exit 10 ACCOUNT_CHANGED, 0 recent_errors
    _bind_a()
    tr_tr_sw = _LockReleasingBusTransport(
        trips_by_route={"R_CA_YY": UpstreamError("trips 503", stage="api_fetch", http_status=503)},
        on_after_unlock=lambda: commit_account_switch(
            isolated_paths,
            auth_mode="token",
            account_hash=hash_account_id("2099000002"),
            token=tok_b,
            credential_backend=backend_b,
        ),
    )
    rc_tr_sw = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: tr_tr_sw,
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_tr_sw == EXIT_AUTH
    assert json.loads(capsys.readouterr().out)["error_code"] == "ACCOUNT_CHANGED"
    assert load_sync_state(isolated_paths, allow_write=False)[0]["recent_errors"] == []

    # 6. Bus trips (no trips cache) with active session -> exit 20 UPSTREAM_ERROR
    _bind_a()
    rc_tr_err = run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend_a,
        transport_factory_override=lambda: _LockReleasingBusTransport(
            trips_by_route={"R_CA_YY": UpstreamError("trips 503", stage="api_fetch", http_status=503)}
        ),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    )
    assert rc_tr_err == EXIT_UPSTREAM_ERROR
    assert json.loads(capsys.readouterr().out)["error_code"] == "UPSTREAM_ERROR"


def test_bus_trips_top_level_freshness_consistency_across_all_modes(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_MIX")
    backend = FakeCredentialBackend(tok)

    rows_ca = {"isSuccess": True, "data": [{"objId": "CA1", "fcsj": "18:00", "yyrs": 5, "kyyrs": "30", "sfkyy": True}]}
    rows_yy = {"isSuccess": True, "data": [{"objId": "YY1", "fcsj": "18:30", "yyrs": 5, "kyyrs": "30", "sfkyy": True}]}

    # 1. Pure live (both routes fetched live) -> from_cache=False
    assert run_cli(
        ["bus", "trips", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": rows_ca, "R_YY_CA": rows_yy}),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    out_live = json.loads(capsys.readouterr().out)
    assert out_live["from_cache"] is False
    assert out_live["fetched_at"] == "2026-12-02T12:00:00+08:00"

    # 2. Pure cache (both routes hit cache) -> from_cache=True
    assert run_cli(
        ["bus", "trips", "--date", "2026-12-03"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": AssertionError("cache hit")}),
        now_dt=dt_campus(2026, 12, 2, 12, 1),
    ) == EXIT_OK
    out_cache = json.loads(capsys.readouterr().out)
    assert out_cache["from_cache"] is True
    assert out_cache["fetched_at"] == "2026-12-02T12:00:00+08:00"

    # 3. Mixed (长安 cached at 12:00, 友谊 fetched live at 12:02 on new date 2026-12-04) -> top from_cache=True & earliest time
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": rows_ca}),
        now_dt=dt_campus(2026, 12, 2, 12, 0),
    ) == EXIT_OK
    _ = capsys.readouterr()

    assert run_cli(
        ["bus", "trips", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_YY_CA": rows_yy}),
        now_dt=dt_campus(2026, 12, 2, 12, 2),
    ) == EXIT_OK
    out_mix = json.loads(capsys.readouterr().out)
    assert out_mix["from_cache"] is True
    assert out_mix["fetched_at"] == "2026-12-02T12:00:00+08:00"
    rf_mix = out_mix["data"]["route_freshness"]
    assert rf_mix["长安到友谊"]["from_cache"] is True and rf_mix["长安到友谊"]["fetched_at"] == "2026-12-02T12:00:00+08:00"
    assert rf_mix["友谊到长安"]["from_cache"] is False and rf_mix["友谊到长安"]["fetched_at"] == "2026-12-02T12:02:00+08:00"

    # 4. Single-route stale fallback + sibling live -> from_cache=True, any_stale=True
    assert run_cli(
        ["bus", "trips", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(
            trips_by_route={
                "R_CA_YY": UpstreamError("503", stage="api_fetch", http_status=503),
                "R_YY_CA": rows_yy,
            }
        ),
        now_dt=dt_campus(2026, 12, 2, 12, 10),
    ) == EXIT_OK
    out_fb = json.loads(capsys.readouterr().out)
    assert out_fb["from_cache"] is True
    assert out_fb["fetched_at"] == "2026-12-02T12:00:00+08:00"
    assert out_fb["data"]["any_stale"] is True

    # 5. No matching routes -> top-level from_cache & fetched_at reflect actual route-catalog source
    other_route_only = {
        "isSuccess": True,
        "data": {
            "filteredBusRoutes": [
                {
                    "Objid": "R_OTHER",
                    "Type": "通勤车",
                    "Name": "太仓环线",
                    "StartStation": "太仓校区",
                    "EndStation": "高铁站",
                }
            ],
            "reservationDays": {"TQYYXZTS": "2"},
        },
    }
    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--fresh"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(routes_resp=other_route_only),
        now_dt=dt_campus(2026, 12, 2, 12, 20),
    ) == EXIT_OK
    out_empty_live = json.loads(capsys.readouterr().out)
    assert out_empty_live["from_cache"] is False
    assert out_empty_live["fetched_at"] == "2026-12-02T12:20:00+08:00"

    assert run_cli(
        ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
        paths=isolated_paths,
        credential_backend=backend,
        transport_factory_override=lambda: FakeBusTransport(routes_resp=AssertionError("routes cache hit")),
        now_dt=dt_campus(2026, 12, 2, 12, 25),
    ) == EXIT_OK
    out_empty_cache = json.loads(capsys.readouterr().out)
    assert out_empty_cache["from_cache"] is True
    assert out_empty_cache["fetched_at"] == "2026-12-02T12:20:00+08:00"


def test_bus_trips_and_reservations_fresh_debounce_and_event_expiry(
    isolated_paths: AppPaths, capsys: pytest.CaptureFixture[str]
) -> None:
    """`bus trips --fresh` honors 15s debounce unless event-expired (e.g. 11:30 release); `bus reservations --fresh` honors 15s debounce."""
    from datetime import datetime
    from nwpu_campus.errors import CAMPUS_TZ

    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_DEBOUNCE")
    backend = FakeCredentialBackend(initial_token=tok)

    trip_unopened = {
        "isSuccess": True,
        "data": [
            {
                "objId": "T_REL",
                "fcsj": "18:00",
                "yyrs": 0,
                "kyyrs": "50",
                "sfkyy": False,
                "tsxx": "2026-12-02 11:30 开放预约",
                "yyjzxx": None,
            }
        ],
    }
    trip_opened = {
        "isSuccess": True,
        "data": [
            {
                "objId": "T_REL",
                "fcsj": "18:00",
                "yyrs": 2,
                "kyyrs": "50",
                "sfkyy": True,
                "tsxx": None,
                "yyjzxx": "2026-12-04 17:30截止预约",
            }
        ],
    }

    # Initial fetch at 11:29:50
    t0 = FakeBusTransport(trips_by_route={"R_CA_YY": trip_unopened})
    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: t0,
            now_dt=datetime(2026, 12, 2, 11, 29, 50, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    _ = capsys.readouterr()

    # At 11:29:55 (5s elapsed, before 11:30 release) -> --fresh hits debounce
    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit debounce")),
            now_dt=datetime(2026, 12, 2, 11, 29, 55, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_deb = json.loads(capsys.readouterr().out)
    assert out_deb["from_cache"] is True
    assert any("防抖" in w for w in out_deb["warnings"])

    # At 11:30:01 (11s elapsed < 15s, but past 11:30 release effective_expires_at) -> refreshes live
    t_rel = FakeBusTransport(trips_by_route={"R_CA_YY": trip_opened})
    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: t_rel,
            now_dt=datetime(2026, 12, 2, 11, 30, 1, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_rel = json.loads(capsys.readouterr().out)
    assert out_rel["from_cache"] is False
    assert out_rel["data"]["trips"][0]["booking_status"] == "open"

    # bus reservations --fresh: debounce within 15s, refresh past 15s
    t_res0 = FakeBusTransport()
    assert (
        run_cli(
            ["bus", "reservations"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: t_res0,
            now_dt=datetime(2026, 12, 2, 14, 0, 0, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    _ = capsys.readouterr()

    assert (
        run_cli(
            ["bus", "reservations", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: (_ for _ in ()).throw(AssertionError("should hit reservations debounce")),
            now_dt=datetime(2026, 12, 2, 14, 0, 10, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_rdeb = json.loads(capsys.readouterr().out)
    assert out_rdeb["from_cache"] is True
    assert any("防抖" in w for w in out_rdeb["warnings"])

    t_res1 = FakeBusTransport()
    assert (
        run_cli(
            ["bus", "reservations", "--fresh"],
            paths=isolated_paths,
            credential_backend=backend,
            transport_factory_override=lambda: t_res1,
            now_dt=datetime(2026, 12, 2, 14, 0, 20, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_rlive = json.loads(capsys.readouterr().out)
    assert out_rlive["from_cache"] is False
    assert any(c[0] == "reservations" for c in t_res1.calls)


def test_bus_trips_single_route_crossing_open_at_marks_stale_and_blocks_fresh_reuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Single-route fetch spanning open_at while returning sfkyy=False marks unknown_stale and never serves as fresh cache or debounce hit."""
    from datetime import datetime
    from nwpu_campus.errors import CAMPUS_TZ

    tok = make_fake_jwt("2099000001", FUTURE_EXP, "BUS_CROSS_OPEN")
    backend = FakeCredentialBackend(initial_token=tok)

    unopened_row = {
        "objId": "T_REL",
        "fcsj": "18:00",
        "yyrs": 0,
        "kyyrs": "50",
        "sfkyy": False,
        "tsxx": "2026-12-02 11:30 开放预约",
        "yyjzxx": None,
    }
    opened_row = {
        "objId": "T_REL",
        "fcsj": "18:00",
        "yyrs": 3,
        "kyyrs": "50",
        "sfkyy": True,
        "tsxx": None,
        "yyjzxx": "2026-12-04 17:30截止预约",
    }

    def _mk_paths(name: str) -> AppPaths:
        d = tmp_path / f"{name}_data"
        c = tmp_path / f"{name}_cache"
        return AppPaths(d, c, True, True, "<custom-dir>", "<custom-dir>")

    def _run_crossing_fetch(paths: AppPaths, *, extra_args: list[str] | None = None) -> dict[str, Any]:
        clock = [datetime(2026, 12, 2, 11, 29, 59, tzinfo=CAMPUS_TZ)]

        def _cross_fetch(_d: str, _rid: str) -> dict[str, Any]:
            clock[0] = datetime(2026, 12, 2, 11, 30, 1, tzinfo=CAMPUS_TZ)
            return {"isSuccess": True, "data": [unopened_row]}

        tr = FakeBusTransport(trips_by_route={"R_CA_YY": _cross_fetch})
        rc = run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", *(extra_args or [])],
            paths=paths,
            credential_backend=backend,
            transport_factory_override=lambda: tr,
            now_fn=lambda: clock[0],
        )
        assert rc == EXIT_OK
        return json.loads(capsys.readouterr().out)

    # Case 1: 11:29:59 -> 11:30:01 unopened response marked unknown_stale and excluded from --available-only
    p1 = _mk_paths("c1")
    out1 = _run_crossing_fetch(p1)
    assert out1["data"]["any_stale"] is True
    assert out1["data"]["route_freshness"]["长安到友谊"]["stale"] is True
    assert out1["data"]["trips"][0]["booking_status"] == "unknown_stale"
    assert out1["data"]["trips"][0]["stale"] is True
    assert any("放票" in w for w in out1["warnings"])

    p1_avail = _mk_paths("c1_avail")
    out1_avail = _run_crossing_fetch(p1_avail, extra_args=["--available-only"])
    assert out1_avail["data"]["any_stale"] is True
    assert out1_avail["data"]["trips"] == []

    # Subsequent --fresh within 15s debounce (11:30:05) refreshes live instead of reusing crossing snapshot
    tr_deb = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": [opened_row]}})
    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04", "--fresh"],
            paths=p1,
            credential_backend=backend,
            transport_factory_override=lambda: tr_deb,
            now_dt=datetime(2026, 12, 2, 11, 30, 5, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_deb = json.loads(capsys.readouterr().out)
    assert out_deb["from_cache"] is False
    assert out_deb["data"]["trips"][0]["booking_status"] == "open"
    assert [c for c in tr_deb.calls if c[0] == "trips"] == [("trips", ("2026/12/4", "R_CA_YY"))]

    # Independent subsequent normal query at 11:31:01 also refreshes live
    p2 = _mk_paths("c2")
    _ = _run_crossing_fetch(p2)
    tr_norm = FakeBusTransport(trips_by_route={"R_CA_YY": {"isSuccess": True, "data": [opened_row]}})
    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
            paths=p2,
            credential_backend=backend,
            transport_factory_override=lambda: tr_norm,
            now_dt=datetime(2026, 12, 2, 11, 31, 1, tzinfo=CAMPUS_TZ),
        )
        == EXIT_OK
    )
    out_norm = json.loads(capsys.readouterr().out)
    assert out_norm["from_cache"] is False
    assert out_norm["data"]["any_stale"] is False
    assert out_norm["data"]["trips"][0]["booking_status"] == "open"
    assert [c for c in tr_norm.calls if c[0] == "trips"] == [("trips", ("2026/12/4", "R_CA_YY"))]

    # Control A: request initiated after release (11:30:01 -> 11:30:02) still returning sfkyy=False stays not_open_yet & fresh
    p_after = _mk_paths("after")
    clk_after = [datetime(2026, 12, 2, 11, 30, 1, tzinfo=CAMPUS_TZ)]

    def _after_fetch(_d: str, _rid: str) -> dict[str, Any]:
        clk_after[0] = datetime(2026, 12, 2, 11, 30, 2, tzinfo=CAMPUS_TZ)
        return {"isSuccess": True, "data": [unopened_row]}

    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
            paths=p_after,
            credential_backend=backend,
            transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": _after_fetch}),
            now_fn=lambda: clk_after[0],
        )
        == EXIT_OK
    )
    out_after = json.loads(capsys.readouterr().out)
    assert out_after["data"]["any_stale"] is False
    assert out_after["data"]["trips"][0]["booking_status"] == "not_open_yet"
    assert out_after["data"]["trips"][0]["stale"] is False

    # Control B: crossing request returning sfkyy=True (even with residual tsxx) evaluates open and caches normally
    p_open = _mk_paths("cross_open")
    clk_open = [datetime(2026, 12, 2, 11, 29, 59, tzinfo=CAMPUS_TZ)]

    def _cross_opened(_d: str, _rid: str) -> dict[str, Any]:
        clk_open[0] = datetime(2026, 12, 2, 11, 30, 1, tzinfo=CAMPUS_TZ)
        return {"isSuccess": True, "data": [{**opened_row, "tsxx": "2026-12-02 11:30 开放预约"}]}

    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-04"],
            paths=p_open,
            credential_backend=backend,
            transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": _cross_opened}),
            now_fn=lambda: clk_open[0],
        )
        == EXIT_OK
    )
    out_open = json.loads(capsys.readouterr().out)
    assert out_open["data"]["any_stale"] is False
    assert out_open["data"]["trips"][0]["booking_status"] == "open"
    assert out_open["data"]["trips"][0]["stale"] is False

    # Control C: crossing request still respects departed and past_deadline priority
    p_prio = _mk_paths("prio")
    clk_prio = [datetime(2026, 12, 2, 11, 29, 59, tzinfo=CAMPUS_TZ)]

    def _cross_prio(_d: str, _rid: str) -> dict[str, Any]:
        clk_prio[0] = datetime(2026, 12, 2, 11, 30, 1, tzinfo=CAMPUS_TZ)
        return {
            "isSuccess": True,
            "data": [
                {"objId": "T_DEP", "fcsj": "11:30", "yyrs": 0, "kyyrs": "50", "sfkyy": False, "tsxx": "2026-12-02 11:30 开放预约"},
                {
                    "objId": "T_DL",
                    "fcsj": "12:00",
                    "yyrs": 0,
                    "kyyrs": "50",
                    "sfkyy": False,
                    "tsxx": "2026-12-02 11:30 开放预约",
                    "yyjzxx": "2026-12-02 11:30截止预约",
                },
            ],
        }

    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-02", "--include-departed"],
            paths=p_prio,
            credential_backend=backend,
            transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": _cross_prio}),
            now_fn=lambda: clk_prio[0],
        )
        == EXIT_OK
    )
    by_id_prio = {t["trip_id"]: t for t in json.loads(capsys.readouterr().out)["data"]["trips"]}
    assert by_id_prio["T_DEP"]["booking_status"] == "closed" and by_id_prio["T_DEP"]["closed_reason"] == "departed"
    assert by_id_prio["T_DL"]["booking_status"] == "closed" and by_id_prio["T_DL"]["closed_reason"] == "past_deadline"

    # Control D: single-route fetch crossing an earlier trip's deadline_at keeps later trips on the route open & fresh
    p_dl = _mk_paths("dl_cross")
    clk_dl = [datetime(2026, 12, 2, 13, 29, 59, tzinfo=CAMPUS_TZ)]

    def _cross_dl(_d: str, _rid: str) -> dict[str, Any]:
        clk_dl[0] = datetime(2026, 12, 2, 13, 30, 1, tzinfo=CAMPUS_TZ)
        return {
            "isSuccess": True,
            "data": [
                {"objId": "T_EARLY", "fcsj": "14:00", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 13:30截止预约"},
                {"objId": "T_LATE", "fcsj": "18:00", "yyrs": 10, "kyyrs": "50", "sfkyy": True, "yyjzxx": "2026-12-02 17:30截止预约"},
            ],
        }

    assert (
        run_cli(
            ["bus", "trips", "--origin", "长安", "--dest", "友谊", "--date", "2026-12-02"],
            paths=p_dl,
            credential_backend=backend,
            transport_factory_override=lambda: FakeBusTransport(trips_by_route={"R_CA_YY": _cross_dl}),
            now_fn=lambda: clk_dl[0],
        )
        == EXIT_OK
    )
    out_dl = json.loads(capsys.readouterr().out)
    assert out_dl["data"]["any_stale"] is False
    by_id_dl = {t["trip_id"]: t for t in out_dl["data"]["trips"]}
    assert by_id_dl["T_EARLY"]["booking_status"] == "closed" and by_id_dl["T_EARLY"]["closed_reason"] == "past_deadline"
    assert by_id_dl["T_LATE"]["booking_status"] == "open" and by_id_dl["T_LATE"]["stale"] is False
