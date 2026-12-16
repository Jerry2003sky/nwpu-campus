"""Idle classroom orchestration: metadata sync, Entry A/B caching & fallback, `rooms free` & `rooms detail`."""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from nwpu_campus.campus import (
    BUILDING_SINGLE_ALIASES,
    BUILTIN_BUILDINGS,
    CAMPUS_DISPLAY,
    CAMPUS_JWXT_IDS,
    SMALL_ROOM_SEATS_THRESHOLD,
    QueryWindow,
    normalize_campus,
    parse_floor_arg,
    parse_room_name,
    parse_target_date,
    resolve_building_targets,
    resolve_effective_schedule,
)
from nwpu_campus.catalog_core import resolve_room_occupancy_clues
from nwpu_campus.errors import (
    AmbiguousTargetError,
    AuthRequiredError,
    InvalidArgsError,
    OutOfSemesterError,
    UpstreamError,
    build_schema_diff,
)
from nwpu_campus.paths import AppPaths, now_campus
from nwpu_campus.rooms_clean import (
    RoomRecord,
    clean_entry_a_weeks,
    clean_entry_b_fallback_rooms,
    clean_meta_campus,
    extract_raw_entry_a_buildings,
    extract_raw_entry_a_day_rows,
    extract_raw_entry_a_weeks,
    extract_raw_entry_b_buildings,
    extract_raw_entry_b_rooms,
    extract_raw_entry_b_schedule,
    fuse_room_records,
    get_meta_building_names,
    get_meta_schedule_raw,
)
from nwpu_campus.rooms_compute import (
    compute_day_spans,
    compute_zero_match_certainty,
    evaluate_fallback_rooms,
    evaluate_free_rooms,
    find_week_for_date,
    is_b_start_date_aligned,
    is_new_semester_weeks,
    layout_has_valid_units,
    resolve_query_window,
)
from nwpu_campus.store import (
    META_SCHEMA_VERSION,
    ROOMS_SCHEMA_VERSION,
    is_vacation_probe_cooled_down,
    load_courses_parts,
    load_meta,
    load_rooms_cache,
    load_sync_state,
    mark_vacation_probe,
    merge_rooms_building_week,
    parse_iso_dt,
    read_raw_week_day_entry,
    save_meta,
    update_sync_state,
)


class RoomTransport(Protocol):
    """Minimal transport interface satisfied by BrowserSession and test fakes."""

    warnings: list[str]

    def entry_a_get_json(self, path: str, *, params: dict[str, Any] | None = None, endpoint_template: str) -> Any: ...
    def entry_a_fetch_classrooms_concurrent(self, tasks: list[dict[str, Any]], *, concurrency: int = 6) -> dict[str, dict[str, Any]]: ...
    def entry_b_get_json(self, path: str, *, params: dict[str, Any] | None = None, endpoint_template: str) -> Any: ...
    def entry_b_post_json(self, path: str, *, payload: dict[str, Any], endpoint_template: str) -> Any: ...


def _is_jwxt_permission_denied(exc: UpstreamError, *, allow_http_403: bool = True) -> bool:
    if exc.final_page_category in ("access_denied", "jwxt_local_login"):
        return True
    return allow_http_403 and exc.http_status == 403


def _ensure_raw_campus_slot(meta: dict[str, Any], campus_key: str, now_dt: datetime) -> dict[str, Any]:
    meta.setdefault("schema_version", META_SCHEMA_VERSION)
    meta.setdefault("synced_at", now_dt.isoformat(timespec="seconds"))
    campuses = meta.setdefault("campuses", {})
    c_meta = campuses.get(campus_key)
    if not isinstance(c_meta, dict):
        c_meta = {
            "buildings": get_meta_building_names(meta, campus_key),
            "jwxt_building_ids": {},
            "weeks": [],
            "schedule": None,
            "schedule_verified": False,
            "jwxt_permission_denied": False,
            "rooms_by_building": {},
        }
        campuses[campus_key] = c_meta
    return c_meta


def resolve_entry_a_week_with_boundary(
    paths: AppPaths,
    campus_key: str,
    target_date: date,
    meta: dict[str, Any] | None,
    *,
    today: date,
    now_dt: datetime,
    fresh: bool,
    probe_weeks_fn: Any,
    resync_meta_fn: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map target_date to Entry A week with 3-state OUT_OF_SEMESTER, vacation cooldown, and semester sync."""
    meta_doc: dict[str, Any] = meta if isinstance(meta, dict) else {"schema_version": META_SCHEMA_VERSION, "synced_at": now_dt.isoformat(timespec="seconds"), "campuses": {}}
    clean_c = clean_meta_campus(meta_doc, campus_key)
    weeks = list(clean_c.weeks)

    if weeks:
        found = find_week_for_date(weeks, target_date)
        if found is not None:
            return found, meta_doc

        min_start = date.fromisoformat(weeks[0]["start_date"])
        max_end = date.fromisoformat(weeks[-1]["end_date"])

        if today >= min_start and target_date < min_start:
            raise OutOfSemesterError(
                f"目标日期（{target_date.isoformat()}）早于校方当前已发布教学周起始日（{min_start.isoformat()}），不支持历史空教室查询。",
                hint=f"请查询 {min_start.isoformat()} 至 {max_end.isoformat()} 之间的日期。",
                stage="compute",
                reason="date_before_published_weeks",
            )

        if today < min_start and target_date < min_start:
            raise OutOfSemesterError(
                f"目标日期（{target_date.isoformat()}）早于已预载下学期起始日（{min_start.isoformat()}），当前可能处于假期。",
                hint="寒暑假期间校车查询不受影响，可查询开学后的日期。",
                stage="compute",
                reason="outside_published_weeks",
            )

        state, _ = load_sync_state(paths, allow_write=False)
        cooled = (not fresh) and is_vacation_probe_cooled_down(state, campus_key, now=now_dt)
        did_probe = False

        if not cooled and probe_weeks_fn is not None:
            new_raw_weeks = probe_weeks_fn(campus_key)
            did_probe = True
            new_clean_weeks = clean_entry_a_weeks(new_raw_weeks) if new_raw_weeks else []
            if new_clean_weeks:
                if is_new_semester_weeks(weeks, new_clean_weeks):
                    if resync_meta_fn is not None:
                        meta_doc = resync_meta_fn()
                        weeks = list(clean_meta_campus(meta_doc, campus_key).weeks)
                    else:
                        c_slot = _ensure_raw_campus_slot(meta_doc, campus_key, now_dt)
                        c_slot["weeks"] = new_raw_weeks
                        c_slot["schedule"] = None
                        c_slot["schedule_verified"] = False
                        c_slot["rooms_by_building"] = {}
                        save_meta(paths, meta_doc)
                        weeks = new_clean_weeks
                else:
                    c_slot = _ensure_raw_campus_slot(meta_doc, campus_key, now_dt)
                    if new_raw_weeks != c_slot.get("weeks"):
                        c_slot["weeks"] = new_raw_weeks
                        save_meta(paths, meta_doc)
                    weeks = new_clean_weeks

                if weeks:
                    found = find_week_for_date(weeks, target_date)
                    if found is not None:
                        return found, meta_doc
                    max_end = date.fromisoformat(weeks[-1]["end_date"])

        if today <= max_end:
            raise OutOfSemesterError(
                f"目标日期（{target_date.isoformat()}）超出校方当前已发布教学周范围（截至 {max_end.isoformat()}），尚无空教室数据。",
                hint=f"当前仅可查询至 {max_end.isoformat()}。",
                stage="compute",
                reason="date_not_yet_published",
            )

        if did_probe:
            mark_vacation_probe(paths, campus_key, now=now_dt)
        raise OutOfSemesterError(
            f"当前日期与目标日期（{target_date.isoformat()}）均超出已发布教学周末尾（{max_end.isoformat()}），当前可能处于假期或新学期尚未发布。",
            hint="新学期发布后可加 --fresh 立即重新探测；校车与个人课表不受空教室冷却影响。",
            stage="compute",
            reason="outside_published_weeks",
        )

    if probe_weeks_fn is not None:
        new_raw_weeks = probe_weeks_fn(campus_key)
        new_clean_weeks = clean_entry_a_weeks(new_raw_weeks) if new_raw_weeks else []
        if new_clean_weeks:
            c_slot = _ensure_raw_campus_slot(meta_doc, campus_key, now_dt)
            c_slot["weeks"] = new_raw_weeks
            save_meta(paths, meta_doc)
            found = find_week_for_date(new_clean_weeks, target_date)
            if found is not None:
                return found, meta_doc
            return resolve_entry_a_week_with_boundary(
                paths, campus_key, target_date, meta_doc, today=today, now_dt=now_dt, fresh=False, probe_weeks_fn=None
            )

    raise OutOfSemesterError(
        f"未能获取{CAMPUS_DISPLAY[campus_key]}教学周表，无法定位 {target_date.isoformat()}。",
        hint="请运行 nwpu-campus rooms sync-meta 同步教学周元数据。",
        stage="compute",
        reason="outside_published_weeks",
    )


def _sync_entry_b_for_campus(
    transport: RoomTransport,
    campus_key: str,
    building_names: list[str],
    clean_weeks: list[dict[str, Any]],
    *,
    existing_size_hints: dict[str, int] | None = None,
    ref_date: date,
    require_jwxt_on_transient: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, int], dict[str, list[dict[str, Any]]], bool, bool, list[str]]:
    """Fetch and validate raw Entry B schedule, building IDs, and per-building rooms for one campus."""
    campus_id = CAMPUS_JWXT_IDS[campus_key]
    builtin_ids = {b["name"]: int(b["jwxt_id"]) for b in BUILTIN_BUILDINGS.get(campus_key, [])}
    size_hints = existing_size_hints or {}
    warnings: list[str] = []
    in_per_building_rooms_fetch = False

    try:
        layout_resp = transport.entry_b_get_json(
            "/student/ws/room-borrow/get-table-layout-campus",
            params={"campusId": campus_id},
            endpoint_template="jwxt:get-table-layout-campus",
        )
        valid_units = layout_has_valid_units(layout_resp)
        if not valid_units:
            raise UpstreamError(
                "教务作息接口响应结构或时间格式与预期不符，无法解析。",
                hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                stage="schema_parse",
                endpoint_template="jwxt:get-table-layout-campus",
                http_status=200,
                final_page_category="known_target",
                schema_diff=build_schema_diff("jwxt:get-table-layout-campus", ["courseUnits"], layout_resp),
            )
        aligned, _b_start, _sem_range = is_b_start_date_aligned(
            layout_resp.get("startDate") if isinstance(layout_resp, dict) else None,
            clean_weeks,
            ref_date=ref_date,
        )
        if not aligned:
            warnings.append(
                f"{CAMPUS_DISPLAY[campus_key]}入口 B 教务作息尚未对齐当前学期，暂使用内置作息并停用入口 B 兜底，后续查询将自动复查。"
            )
            return None, {}, {}, False, False, warnings

        verified_schedule = extract_raw_entry_b_schedule(layout_resp)

        jwxt_bldgs_resp = transport.entry_b_get_json(
            "/student/ws/room/get-buildings",
            params={"campusId": campus_id, "hasDataPermission": "false"},
            endpoint_template="jwxt:get-buildings",
        )
        jwxt_name_to_id = extract_raw_entry_b_buildings(jwxt_bldgs_resp)

        resolved_ids: dict[str, int] = {}
        room_tasks: list[dict[str, Any]] = []
        for bname in building_names:
            bid = jwxt_name_to_id.get(bname, builtin_ids.get(bname))
            if not isinstance(bid, int):
                continue
            resolved_ids[bname] = bid
            room_tasks.append(
                {
                    "key": bname,
                    "path": "/student/ws/room/get-rooms",
                    "params": {
                        "buildingId": bid,
                        "hasDataPermission": "false",
                        "hasUsableDepartPermission": "false",
                    },
                    "_size_hint": int(size_hints.get(bname, 20)),
                }
            )

        room_tasks.sort(key=lambda t: (-t["_size_hint"], t["key"]))
        wire_tasks = [{"key": t["key"], "path": t["path"], "params": t["params"]} for t in room_tasks]
        requested_room_bldgs = {t["key"] for t in wire_tasks}
        rooms_resp_by_bldg: dict[str, Any] = {}
        if wire_tasks:
            in_per_building_rooms_fetch = True
            concurrent_fn = getattr(transport, "entry_b_get_json_concurrent", None)
            if callable(concurrent_fn):
                rooms_resp_by_bldg = concurrent_fn(
                    wire_tasks,
                    endpoint_template="jwxt:get-rooms",
                    concurrency=6,
                )
            else:
                for t in wire_tasks:
                    rooms_resp_by_bldg[t["key"]] = transport.entry_b_get_json(
                        t["path"],
                        params=t["params"],
                        endpoint_template="jwxt:get-rooms",
                    )
            in_per_building_rooms_fetch = False

        rooms_by_building: dict[str, list[dict[str, Any]]] = {}
        for bname in building_names:
            if bname not in requested_room_bldgs:
                continue
            rooms_by_building[bname] = extract_raw_entry_b_rooms(rooms_resp_by_bldg.get(bname))

        return verified_schedule, resolved_ids, rooms_by_building, True, False, warnings
    except UpstreamError as exc:
        if _is_jwxt_permission_denied(exc, allow_http_403=not in_per_building_rooms_fetch):
            warnings.append(
                "当前账号无法访问本科教务元数据接口（jwxt），已优雅降级为入口 A 实时矩阵 + 内置作息表 + 门牌楼层/名称规则过滤（停用、虚拟与上课座位数未核验）。"
            )
            return None, {}, {}, False, True, warnings
        if require_jwxt_on_transient:
            raise
        warnings.append(
            "本科教务元数据接口（jwxt）暂时不可用，暂降级为内置作息并停用入口 B 兜底，后续查询将自动复查。"
        )
        return None, {}, {}, False, False, warnings


def _campus_requires_jwxt_on_transient(meta: dict[str, Any] | None, campus_key: str) -> bool:
    """Return True if existing validated meta verified Entry B for this campus (protects against transient 5xx)."""
    clean_c = clean_meta_campus(meta, campus_key)
    return clean_c.schedule_verified and not clean_c.jwxt_permission_denied


def sync_metadata(
    paths: AppPaths,
    transport: RoomTransport,
    *,
    now_dt: datetime | None = None,
    ref_date: date | None = None,
    require_jwxt_on_transient: bool | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Sync raw-fact meta.json (v2) from Entry A (buildings/weeks) + Entry B (schedules & room archive)."""
    current_now = now_dt if now_dt is not None else now_campus()
    effective_ref_date = ref_date if ref_date is not None else current_now.date()
    existing_meta = load_meta(paths) if require_jwxt_on_transient is None else None
    warnings: list[str] = []
    campuses_out: dict[str, Any] = {}

    for campus_key, campus_zh in CAMPUS_DISPLAY.items():
        bldg_resp = transport.entry_a_get_json(
            f"/api/idleclassroom/building/{urllib.parse.quote(campus_zh)}",
            endpoint_template="idle-classroom:building/{campus}",
        )
        raw_buildings = extract_raw_entry_a_buildings(bldg_resp)

        week_resp = transport.entry_a_get_json(
            f"/api/idleclassroom/week/{urllib.parse.quote(campus_zh)}",
            endpoint_template="idle-classroom:week/{campus}",
        )
        raw_weeks = extract_raw_entry_a_weeks(week_resp)
        clean_weeks = clean_entry_a_weeks(raw_weeks)

        campus_require_jwxt = (
            require_jwxt_on_transient
            if require_jwxt_on_transient is not None
            else _campus_requires_jwxt_on_transient(existing_meta, campus_key)
        )
        existing_hints = clean_meta_campus(existing_meta, campus_key).building_size_hints

        raw_schedule, jwxt_ids, rooms_by_bldg, sched_verified, perm_denied, b_warns = _sync_entry_b_for_campus(
            transport,
            campus_key,
            raw_buildings,
            clean_weeks,
            existing_size_hints=existing_hints,
            ref_date=effective_ref_date,
            require_jwxt_on_transient=campus_require_jwxt,
        )
        warnings.extend(b_warns)

        campuses_out[campus_key] = {
            "buildings": raw_buildings,
            "jwxt_building_ids": jwxt_ids,
            "weeks": raw_weeks,
            "schedule": raw_schedule,
            "schedule_verified": sched_verified,
            "jwxt_permission_denied": perm_denied,
            "rooms_by_building": rooms_by_bldg,
        }

    meta_doc: dict[str, Any] = {
        "schema_version": META_SCHEMA_VERSION,
        "synced_at": current_now.isoformat(timespec="seconds"),
        "campuses": campuses_out,
    }
    save_meta(paths, meta_doc)
    return meta_doc, warnings


def _calc_jwxt_week_num(meta: dict[str, Any] | None, campus_key: str, target_date: date) -> int | None:
    """Calculate jwxt week number only when Entry B schedule is verified and aligned with target semester."""
    clean_c = clean_meta_campus(meta, campus_key)
    if not clean_c.schedule_verified:
        return None
    aligned, b_start, sem_range = is_b_start_date_aligned(
        clean_c.schedule_raw.get("startDate"), clean_c.weeks, ref_date=target_date
    )
    if not aligned or b_start is None or sem_range is None:
        return None
    sem_min, sem_max, _ = sem_range
    if not (sem_min <= b_start <= target_date <= sem_max):
        return None
    return (target_date - b_start).days // 7 + 1


def _entry_b_fallback_free_list(
    transport: RoomTransport,
    meta: dict[str, Any] | None,
    campus_key: str,
    target_buildings: list[str],
    target_date: date,
    window: QueryWindow,
    *,
    floor_filter: set[int] | None,
    preferred_floors: Sequence[int] | set[int] | None = None,
    preferred_buildings: Sequence[str] | None = None,
    zone_filters: dict[str, set[str]] | None = None,
    min_seats: int | None,
    include_small: bool = False,
    limit: int,
    now_dt: datetime,
    extra_warnings: list[str] | None = None,
    schedule_unverified: bool = False,
    clock_based: bool = False,
) -> dict[str, Any]:
    """Entry B single-slice fallback when 0 buildings have usable Entry A data; never writes rooms.json."""
    clean_c = clean_meta_campus(meta, campus_key)
    jwxt_week = _calc_jwxt_week_num(meta, campus_key, target_date)
    bldg_ids = [clean_c.jwxt_building_ids[b] for b in target_buildings if b in clean_c.jwxt_building_ids]

    payload: dict[str, Any] = {
        "campusId": CAMPUS_JWXT_IDS[campus_key],
        "buildingIds": bldg_ids,
        "dateTimeSegmentCmd": {
            "startDate": target_date.isoformat(),
            "endDate": target_date.isoformat(),
            "startUnit": window.target_units[0],
            "endUnit": window.target_units[-1],
            "units": window.target_units,
            "week": jwxt_week,
            "weekday": target_date.isoweekday(),
        },
    }
    resp = transport.entry_b_post_json(
        "/student/ws/room-borrow/free-list",
        payload=payload,
        endpoint_template="jwxt:free-list",
    )

    fetched_at = now_dt.isoformat(timespec="seconds")
    records = clean_entry_b_fallback_rooms(
        campus_key,
        target_buildings,
        resp,
        clean_c,
        fetched_at=fetched_at,
    )
    computed = evaluate_fallback_rooms(
        records,
        floor_filter=floor_filter,
        preferred_floors=preferred_floors,
        preferred_buildings=preferred_buildings,
        zone_filters=zone_filters,
        min_seats=min_seats,
        include_small=include_small,
        limit=limit,
    )

    bldg_freshness = {
        b: {
            "source": "jwxt-free-list-fallback",
            "fetched_at": fetched_at,
            "from_cache": False,
            "stale": False,
            "status": "fallback_slice",
            "error": None,
        }
        for b in target_buildings
    }
    coverage: dict[str, Any] = {
        "requested_buildings": list(target_buildings),
        "covered_buildings": list(target_buildings),
        "missing_buildings": [],
        "unknown_excluded_count": computed["unknown_excluded_count"],
        "small_rooms_excluded_count": computed["small_rooms_excluded_count"],
    }
    if zone_filters:
        coverage["zone_filters"] = {k: sorted(v) for k, v in zone_filters.items()}
    effective_degraded = clean_c.metadata_degraded or schedule_unverified
    if computed["total_matched"] == 0:
        if schedule_unverified and clock_based:
            coverage["zero_match_certainty"] = "no_confirmed_match"
        else:
            coverage["zero_match_certainty"] = compute_zero_match_certainty(
                query_window_mode=window.mode,
                covered_count=len(target_buildings),
                requested_count=len(target_buildings),
                stale_building_count=0,
                unknown_excluded_count=computed["unknown_excluded_count"],
            )

    warnings = list(extra_warnings or [])
    warnings.append(
        "入口 A 全部不可用且无同日缓存，已整体降级为入口 B 单切片查询（仅确认所查节次，切片外时段未知，按大小楼与楼层排序且未写入整周缓存）。"
    )
    if schedule_unverified and clock_based:
        units_label = "、".join(f"第{u}节" for u in window.target_units)
        warnings.append(
            f"当日换季作息未核实，当前按钟点换算出的节次（{units_label}）基于缓存作息表，所列教室仅对应该缓存换算节次。"
        )
    if computed["total_matched"] == 0 and computed["small_rooms_excluded_count"] > 0:
        warnings.append(
            f"已默认隐藏 {computed['small_rooms_excluded_count']} 间小型答疑间（上课座位数 ≤ {SMALL_ROOM_SEATS_THRESHOLD}）；如需查看请加 --include-small。"
        )

    return {
        "ok": True,
        "fetched_at": fetched_at,
        "from_cache": False,
        "source": "jwxt-free-list-fallback",
        "warnings": warnings,
        "data": {
            "campus": CAMPUS_DISPLAY[campus_key],
            "campus_key": campus_key,
            "date": target_date.isoformat(),
            "partial_visibility": True,
            "confirmed_units": list(window.target_units),
            "query_window": window.metadata,
            "schedule_verified": not effective_degraded,
            "metadata_degraded": effective_degraded,
            "coverage": coverage,
            "building_freshness": bldg_freshness,
            "total_matched": computed["total_matched"],
            "floor_summary": computed["floor_summary"],
            "rooms": computed["rooms"],
            "partial_rooms": [],
            "relay_pairs": [],
        },
    }


def _needs_schedule_verification(
    meta: dict[str, Any] | None,
    campus_key: str,
    target_date: date,
    today: date,
    sync_state: dict[str, Any],
) -> tuple[bool, bool, bool]:
    """Return `(need_full_meta_init, need_entry_b_reverify, need_youyi_season_recheck)`."""
    clean_c = clean_meta_campus(meta, campus_key)
    if not clean_c.weeks:
        return True, False, False

    if clean_c.jwxt_permission_denied:
        return False, False, False

    if not clean_c.schedule_verified:
        return False, True, False

    if find_week_for_date(clean_c.weeks, target_date) is not None:
        aligned, _, _ = is_b_start_date_aligned(
            clean_c.schedule_raw.get("startDate"), clean_c.weeks, ref_date=target_date
        )
        if not aligned:
            return False, True, False

    if campus_key == "youyi" and clean_c.schedule_verified:
        in_transition = (date(target_date.year, 4, 28) <= target_date <= date(target_date.year, 5, 10)) or (
            date(target_date.year, 9, 28) <= target_date <= date(target_date.year, 10, 10)
        )
        if (
            clean_c.schedule_raw.get("changeMonth") is None
            and in_transition
            and sync_state.get("youyi_season_checked_date") != today.isoformat()
        ):
            return False, False, True

    return False, False, False


@dataclass(slots=True)
class _BuildingsFetchResult:
    building_day_rows: dict[str, list[dict[str, Any]]]
    building_freshness: dict[str, dict[str, Any]]
    warnings: list[str]
    meta: dict[str, Any] | None
    auth_error: AuthRequiredError | None = None
    primary_upstream_error: UpstreamError | None = None
    short_circuit_window: QueryWindow | None = None
    seasonal_recheck_unverified: bool = False


class _DateBuildingFetcher:
    """Single-query orchestrator managing lazy BrowserSession lifecycle, caching, and fallback."""

    def __init__(
        self,
        *,
        paths: AppPaths,
        campus_key: str,
        target_buildings: list[str],
        target_date: date,
        meta: dict[str, Any] | None,
        config: dict[str, Any],
        fresh: bool,
        now_dt: datetime,
        transport_factory: Any,
        now_fn: Callable[[], datetime] | None = None,
        window_resolver: Callable[[dict[str, Any] | None], QueryWindow] | None = None,
    ) -> None:
        self.paths = paths
        self.campus_key = campus_key
        self.target_buildings = target_buildings
        self.target_date = target_date
        self.target_date_str = target_date.isoformat()
        self.meta = meta
        self.fresh = fresh
        self.today = now_dt.date()
        self._now: Callable[[], datetime] = now_fn if now_fn is not None else (lambda: now_dt)
        self.transport_factory = transport_factory
        self.window_resolver = window_resolver

        self.freq_set = {str(b).split(":", 1)[0] for b in (config.get("default_buildings") or [])}
        self.ttl_freq = int(config.get("ttl_frequent_minutes", 90))
        self.ttl_all = int(config.get("ttl_all_minutes", 300))
        self.debounce_sec = int(config.get("debounce_seconds", 15))
        self.sync_state, _ = load_sync_state(paths, allow_write=False)

        self._transport: RoomTransport | None = None
        self._meta_invalidated_by_bind = False
        self._resynced_during_week_resolve = False

        self.warnings: list[str] = []
        self.seasonal_recheck_unverified = False
        self.ran_youyi_recheck = False
        self.building_day_rows: dict[str, list[dict[str, Any]]] = {}
        self.building_freshness: dict[str, dict[str, Any]] = {}
        self.same_day_fallback: dict[str, tuple[list[dict[str, Any]], str]] = {}
        self.auth_error: AuthRequiredError | None = None
        self.primary_upstream_error: UpstreamError | None = None

    def _close_transport(self) -> None:
        transport = self._transport
        self._transport = None
        if transport is not None and hasattr(transport, "__exit__"):
            transport.__exit__(None, None, None)

    def run(self) -> _BuildingsFetchResult:
        try:
            if (sc := self._prepare_initial_meta()) is not None:
                return self._result(short_circuit=sc)

            week_info, sc = self._resolve_week_and_schedule()
            if sc is not None:
                return self._result(short_circuit=sc)

            to_fetch = self._evaluate_cache(self.target_buildings, week_info["start_date"], self._now())
            if to_fetch:
                if (sc := self._fetch_and_ingest_missing(to_fetch, week_info)) is not None:
                    return self._result(short_circuit=sc)

            return self._result()
        finally:
            self._close_transport()

    def _get_transport(self) -> RoomTransport:
        if self._transport is None:
            meta_existed = self.paths.meta_file.exists()
            self._transport = self.transport_factory()
            if meta_existed and not self.paths.meta_file.exists():
                self._meta_invalidated_by_bind = True
            if hasattr(self._transport, "__enter__"):
                self._transport.__enter__()
        return self._transport

    def _sync_meta_full(self, transport: RoomTransport) -> dict[str, Any]:
        self._meta_invalidated_by_bind = False
        new_meta, sync_warns = sync_metadata(
            self.paths,
            transport,
            now_dt=self._now(),
            ref_date=self.target_date,
        )
        self.warnings.extend(sync_warns)
        self.meta = new_meta
        return new_meta

    def _probe_raw_weeks(self, ckey: str) -> list[dict[str, Any]]:
        resp = self._get_transport().entry_a_get_json(
            f"/api/idleclassroom/week/{urllib.parse.quote(CAMPUS_DISPLAY[ckey])}",
            endpoint_template="idle-classroom:week/{campus}",
        )
        return extract_raw_entry_a_weeks(resp)

    def _resync_meta_on_new_semester(self) -> dict[str, Any]:
        self._resynced_during_week_resolve = True
        return self._sync_meta_full(self._get_transport())

    def _check_short_circuit(self, *, require_cached_week: bool = False) -> QueryWindow | None:
        if self.window_resolver is None:
            return None
        if require_cached_week:
            cached_weeks = clean_meta_campus(self.meta, self.campus_key).weeks
            if find_week_for_date(cached_weeks, self.target_date) is None:
                return None
        win = self.window_resolver(self.meta)
        return win if win.short_circuit else None

    def _result(self, *, short_circuit: QueryWindow | None = None) -> _BuildingsFetchResult:
        if short_circuit is not None:
            return _BuildingsFetchResult(
                building_day_rows={},
                building_freshness={},
                warnings=self.warnings,
                meta=self.meta,
                short_circuit_window=short_circuit,
                seasonal_recheck_unverified=self.seasonal_recheck_unverified,
            )
        return _BuildingsFetchResult(
            building_day_rows=self.building_day_rows,
            building_freshness=self.building_freshness,
            warnings=self.warnings,
            meta=self.meta,
            auth_error=self.auth_error,
            primary_upstream_error=self.primary_upstream_error,
            seasonal_recheck_unverified=self.seasonal_recheck_unverified,
        )

    def _reverify_entry_b(self, transport: RoomTransport) -> None:
        assert self.meta is not None
        clean_cur = clean_meta_campus(self.meta, self.campus_key)
        require_transient = _campus_requires_jwxt_on_transient(self.meta, self.campus_key)
        raw_sched, jwxt_ids, rooms_by_bldg, sched_ver, perm_den, b_warns = _sync_entry_b_for_campus(
            transport,
            self.campus_key,
            clean_cur.buildings,
            clean_cur.weeks,
            existing_size_hints=clean_cur.building_size_hints,
            ref_date=self.target_date,
            require_jwxt_on_transient=require_transient,
        )
        self.warnings.extend(b_warns)
        c_slot = _ensure_raw_campus_slot(self.meta, self.campus_key, self._now())
        c_slot["buildings"] = clean_cur.buildings
        c_slot["jwxt_building_ids"] = jwxt_ids if sched_ver else c_slot.get("jwxt_building_ids", {})
        c_slot["schedule"] = raw_sched
        c_slot["schedule_verified"] = sched_ver
        c_slot["jwxt_permission_denied"] = perm_den
        c_slot["rooms_by_building"] = rooms_by_bldg if sched_ver else {}
        save_meta(self.paths, self.meta)

    def _recheck_youyi_season(self, transport: RoomTransport) -> None:
        assert self.meta is not None
        self.ran_youyi_recheck = True
        try:
            layout_resp = transport.entry_b_get_json(
                "/student/ws/room-borrow/get-table-layout-campus",
                params={"campusId": CAMPUS_JWXT_IDS["youyi"]},
                endpoint_template="jwxt:get-table-layout-campus",
            )
        except UpstreamError:
            self.seasonal_recheck_unverified = True
            self.warnings.append(
                "友谊校区当日换季作息复核失败（教务接口暂不可用），暂沿用缓存作息（结果未核实），后续查询将自动重试。"
            )
            return

        y_clean = clean_meta_campus(self.meta, "youyi")
        valid_units = layout_has_valid_units(layout_resp)
        aligned, _, _ = is_b_start_date_aligned(
            layout_resp.get("startDate") if isinstance(layout_resp, dict) else None,
            y_clean.weeks,
            ref_date=self.target_date,
        )
        if valid_units and aligned:
            self.meta["campuses"]["youyi"]["schedule"] = extract_raw_entry_b_schedule(layout_resp)
            self.meta["campuses"]["youyi"]["schedule_verified"] = True
            save_meta(self.paths, self.meta)
            update_sync_state(self.paths, lambda st: st.__setitem__("youyi_season_checked_date", self.today.isoformat()))
            self.seasonal_recheck_unverified = False
        else:
            self.seasonal_recheck_unverified = True
            self.warnings.append(
                "友谊校区当日换季作息复核未返回有效对齐作息，暂沿用缓存作息（结果未核实），后续查询将自动重试。"
            )

    def _run_reverify_or_youyi(self, do_reverify: bool, do_youyi: bool) -> None:
        if self.meta is None or self.transport_factory is None or not (do_reverify or do_youyi):
            return
        transport = self._get_transport()
        if self._meta_invalidated_by_bind:
            if do_youyi:
                self.ran_youyi_recheck = True
            self._sync_meta_full(transport)
            return
        if do_reverify:
            self._reverify_entry_b(transport)
        elif do_youyi:
            self._recheck_youyi_season(transport)

    def _prepare_initial_meta(self) -> QueryWindow | None:
        need_init, need_reverify, need_youyi = _needs_schedule_verification(
            self.meta, self.campus_key, self.target_date, self.today, self.sync_state
        )
        if need_init and self.transport_factory is not None:
            self._sync_meta_full(self._get_transport())
        # Reverify schedule before short-circuiting when target_date is in cached weeks.
        elif (need_reverify or need_youyi) and self.transport_factory is not None:
            cached_weeks = clean_meta_campus(self.meta, self.campus_key).weeks
            if find_week_for_date(cached_weeks, self.target_date) is not None:
                self._run_reverify_or_youyi(need_reverify, need_youyi)
        return self._check_short_circuit(require_cached_week=True)

    def _resolve_week_and_schedule(self) -> tuple[dict[str, Any], QueryWindow | None]:
        week_info, self.meta = resolve_entry_a_week_with_boundary(
            self.paths,
            self.campus_key,
            self.target_date,
            self.meta,
            today=self.today,
            now_dt=self._now(),
            fresh=self.fresh,
            probe_weeks_fn=self._probe_raw_weeks if self.transport_factory is not None else None,
            resync_meta_fn=self._resync_meta_on_new_semester if self.transport_factory is not None else None,
        )

        if self._meta_invalidated_by_bind and self._transport is not None:
            self._resynced_during_week_resolve = True
            self._sync_meta_full(self._transport)
            refreshed_week = find_week_for_date(clean_meta_campus(self.meta, self.campus_key).weeks, self.target_date)
            if refreshed_week is not None:
                week_info = refreshed_week

        if not self._resynced_during_week_resolve:
            _, post_need_reverify, post_need_youyi = _needs_schedule_verification(
                self.meta, self.campus_key, self.target_date, self.today, self.sync_state
            )
            do_post_youyi = post_need_youyi and not self.ran_youyi_recheck
            if (post_need_reverify or do_post_youyi) and self.transport_factory is not None:
                self._run_reverify_or_youyi(post_need_reverify, do_post_youyi)

        return week_info, self._check_short_circuit(require_cached_week=False)

    def _evaluate_cache(
        self,
        candidates: list[str],
        week_start_str: str,
        check_now: datetime,
    ) -> list[str]:
        all_campus_bldgs = clean_meta_campus(self.meta, self.campus_key).buildings
        is_full_campus = len(self.target_buildings) >= len(all_campus_bldgs) and len(all_campus_bldgs) > 2
        rooms_cache = load_rooms_cache(self.paths) or {"schema_version": ROOMS_SCHEMA_VERSION, "campuses": {}}
        cached_campus = rooms_cache.get("campuses", {}).get(self.campus_key, {})
        still_needed: list[str] = []

        for bldg in candidates:
            ttl_mins = self.ttl_freq if (bldg in self.freq_set or not is_full_campus) else self.ttl_all
            week_rec = (cached_campus.get(bldg) or {}).get(week_start_str) if isinstance(cached_campus, dict) else None
            day_rows, day_fetched_str, day_source = read_raw_week_day_entry(week_rec, self.target_date_str)
            fetched_dt = parse_iso_dt(day_fetched_str)
            if day_rows is None or fetched_dt is None or day_fetched_str is None:
                still_needed.append(bldg)
                continue

            if fetched_dt.date() == self.today:
                self.same_day_fallback[bldg] = (day_rows, day_fetched_str)

            age = check_now - fetched_dt
            within_ttl = age < timedelta(minutes=ttl_mins)
            debounced = self.fresh and self.debounce_sec > 0 and age < timedelta(seconds=self.debounce_sec)
            if debounced:
                self.warnings.append(f"{bldg} 刚刚刷新过（{self.debounce_sec} 秒防抖内），直接复用最新数据。")
            if (within_ttl and not self.fresh) or debounced:
                self.building_day_rows[bldg] = day_rows
                self.building_freshness[bldg] = {
                    "source": day_source,
                    "fetched_at": day_fetched_str,
                    "from_cache": True,
                    "stale": False,
                    "status": "cached",
                    "error": None,
                }
                continue
            still_needed.append(bldg)
        return still_needed

    def _capture_transport_error(
        self,
        buildings: list[str],
        exc: AuthRequiredError | UpstreamError,
    ) -> dict[str, dict[str, Any]]:
        if isinstance(exc, AuthRequiredError):
            if not exc.record_error:
                raise exc
            self.auth_error = exc
            return {b: {"ok": False, "error_code": "AUTH_REQUIRED"} for b in buildings}
        self.primary_upstream_error = exc
        return {b: {"ok": False, "error_code": exc.error_code} for b in buildings}

    def _fetch_batch_concurrent(
        self,
        transport: RoomTransport,
        buildings: list[str],
        week_info: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        size_map = clean_meta_campus(self.meta, self.campus_key).building_size_hints
        ordered = sorted(buildings, key=lambda b: (-size_map.get(b, 20), b))
        tasks = [
            {
                "building": bldg,
                "params": {
                    "building": bldg,
                    "campus": CAMPUS_DISPLAY[self.campus_key],
                    "weekOfSemester": week_info["week_of_semester"],
                    "startDateOfWeek": week_info["start_date"],
                    "endDateOfWeek": week_info["end_date"],
                    "roomType": -2,
                    "seatCode": -2,
                },
            }
            for bldg in ordered
        ]
        try:
            raw_batch = transport.entry_a_fetch_classrooms_concurrent(tasks, concurrency=6)
            self.warnings.extend(getattr(transport, "warnings", []))
            return raw_batch
        except (AuthRequiredError, UpstreamError) as exc:
            return self._capture_transport_error(ordered, exc)

    def _fetch_and_ingest_missing(
        self,
        to_fetch: list[str],
        week_info: dict[str, Any],
    ) -> QueryWindow | None:
        raw_batch: dict[str, dict[str, Any]] = {}
        try:
            transport = self._get_transport()
        except (AuthRequiredError, UpstreamError) as exc:
            raw_batch = self._capture_transport_error(to_fetch, exc)
            remaining_to_fetch = list(to_fetch)
        else:
            if self._meta_invalidated_by_bind:
                self._sync_meta_full(transport)
                if (sc := self._check_short_circuit(require_cached_week=True)) is not None:
                    return sc
                refreshed_week = find_week_for_date(clean_meta_campus(self.meta, self.campus_key).weeks, self.target_date)
                if refreshed_week is not None:
                    week_info = refreshed_week

            remaining_to_fetch = self._evaluate_cache(to_fetch, week_info["start_date"], self._now())
            if remaining_to_fetch:
                raw_batch = self._fetch_batch_concurrent(transport, remaining_to_fetch, week_info)

        if not remaining_to_fetch:
            return None

        completed_now = self._now()
        fetched_iso = completed_now.isoformat(timespec="seconds")
        week_start_str = week_info["start_date"]
        week_start_date = date.fromisoformat(week_start_str)
        for bldg in remaining_to_fetch:
            res = raw_batch.get(bldg) or {"ok": False, "error_code": "UPSTREAM_ERROR"}
            if res.get("ok"):
                err_res = self._try_store_fresh_building(
                    bldg,
                    res["payload"],
                    week_start_date=week_start_date,
                    week_start_str=week_start_str,
                    completed_now=completed_now,
                    fetched_iso=fetched_iso,
                )
                if err_res is None:
                    continue
                res = err_res
            self._record_building_failure_or_fallback(bldg, res)
        return None

    def _try_store_fresh_building(
        self,
        bldg: str,
        payload: Any,
        *,
        week_start_date: date,
        week_start_str: str,
        completed_now: datetime,
        fetched_iso: str,
    ) -> dict[str, Any] | None:
        try:
            raw_days = extract_raw_entry_a_day_rows(payload, week_start_date)
        except UpstreamError as exc:
            if self.primary_upstream_error is None or self.primary_upstream_error.stage != "schema_parse":
                self.primary_upstream_error = exc
            return {"ok": False, "error_code": "SCHEMA_PARSE", "schema_diff": exc.schema_diff}

        if raw_days:
            week_record = {
                "days": {
                    d_str: {"fetched_at": fetched_iso, "source": "idle-classroom", "rows": d_rows}
                    for d_str, d_rows in raw_days.items()
                },
            }
            merge_rooms_building_week(
                self.paths,
                self.campus_key,
                bldg,
                week_start_str,
                week_record,
                today=completed_now.date(),
            )

        if self.target_date_str not in raw_days:
            return {"ok": False, "error_code": "MISSING_DAY_DATA"}

        self.building_day_rows[bldg] = raw_days[self.target_date_str]
        self.building_freshness[bldg] = {
            "source": "idle-classroom",
            "fetched_at": fetched_iso,
            "from_cache": False,
            "stale": False,
            "status": "fresh",
            "error": None,
        }
        return None

    def _record_building_failure_or_fallback(self, bldg: str, res: dict[str, Any]) -> None:
        err_code = str(res.get("error_code") or "UPSTREAM_ERROR")
        if err_code == "AUTH_REQUIRED" and self.auth_error is None:
            self.auth_error = AuthRequiredError(
                "所有目标教学楼均因认证失效未能获取数据，且本地无可用同日缓存。",
                hint="请运行 nwpu-campus auth login 重新登录。",
                stage="api_fetch",
                endpoint_template="idle-classroom:classroom",
                http_status=res.get("status") if isinstance(res.get("status"), int) else None,
            )
        elif err_code == "SCHEMA_PARSE" and (
            self.primary_upstream_error is None or self.primary_upstream_error.stage != "schema_parse"
        ):
            self.primary_upstream_error = UpstreamError(
                "校方空教室接口返回了非预期格式，无法解析。",
                hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                stage="schema_parse",
                endpoint_template="idle-classroom:classroom",
                http_status=res.get("status") if isinstance(res.get("status"), int) else None,
                exception_type=str(res["exception_type"]) if res.get("exception_type") else None,
                schema_diff=res.get("schema_diff") if isinstance(res.get("schema_diff"), dict) else None,
            )

        if bldg in self.same_day_fallback:
            fb_rows, fb_ts = self.same_day_fallback[bldg]
            fb_hhmm = fb_ts[11:16] if len(fb_ts) >= 16 else fb_ts
            self.building_day_rows[bldg] = fb_rows
            self.building_freshness[bldg] = {
                "source": "idle-classroom",
                "fetched_at": fb_ts,
                "from_cache": True,
                "stale": True,
                "status": "stale_fallback",
                "error": err_code,
            }
            hint_suffix = (
                f"（{self.auth_error.hint}）"
                if (err_code == "AUTH_REQUIRED" and self.auth_error and self.auth_error.hint)
                else ""
            )
            self.warnings.append(f"{bldg}实时刷新失败（{err_code}），以下回退 {fb_hhmm} 同日缓存。{hint_suffix}")
            return

        self.building_freshness[bldg] = {
            "source": "idle-classroom",
            "fetched_at": None,
            "from_cache": False,
            "stale": False,
            "status": "missing",
            "error": err_code,
        }
        self.warnings.append(f"{bldg}实时刷新失败（{err_code}）且无可用同日缓存，本次已跳过该栋。")


def query_free_rooms(
    paths: AppPaths,
    config: dict[str, Any],
    *,
    campus_arg: str | None = None,
    building_arg: str | None = None,
    date_arg: str | None = None,
    use_now: bool = False,
    start_time_arg: str | None = None,
    end_time_arg: str | None = None,
    units_arg: str | None = None,
    min_continuous_units: int = 2,
    min_continuous_units_explicit: bool = False,
    any_span: bool = False,
    floor_arg: str | None = None,
    min_seats: int | None = None,
    include_small: bool = False,
    limit: int = 20,
    fresh: bool = False,
    transport_factory: Any = None,
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """End-to-end `rooms free` orchestration."""
    _now = now_fn if now_fn is not None else ((lambda: now_dt) if now_dt is not None else now_campus)
    current_now = _now()
    campus_key = normalize_campus(campus_arg, default_campus=str(config.get("default_campus", "changan")))
    target_date = parse_target_date(date_arg, today=current_now.date())
    floor_filter = parse_floor_arg(floor_arg)
    raw_pref_floors = config.get("preferred_floors") or []
    preferred_floors = (
        list(
            dict.fromkeys(
                int(f) for f in raw_pref_floors if isinstance(f, int) and not isinstance(f, bool) and 1 <= f <= 30
            )
        )
        or None
    )
    if min_seats is not None and min_seats < 0:
        raise InvalidArgsError("--min-seats 不能为负数。", stage="arg_parse")
    if min_continuous_units < 1 or min_continuous_units > 13:
        raise InvalidArgsError("--min-continuous-units 须在 1–13 之间。", stage="arg_parse")
    if limit < 1 or limit > 500:
        raise InvalidArgsError("--limit 须在 1–500 之间。", stage="arg_parse")

    meta = load_meta(paths)
    campus_default_bldgs = (
        list(config.get("default_buildings") or []) if campus_key == config.get("default_campus") else []
    )
    preferred_buildings = campus_default_bldgs or None
    default_bldgs = campus_default_bldgs if (not building_arg and campus_default_bldgs) else None
    target_buildings, zone_filters, _canonical_targets = resolve_building_targets(
        campus_key,
        building_arg,
        get_meta_building_names(meta, campus_key),
        default_buildings=default_bldgs,
    )

    def _build_short_circuit_response(
        sc_window: QueryWindow,
        extra_warnings: list[str] | None = None,
        *,
        cur_meta: dict[str, Any] | None,
        schedule_unverified: bool = False,
    ) -> dict[str, Any]:
        clean_sc = clean_meta_campus(cur_meta, campus_key)
        effective_degraded = clean_sc.metadata_degraded or schedule_unverified
        all_warnings = list(extra_warnings or [])
        if effective_degraded and not any(
            ("内置作息" in w or "降级" in w or "未对齐" in w or "未核实" in w) for w in all_warnings
        ):
            all_warnings.append("当前元数据处于降级模式（使用内置作息表，目标学期官方作息尚未核实）。")
        all_warnings.extend(sc_window.warnings)
        sc_coverage: dict[str, Any] = {
            "requested_buildings": target_buildings,
            "covered_buildings": [],
            "missing_buildings": [],
        }
        if zone_filters:
            sc_coverage["zone_filters"] = {k: sorted(v) for k, v in zone_filters.items()}
        return {
            "ok": True,
            "fetched_at": None,
            "from_cache": False,
            "source": "local-schedule",
            "warnings": all_warnings,
            "data": {
                "campus": CAMPUS_DISPLAY[campus_key],
                "campus_key": campus_key,
                "date": target_date.isoformat(),
                "units": [],
                "query_window": sc_window.metadata,
                "schedule_verified": not effective_degraded,
                "metadata_degraded": effective_degraded,
                "coverage": sc_coverage,
                "building_freshness": {},
                "total_matched": 0,
                "floor_summary": [],
                "rooms": [],
                "partial_rooms": [],
                "relay_pairs": [],
            },
        }

    def _resolve_win_from_meta(m: dict[str, Any] | None) -> QueryWindow:
        sched = resolve_effective_schedule(get_meta_schedule_raw(m, campus_key), target_date)
        return resolve_query_window(
            sched,
            units_arg=units_arg,
            use_now=use_now,
            start_time_arg=start_time_arg,
            end_time_arg=end_time_arg,
            now_dt=current_now,
            target_date=target_date,
        )

    initial_window = _resolve_win_from_meta(meta)

    sync_state_pre, _ = load_sync_state(paths, allow_write=False)
    need_init, need_reverify, need_youyi = _needs_schedule_verification(
        meta, campus_key, target_date, current_now.date(), sync_state_pre
    )
    cached_weeks_pre = clean_meta_campus(meta, campus_key).weeks
    date_in_cached_weeks = find_week_for_date(cached_weeks_pre, target_date) is not None
    schedule_ready_locally = (
        not (need_init or need_reverify or need_youyi) and date_in_cached_weeks
    ) or transport_factory is None
    if schedule_ready_locally and initial_window.short_circuit:
        return _build_short_circuit_response(
            initial_window, cur_meta=meta, schedule_unverified=bool(need_init or need_reverify or need_youyi)
        )

    fetch_res = _DateBuildingFetcher(
        paths=paths,
        campus_key=campus_key,
        target_buildings=target_buildings,
        target_date=target_date,
        meta=meta,
        config=config,
        fresh=fresh,
        now_dt=current_now,
        now_fn=_now,
        transport_factory=transport_factory,
        window_resolver=_resolve_win_from_meta,
    ).run()
    meta = fetch_res.meta
    if fetch_res.short_circuit_window is not None:
        return _build_short_circuit_response(
            fetch_res.short_circuit_window,
            fetch_res.warnings,
            cur_meta=meta,
            schedule_unverified=fetch_res.seasonal_recheck_unverified,
        )

    clean_post = clean_meta_campus(meta, campus_key)
    schedule = resolve_effective_schedule(clean_post.schedule_raw, target_date)
    window = resolve_query_window(
        schedule,
        units_arg=units_arg,
        use_now=use_now,
        start_time_arg=start_time_arg,
        end_time_arg=end_time_arg,
        now_dt=current_now,
        target_date=target_date,
    )

    building_day_rows = fetch_res.building_day_rows
    building_freshness = fetch_res.building_freshness
    covered_buildings = [b for b in target_buildings if b in building_day_rows]
    missing_buildings = [b for b in target_buildings if b not in building_day_rows]

    if not covered_buildings:
        if fetch_res.auth_error is not None:
            raise fetch_res.auth_error
        can_try_entry_b = (
            clean_post.schedule_verified
            and transport_factory is not None
            and window.mode != "truncated_after_last_unit"
            and _calc_jwxt_week_num(meta, campus_key, target_date) is not None
        )
        if can_try_entry_b:
            transport = transport_factory()
            try:
                if hasattr(transport, "__enter__"):
                    transport.__enter__()
                return _entry_b_fallback_free_list(
                    transport,
                    meta,
                    campus_key,
                    target_buildings,
                    target_date,
                    window,
                    floor_filter=floor_filter,
                    preferred_floors=preferred_floors,
                    preferred_buildings=preferred_buildings,
                    zone_filters=zone_filters or None,
                    min_seats=min_seats,
                    include_small=include_small,
                    limit=limit,
                    now_dt=_now(),
                    extra_warnings=list(window.warnings) + fetch_res.warnings,
                    schedule_unverified=fetch_res.seasonal_recheck_unverified,
                    clock_based=(window.mode != "units"),
                )
            except UpstreamError:
                pass
            finally:
                if hasattr(transport, "__exit__"):
                    transport.__exit__(None, None, None)

        if fetch_res.primary_upstream_error is not None:
            raise fetch_res.primary_upstream_error
        raise UpstreamError(
            "所有目标教学楼均无法从校方获取空教室数据，且无可用同日缓存（覆盖 0 栋）。",
            hint="请稍后重试，或运行 nwpu-campus status 查看最近故障诊断。",
            stage="api_fetch",
            endpoint_template="idle-classroom:classroom",
        )

    records, assemble_warnings = fuse_room_records(
        campus_key, covered_buildings, building_day_rows, building_freshness, clean_post
    )

    computed = evaluate_free_rooms(
        records,
        schedule,
        window,
        floor_filter=floor_filter,
        preferred_floors=preferred_floors,
        preferred_buildings=preferred_buildings,
        zone_filters=zone_filters or None,
        min_seats=min_seats,
        include_small=include_small,
        min_continuous_units=min_continuous_units,
        min_continuous_units_explicit=min_continuous_units_explicit,
        any_span=any_span,
        limit=limit,
    )

    used_freshness = [building_freshness[b] for b in covered_buildings]
    fetched_times = [f["fetched_at"] for f in used_freshness if f.get("fetched_at")]
    top_fetched_at = min(fetched_times) if fetched_times else None
    top_from_cache = any(bool(f.get("from_cache")) for f in used_freshness)
    stale_bldg_count = sum(1 for f in used_freshness if f.get("stale"))

    seasonal_unverified = fetch_res.seasonal_recheck_unverified
    effective_degraded = clean_post.metadata_degraded or seasonal_unverified
    clock_based = window.mode != "units"

    warnings = list(window.warnings) + fetch_res.warnings + assemble_warnings
    if clean_post.metadata_degraded:
        warnings.append("当前元数据处于降级模式（未核验停用/虚拟教室与上课座位数，已按名称规则排除非自习场所）。")
    if seasonal_unverified and clock_based:
        units_label = "、".join(f"第{u}节" for u in window.target_units)
        warnings.append(
            f"当日换季作息未核实，当前按钟点换算出的节次（{units_label}）基于缓存作息表，所列教室仅对应该缓存换算节次。"
        )
    if min_seats is not None and computed["unknown_seats_count"] > 0:
        warnings.append(
            f"另有 {computed['unknown_seats_count']} 间教室缺少上课座位数信息，已从本次 --min-seats 筛选结果中排除（去掉 --min-seats 可查看）。"
        )
    if floor_filter is not None and computed["unknown_floor_count"] > 0:
        warnings.append(
            f"另有 {computed['unknown_floor_count']} 间教室无法解析楼层，已从本次 --floor 筛选结果中排除。"
        )
    if computed["total_matched"] == 0 and computed["small_rooms_excluded_count"] > 0:
        warnings.append(
            f"已默认隐藏 {computed['small_rooms_excluded_count']} 间小型答疑间（上课座位数 ≤ {SMALL_ROOM_SEATS_THRESHOLD}）；如需查看请加 --include-small。"
        )

    coverage: dict[str, Any] = {
        "requested_buildings": target_buildings,
        "covered_buildings": covered_buildings,
        "missing_buildings": missing_buildings,
        "unknown_excluded_count": computed["unknown_excluded_count"],
        "small_rooms_excluded_count": computed["small_rooms_excluded_count"],
    }
    if zone_filters:
        coverage["zone_filters"] = {k: sorted(v) for k, v in zone_filters.items()}
    if computed["total_matched"] == 0:
        if seasonal_unverified and clock_based:
            coverage["zero_match_certainty"] = "no_confirmed_match"
        else:
            coverage["zero_match_certainty"] = compute_zero_match_certainty(
                query_window_mode=window.mode,
                covered_count=len(covered_buildings),
                requested_count=len(target_buildings),
                stale_building_count=stale_bldg_count,
                unknown_excluded_count=computed["unknown_excluded_count"],
            )

    return {
        "ok": True,
        "fetched_at": top_fetched_at,
        "from_cache": top_from_cache,
        "source": "idle-classroom",
        "warnings": warnings,
        "data": {
            "campus": CAMPUS_DISPLAY[campus_key],
            "campus_key": campus_key,
            "date": target_date.isoformat(),
            "units": window.target_units,
            "query_window": window.metadata,
            "schedule_verified": not effective_degraded,
            "metadata_degraded": effective_degraded,
            "coverage": coverage,
            "building_freshness": building_freshness,
            "total_matched": computed["total_matched"],
            "floor_summary": computed["floor_summary"],
            "rooms": computed["rooms"],
            "partial_rooms": computed["partial_rooms"],
            "relay_pairs": computed["relay_pairs"],
        },
    }


def query_room_detail(
    paths: AppPaths,
    config: dict[str, Any],
    *,
    room_arg: str,
    campus_arg: str | None = None,
    date_arg: str | None = None,
    fresh: bool = False,
    transport_factory: Any = None,
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Objective 1-13 unit detail for a single classroom."""
    if not room_arg or not room_arg.strip():
        raise InvalidArgsError("请通过 --room 指定教室名称（如 教西D101）。", stage="arg_parse")

    _now = now_fn if now_fn is not None else ((lambda: now_dt) if now_dt is not None else now_campus)
    current_now = _now()
    campus_key = normalize_campus(campus_arg, default_campus=str(config.get("default_campus", "changan")))
    target_date = parse_target_date(date_arg, today=current_now.date())
    meta = load_meta(paths)
    clean_pre = clean_meta_campus(meta, campus_key)

    query_parsed = parse_room_name(campus_key, room_arg)
    query_code = query_parsed.join_key.split(":", 1)[-1]

    hint_buildings: list[str] | None = None
    arch_hits = clean_pre.archive_by_join_key.get(query_parsed.join_key)
    if arch_hits:
        unique_bldgs = sorted({a.building for a in arch_hits if a.building})
        if unique_bldgs:
            hint_buildings = unique_bldgs
    else:
        prefix_matches: list[str] = []
        for alias, bname in BUILDING_SINGLE_ALIASES.get(campus_key, {}).items():
            if query_code.lower().startswith(alias) and bname not in prefix_matches:
                prefix_matches.append(bname)
        if len(prefix_matches) == 1:
            hint_buildings = prefix_matches

    all_buildings = clean_pre.buildings
    target_buildings = hint_buildings if hint_buildings else all_buildings

    fetch_res = _DateBuildingFetcher(
        paths=paths,
        campus_key=campus_key,
        target_buildings=target_buildings,
        target_date=target_date,
        meta=meta,
        config=config,
        fresh=fresh,
        now_dt=current_now,
        now_fn=_now,
        transport_factory=transport_factory,
    ).run()
    meta = fetch_res.meta
    building_day_rows = fetch_res.building_day_rows
    building_freshness = fetch_res.building_freshness
    covered = [b for b in target_buildings if b in building_day_rows]
    missing_buildings = [b for b in target_buildings if b not in building_day_rows]
    if not covered:
        if fetch_res.auth_error is not None:
            raise fetch_res.auth_error
        if fetch_res.primary_upstream_error is not None:
            raise fetch_res.primary_upstream_error
        raise UpstreamError("未能获取该教室所在教学楼数据。", hint="请稍后重试。", stage="api_fetch", endpoint_template="idle-classroom:classroom")

    clean_post = clean_meta_campus(meta, campus_key)
    records, assemble_warnings = fuse_room_records(
        campus_key, covered, building_day_rows, building_freshness, clean_post
    )
    missing_set = set(missing_buildings)

    def _candidate_label(rec: RoomRecord) -> str:
        return rec.room_key.split("#", 1)[1] if "#" in rec.room_key else rec.display_name

    exact = [r for r in records if r.room_key.split("#", 1)[0] == query_parsed.join_key]
    if len(exact) == 1:
        chosen = exact[0]
    elif len(exact) > 1:
        # Disambiguate colliding raw names sharing one normalized key.
        by_raw_match = [r for r in exact if r.room_key.endswith(f"#{query_parsed.raw_name}")]
        if len(by_raw_match) == 1:
            chosen = by_raw_match[0]
        else:
            cands = sorted({_candidate_label(r) for r in exact})
            raise AmbiguousTargetError(
                f"教室名称「{room_arg}」匹配到多个结果。",
                hint="请从 candidates 中选择完整教室名重试。",
                stage="arg_parse",
                candidates=cands,
            )
    else:
        fuzzy_covered = [r for r in records if query_code in r.room_key.split("#", 1)[0].split(":", 1)[-1]]
        fuzzy_catalog_names: set[str] = set()
        if missing_set:
            for bldg in missing_set:
                b_arch = [
                    a
                    for a in clean_post.archive_by_building.get(bldg, ())
                    if a.enabled is not False and a.virtual is not True
                ]
                jk_counts: dict[str, int] = {}
                for arch in b_arch:
                    jk_counts[arch.join_key] = jk_counts.get(arch.join_key, 0) + 1
                for arch in b_arch:
                    if query_code in arch.join_key.split(":", 1)[-1]:
                        fuzzy_catalog_names.add(
                            arch.raw_name if jk_counts.get(arch.join_key, 0) > 1 else arch.canonical_name
                        )
        all_fuzzy_names = sorted({_candidate_label(r) for r in fuzzy_covered} | fuzzy_catalog_names)

        if len(all_fuzzy_names) > 1 or len(fuzzy_covered) > 1:
            raise AmbiguousTargetError(
                f"教室名称「{room_arg}」匹配到多个结果。",
                hint="请从 candidates 中选择完整教室名重试。",
                stage="arg_parse",
                candidates=all_fuzzy_names,
            )
        if missing_buildings:
            if len(fuzzy_covered) == 1:
                raise UpstreamError(
                    f"部分教学楼数据拉取失败，无法仅凭模糊名称「{room_arg}」唯一确认目标教室。",
                    hint="请补充完整楼栋与教室名（如 教西D301）重试，或待上游恢复后再查。",
                    stage="api_fetch",
                    endpoint_template="idle-classroom:classroom",
                )
            if fetch_res.auth_error is not None:
                raise fetch_res.auth_error
            if fetch_res.primary_upstream_error is not None:
                raise fetch_res.primary_upstream_error
            raise UpstreamError(
                f"部分教学楼数据拉取失败，无法确认是否存在教室「{room_arg}」。",
                hint="请补充完整楼栋与教室名重试，或待上游恢复后再查。",
                stage="api_fetch",
                endpoint_template="idle-classroom:classroom",
            )
        if len(fuzzy_covered) == 1:
            chosen = fuzzy_covered[0]
        else:
            raise InvalidArgsError(
                f"在{CAMPUS_DISPLAY[campus_key]}未找到教室「{room_arg}」。",
                hint="请核对教室名称或切换 --campus。",
                stage="arg_parse",
            )

    schedule = resolve_effective_schedule(clean_post.schedule_raw, target_date)
    warnings = list(fetch_res.warnings) + assemble_warnings
    fresh_info = building_freshness[chosen.building]
    seasonal_unverified = fetch_res.seasonal_recheck_unverified

    cached_mc, catalog, _courses_ver_ok = load_courses_parts(paths)
    fallback_semesters = (
        cached_mc.get("semesters")
        if isinstance(cached_mc, dict)
        and cached_mc.get("source") == "jwxt"
        and isinstance(cached_mc.get("semesters"), list)
        else None
    )
    room_join_key = chosen.room_key.split("#", 1)[0]

    if chosen.status == "unknown":
        warnings.append(f"教室 {chosen.display_name} 当日上游状态未知（漏行或字段缺失），未推断为占用。")
        units_detail = [
            {
                "unit": s.unit,
                "name": s.name,
                "start_time": s.start_str,
                "end_time": s.end_str,
                "is_noon": s.is_noon,
                "status": "unknown",
            }
            for s in schedule
        ]
        free_spans: list[dict[str, Any]] = []
        occupied_spans, catalog_index = resolve_room_occupancy_clues(
            catalog,
            campus_key=campus_key,
            building=chosen.building,
            room_join_key=room_join_key,
            target_date=target_date,
            raw_occupied_spans=[],
            free_spans=[],
            schedule=schedule,
            fallback_semesters=fallback_semesters,
        )
    else:
        if chosen.status == "occupied" and len(chosen.free_units) == 0:
            warnings.append("官方空闲系统当日未列出该教室的任何空闲节次（全天 1–13 节记为 occupied）。")
        free_spans, raw_occ_spans = compute_day_spans(chosen.free_units, schedule)
        units_detail = [
            {
                "unit": s.unit,
                "name": s.name,
                "start_time": s.start_str,
                "end_time": s.end_str,
                "is_noon": s.is_noon,
                "status": "free" if s.unit in chosen.free_units else "occupied",
            }
            for s in schedule
        ]
        occupied_spans, catalog_index = resolve_room_occupancy_clues(
            catalog,
            campus_key=campus_key,
            building=chosen.building,
            room_join_key=room_join_key,
            target_date=target_date,
            raw_occupied_spans=raw_occ_spans,
            free_spans=free_spans,
            schedule=schedule,
            fallback_semesters=fallback_semesters,
        )

    effective_degraded = chosen.metadata_degraded or seasonal_unverified
    schedule_verified = clean_post.schedule_verified and not seasonal_unverified

    detail_data: dict[str, Any] = {
        "campus": CAMPUS_DISPLAY[campus_key],
        "campus_key": campus_key,
        "date": target_date.isoformat(),
        "room": chosen.display_name,
        "building": chosen.building,
        "floor": chosen.floor,
        "seats_for_lesson": chosen.seats_for_lesson,
        "non_study": chosen.non_study,
        "non_study_reason": chosen.non_study_reason,
        "tags": chosen.tags,
        "status": chosen.status,
        "stale": chosen.stale,
        "data_fetched_at": chosen.data_fetched_at,
        "schedule_verified": schedule_verified,
        "metadata_degraded": effective_degraded,
        "catalog_index": catalog_index,
        "units": units_detail,
        "free_spans": free_spans,
        "occupied_spans": occupied_spans,
    }
    if chosen.zone is not None:
        detail_data["zone"] = chosen.zone
    if chosen.wing is not None:
        detail_data["wing"] = chosen.wing

    return {
        "ok": True,
        "fetched_at": fresh_info.get("fetched_at"),
        "from_cache": bool(fresh_info.get("from_cache", False)),
        "source": str(fresh_info.get("source") or "idle-classroom"),
        "warnings": warnings,
        "data": detail_data,
    }
