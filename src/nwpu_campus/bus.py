"""Campus bus orchestration: account-bound caching, event-aware TTL, fallback, `bus trips` & `bus reservations`."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from nwpu_campus.auth import (
    AuthContext,
    commit_private_cache,
    guard_private_upstream_error,
    verify_active_session,
)
from nwpu_campus.bus_core import (
    CleanBusRoute,
    clean_bus_reservations,
    clean_bus_routes,
    compute_effective_expires_at,
    crossed_unopened_release_window,
    evaluate_bus_trips,
    extract_raw_bus_reservations,
    extract_raw_bus_routes,
    extract_raw_bus_trips,
    filter_routes,
    parse_advance_booking_days,
)
from nwpu_campus.campus import parse_target_date
from nwpu_campus.errors import UpstreamError
from nwpu_campus.paths import AppPaths, now_campus
from nwpu_campus.store import (
    load_bus_cache,
    merge_bus_cache_unlocked,
    parse_iso_dt,
)

BUS_TTL_MINUTES = 3
BUS_ROUTES_TTL_HOURS = 24


class BusTransport(Protocol):
    """Minimal read-only transport interface satisfied by BrowserSession and test fakes."""

    warnings: list[str]

    def hq_bus_get_routes(self, *, bus_type: str = "通勤车") -> dict[str, Any]: ...
    def hq_bus_get_reserve_info_list(self, date_slash: str, route_id: str, *, bus_type: str = "通勤车") -> dict[str, Any]: ...
    def hq_bus_get_my_appointments(self, *, status: str = "待核验") -> dict[str, Any]: ...


def _format_bus_date_slash(d: date) -> str:
    return f"{d.year}/{d.month}/{d.day}"


def _close_transport(transport: Any) -> None:
    if transport is not None and hasattr(transport, "__exit__"):
        transport.__exit__(None, None, None)


def query_bus_trips(
    paths: AppPaths,
    config: dict[str, Any],
    auth_ctx: AuthContext,
    *,
    origin_arg: str | None = None,
    dest_arg: str | None = None,
    date_arg: str | None = None,
    after_arg: str | None = None,
    before_arg: str | None = None,
    available_only: bool = False,
    include_departed: bool = False,
    fresh: bool = False,
    transport_factory: Callable[[], BusTransport],
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ttl_minutes: int = BUS_TTL_MINUTES,
) -> dict[str, Any]:
    """Query commuter bus trips with account-bound cache, event-aware TTL, and 5-state evaluation."""
    get_now: Callable[[], datetime] = now_fn if now_fn is not None else (lambda: now_dt if now_dt is not None else now_campus())
    current_now = get_now()
    today = current_now.date()
    target_date = parse_target_date(date_arg, today=today)
    target_date_str = target_date.isoformat()
    debounce_sec = int(config.get("debounce_seconds", 15))

    # Validate --after / --before before opening browser.
    if after_arg or before_arg:
        evaluate_bus_trips([], target_date, now_dt=current_now, after_arg=after_arg, before_arg=before_arg)

    warnings: list[str] = []
    verify_active_session(paths, auth_ctx)
    cached = load_bus_cache(paths, expected_account_hash=auth_ctx.account_hash)
    transport: BusTransport | None = None

    def _get_transport() -> BusTransport:
        nonlocal transport
        if transport is None:
            transport = transport_factory()
            if hasattr(transport, "__enter__"):
                transport.__enter__()
        return transport

    with guard_private_upstream_error(paths, auth_ctx):
        try:
            routes_block = cached.get("routes") if isinstance(cached, dict) else None
            routes_fetched_dt = parse_iso_dt(routes_block.get("fetched_at")) if isinstance(routes_block, dict) else None
            need_routes = (
                routes_block is None
                or routes_fetched_dt is None
                or not routes_block.get("items")
                or (current_now - routes_fetched_dt) >= timedelta(hours=BUS_ROUTES_TTL_HOURS)
                or (fresh and (current_now - routes_fetched_dt).total_seconds() >= debounce_sec)
            )

            new_routes_block: dict[str, Any] | None = None
            if need_routes:
                try:
                    resp = _get_transport().hq_bus_get_routes(bus_type="通勤车")
                    raw_route_items, res_days = extract_raw_bus_routes(resp)
                    now_routes = get_now()
                    new_routes_block = {
                        "fetched_at": now_routes.isoformat(timespec="seconds"),
                        "source": "hq-bus",
                        "reservation_days": res_days,
                        "items": raw_route_items,
                    }
                    routes_block = new_routes_block
                except UpstreamError:
                    if routes_block is not None and routes_block.get("items"):
                        warnings.append("刷新校车线路列表失败，沿用已有线路缓存继续查询。")
                    else:
                        raise

            assert isinstance(routes_block, dict)
            all_routes = clean_bus_routes(routes_block.get("items") or [])
            selected_routes = filter_routes(all_routes, origin_arg=origin_arg, dest_arg=dest_arg)
            default_campus = config.get("default_campus")
            if default_campus and len(selected_routes) > 1:
                selected_routes.sort(key=lambda r: 0 if r.origin_campus == default_campus else 1)
            advance_days = parse_advance_booking_days(routes_block.get("reservation_days"))

            cached_date_map = (
                (cached.get("trips") or {}).get(target_date_str)
                if isinstance(cached, dict) and isinstance(cached.get("trips"), dict)
                else None
            )
            if not isinstance(cached_date_map, dict):
                cached_date_map = {}

            collected_routes: list[tuple[CleanBusRoute, list[dict[str, Any]], bool, datetime | None, str, str, bool]] = []
            trip_updates: dict[str, dict[str, Any]] = {}
            any_debounced = False

            date_slash = _format_bus_date_slash(target_date)

            for route in selected_routes:
                c_block = cached_date_map.get(route.obj_id)
                c_rows = c_block.get("rows") if isinstance(c_block, dict) and isinstance(c_block.get("rows"), list) else None
                c_fetched_str = c_block.get("fetched_at") if isinstance(c_block, dict) else None
                c_fetched_dt = parse_iso_dt(c_fetched_str) if isinstance(c_fetched_str, str) else None
                c_source = str(c_block.get("source") or "hq-bus") if isinstance(c_block, dict) else "hq-bus"

                check_now = get_now()
                use_cache = False
                if c_rows is not None and c_fetched_dt is not None and isinstance(c_fetched_str, str):
                    age_sec = (check_now - c_fetched_dt).total_seconds()
                    eff_exp = compute_effective_expires_at(c_rows, c_fetched_dt, ttl_minutes=ttl_minutes)
                    if fresh:
                        if 0 <= age_sec < debounce_sec and check_now < eff_exp:
                            use_cache = True
                            any_debounced = True
                    elif check_now < eff_exp:
                        use_cache = True

                if use_cache and c_rows is not None and isinstance(c_fetched_str, str):
                    collected_routes.append((route, c_rows, False, c_fetched_dt, c_fetched_str, c_source, True))
                    continue

                try:
                    tr = _get_transport()
                    req_start = get_now()
                    t_resp = tr.hq_bus_get_reserve_info_list(date_slash, route.obj_id, bus_type=route.bus_type)
                    raw_rows = extract_raw_bus_trips(t_resp)
                    live_now = get_now()
                    # Anchor unopened release-crossing snapshots to req_start so eval_now and cache/debounce reject them.
                    snap_dt = req_start if crossed_unopened_release_window(raw_rows, req_start, live_now) else live_now
                    snap_ts = snap_dt.isoformat(timespec="seconds")
                    trip_updates[route.obj_id] = {
                        "fetched_at": snap_ts,
                        "source": "hq-bus",
                        "rows": raw_rows,
                    }
                    collected_routes.append((route, raw_rows, False, snap_dt, snap_ts, "hq-bus", False))
                except UpstreamError:
                    if c_rows is not None and isinstance(c_fetched_str, str):
                        collected_routes.append((route, c_rows, True, c_fetched_dt, c_fetched_str, c_source, True))
                        warnings.append(
                            f"「{route.name}」班次实时刷新失败，回退至 {c_fetched_str} 过期缓存（余位与可约态已标为 unknown_stale，不计入可约班次）。"
                        )
                    else:
                        raise

            if transport is not None and getattr(transport, "warnings", None):
                warnings.extend(transport.warnings)
        finally:
            _close_transport(transport)

    if new_routes_block is not None or trip_updates:
        commit_date = get_now().date()
        commit_private_cache(
            paths,
            auth_ctx,
            lambda: merge_bus_cache_unlocked(
                paths,
                auth_ctx.account_hash,
                routes=new_routes_block,
                trip_updates={target_date_str: trip_updates} if trip_updates else None,
                today=commit_date,
            ),
        )

    # Re-verify active session before returning any private data (covers cache-hit and all-fallback paths).
    verify_active_session(paths, auth_ctx)

    if any_debounced:
        warnings.append(f"距离上次校车刷新不足 {debounce_sec} 秒，已命中防抖保护直接返回最新缓存。")

    # Evaluate all routes against one unified post-fetch timestamp so mid-query expiry stays consistent.
    eval_now = get_now()
    route_blocks: list[tuple[CleanBusRoute, list[dict[str, Any]], bool, str, str | None]] = []
    route_freshness: dict[str, dict[str, Any]] = {}
    any_stale = False

    for route, rows, refresh_failed, fetched_dt, fetched_str, src, from_cache_flag in collected_routes:
        if refresh_failed:
            data_is_fresh = False
            stale_reason: str | None = "refresh_failed"
        elif fetched_dt is not None:
            eff_exp = compute_effective_expires_at(rows, fetched_dt, ttl_minutes=ttl_minutes)
            if eval_now < eff_exp:
                data_is_fresh = True
                stale_reason = None
            else:
                data_is_fresh = False
                stale_reason = "expired_during_query"
                warnings.append(
                    f"「{route.name}」在本次查询期间已到达有效期或放票时间点（快照时间 {fetched_str}），相关班次已标为 unknown_stale 并排除出可约列表，建议重新查询。"
                )
        else:
            data_is_fresh = False
            stale_reason = "refresh_failed"

        if not data_is_fresh:
            any_stale = True
        route_blocks.append((route, rows, data_is_fresh, fetched_str, stale_reason))
        route_freshness[route.name] = {
            "route_id": route.obj_id,
            "fetched_at": fetched_str,
            "from_cache": from_cache_flag,
            "stale": not data_is_fresh,
            "source": src,
        }

    computed = evaluate_bus_trips(
        route_blocks,
        target_date,
        now_dt=eval_now,
        after_arg=after_arg,
        before_arg=before_arg,
        available_only=available_only,
        include_departed=include_departed,
    )

    if target_date < eval_now.date() and not include_departed and computed["summary"]["departed_filtered_count"] > 0:
        warnings.append("所查日期早于今天，班次均已发车并已默认过滤；如需查看历史排班请加 --include-departed。")

    fetched_times = [info["fetched_at"] for info in route_freshness.values() if info.get("fetched_at")]
    routes_from_cache = new_routes_block is None
    if route_freshness:
        top_fetched_at = min(fetched_times) if fetched_times else routes_block.get("fetched_at")
        top_from_cache = any(info["from_cache"] for info in route_freshness.values())
    else:
        top_fetched_at = routes_block.get("fetched_at")
        top_from_cache = routes_from_cache

    return {
        "ok": True,
        "fetched_at": top_fetched_at,
        "from_cache": top_from_cache,
        "source": "hq-bus",
        "warnings": warnings,
        "data": {
            "date": target_date_str,
            "advance_booking_days": advance_days,
            "routes": [
                {
                    "route_id": r.obj_id,
                    "name": r.name,
                    "origin": r.start_station,
                    "dest": r.end_station,
                    "origin_campus": r.origin_campus,
                    "dest_campus": r.dest_campus,
                    "student_charge": r.student_charge,
                    "staff_charge": r.staff_charge,
                }
                for r in selected_routes
            ],
            "route_freshness": route_freshness,
            "any_stale": any_stale,
            "filters": {
                "origin": origin_arg,
                "dest": dest_arg,
                "after": after_arg,
                "before": before_arg,
                "available_only": available_only,
                "include_departed": include_departed,
            },
            "summary": computed["summary"],
            "trips": computed["trips"],
        },
    }


def query_bus_reservations(
    paths: AppPaths,
    config: dict[str, Any],
    auth_ctx: AuthContext,
    *,
    fresh: bool = False,
    transport_factory: Callable[[], BusTransport],
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ttl_minutes: int = BUS_TTL_MINUTES,
) -> dict[str, Any]:
    """Query current user's personal commuter bus reservations (read-only, account-bound cache)."""
    get_now: Callable[[], datetime] = now_fn if now_fn is not None else (lambda: now_dt if now_dt is not None else now_campus())
    current_now = get_now()
    debounce_sec = int(config.get("debounce_seconds", 15))
    warnings: list[str] = []

    verify_active_session(paths, auth_ctx)
    cached = load_bus_cache(paths, expected_account_hash=auth_ctx.account_hash)
    res_block = cached.get("reservations") if isinstance(cached, dict) else None
    c_rows = res_block.get("rows") if isinstance(res_block, dict) and isinstance(res_block.get("rows"), list) else None
    c_fetched_str = res_block.get("fetched_at") if isinstance(res_block, dict) else None
    c_fetched_dt = parse_iso_dt(c_fetched_str) if isinstance(c_fetched_str, str) else None

    use_cache = False
    debounced = False
    if c_rows is not None and c_fetched_dt is not None and isinstance(c_fetched_str, str):
        age_sec = (current_now - c_fetched_dt).total_seconds()
        if fresh:
            if 0 <= age_sec < debounce_sec:
                use_cache = True
                debounced = True
        elif current_now < c_fetched_dt + timedelta(minutes=max(1, ttl_minutes)):
            use_cache = True

    if use_cache and c_rows is not None and isinstance(c_fetched_str, str):
        verify_active_session(paths, auth_ctx)
        if debounced:
            warnings.append(f"距离上次预约刷新不足 {debounce_sec} 秒，已命中防抖保护直接返回最新缓存。")
        cleaned = clean_bus_reservations(c_rows)
        return {
            "ok": True,
            "fetched_at": c_fetched_str,
            "from_cache": True,
            "source": "hq-bus",
            "warnings": warnings,
            "data": {
                "stale": False,
                "total_count": len(cleaned),
                "pending_count": sum(1 for r in cleaned if r.get("status") == "待核验"),
                "reservations": cleaned,
            },
        }

    transport: BusTransport | None = None
    all_status_ok = True
    fallback_to_cache = False
    merged_raw: list[dict[str, Any]] = []
    live_ts = ""
    new_block: dict[str, Any] | None = None
    with guard_private_upstream_error(paths, auth_ctx):
        try:
            transport = transport_factory()
            if hasattr(transport, "__enter__"):
                transport.__enter__()

            primary_resp = transport.hq_bus_get_my_appointments(status="待核验")
            merged_raw = list(extract_raw_bus_reservations(primary_resp))

            # Only cache as a complete snapshot when both pending and unfiltered queries succeed.
            try:
                all_resp = transport.hq_bus_get_my_appointments(status="")
                merged_raw.extend(extract_raw_bus_reservations(all_resp))
            except UpstreamError:
                all_status_ok = False
                warnings.append("补充拉取全部状态预约记录失败，当前仅返回「待核验」实时预约（未覆盖完整预约缓存）。")

            if getattr(transport, "warnings", None):
                warnings.extend(transport.warnings)

            live_now = get_now()
            live_ts = live_now.isoformat(timespec="seconds")
            new_block = {
                "fetched_at": live_ts,
                "source": "hq-bus",
                "rows": merged_raw,
            }
        except UpstreamError:
            if c_rows is not None and isinstance(c_fetched_str, str):
                fallback_to_cache = True
            else:
                raise
        finally:
            _close_transport(transport)

    if fallback_to_cache:
        assert c_rows is not None and isinstance(c_fetched_str, str)
        verify_active_session(paths, auth_ctx)
        warnings.append(f"个人校车预约实时刷新失败，回退至 {c_fetched_str} 旧缓存（可能已过时）。")
        cleaned = clean_bus_reservations(c_rows)
        return {
            "ok": True,
            "fetched_at": c_fetched_str,
            "from_cache": True,
            "source": "hq-bus",
            "warnings": warnings,
            "data": {
                "stale": True,
                "total_count": len(cleaned),
                "pending_count": sum(1 for r in cleaned if r.get("status") == "待核验"),
                "reservations": cleaned,
            },
        }

    assert new_block is not None
    if all_status_ok:
        commit_private_cache(
            paths,
            auth_ctx,
            lambda: merge_bus_cache_unlocked(
                paths,
                auth_ctx.account_hash,
                reservations=new_block,
                today=get_now().date(),
            ),
        )
    else:
        verify_active_session(paths, auth_ctx)

    cleaned = clean_bus_reservations(merged_raw)
    return {
        "ok": True,
        "fetched_at": live_ts,
        "from_cache": False,
        "source": "hq-bus",
        "warnings": warnings,
        "data": {
            "stale": False,
            "total_count": len(cleaned),
            "pending_count": sum(1 for r in cleaned if r.get("status") == "待核验"),
            "reservations": cleaned,
        },
    }
