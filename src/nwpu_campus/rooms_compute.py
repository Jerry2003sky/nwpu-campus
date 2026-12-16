"""Pure classroom compute engine: half-open windows, pool C, relays, and semester math (zero I/O)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from nwpu_campus.campus import (
    SMALL_ROOM_SEATS_THRESHOLD,
    QueryWindow,
    UnitSlot,
    _try_parse_time_range,
    fmt_hhmm,
    natural_sort_key,
    parse_hhmm,
    parse_units_arg,
)
from nwpu_campus.errors import InvalidArgsError, UpstreamError
from nwpu_campus.rooms_clean import RoomRecord


def resolve_query_window(
    schedule: list[UnitSlot],
    *,
    units_arg: str | None = None,
    use_now: bool = False,
    start_time_arg: str | None = None,
    end_time_arg: str | None = None,
    now_dt: datetime,
    target_date: date,
) -> QueryWindow:
    """Resolve CLI time/unit parameters into half-open `[start, end)` target and lookahead windows."""
    if not schedule:
        raise UpstreamError("校区作息表为空，无法换算节次。", stage="compute")

    last_slot = schedule[-1]
    noon_unit_nums = {s.unit for s in schedule if s.is_noon}

    if units_arg and (use_now or start_time_arg or end_time_arg):
        raise InvalidArgsError(
            "--units 不能与 --now / --start-time / --end-time 同时使用。",
            hint="请仅选择节次模式（--units）或时间模式（--now / --start-time --end-time）。",
            stage="arg_parse",
        )
    if use_now and start_time_arg:
        raise InvalidArgsError(
            "--now 不能与 --start-time 同时使用。",
            hint="如需指定起止时间，请用 --start-time 与 --end-time；或用 --now 配合 --end-time。",
            stage="arg_parse",
        )
    if use_now and target_date != now_dt.date():
        raise InvalidArgsError(
            "--now 仅适用于查询当天。",
            hint="查询非当天日期请使用 --start-time/--end-time 或 --units。",
            stage="arg_parse",
        )
    if end_time_arg and not (use_now or start_time_arg):
        raise InvalidArgsError(
            "使用 --end-time 时必须同时提供 --now 或 --start-time。",
            hint="示例：--now --end-time 21:00 或 --start-time 14:30 --end-time 21:00。",
            stage="arg_parse",
        )

    if units_arg:
        units = parse_units_arg(units_arg)
        is_explicit_noon = all(u in noon_unit_nums for u in units)
        return QueryWindow(
            mode="units",
            target_units=units,
            lookahead_units=units,
            is_explicit_noon=is_explicit_noon,
            short_circuit=False,
            metadata={"mode": "units", "units": units, "is_explicit_noon": is_explicit_noon},
            warnings=[],
        )

    if not use_now and not start_time_arg and not end_time_arg:
        if target_date == now_dt.date():
            use_now = True
        else:
            all_u = [s.unit for s in schedule]
            return QueryWindow(
                mode="units",
                target_units=all_u,
                lookahead_units=all_u,
                is_explicit_noon=False,
                short_circuit=False,
                metadata={"mode": "units", "units": all_u, "is_explicit_noon": False},
                warnings=[],
            )

    now_min = now_dt.hour * 60 + now_dt.minute

    if use_now and not end_time_arg:
        if now_min >= last_slot.end_min:
            msg = (
                f"当前时刻（{fmt_hhmm(now_min)}）已到达或超过当日最后一节结束时间"
                f"（第 {last_slot.unit} 节 {last_slot.end_str}），之后无排课系统记录，"
                "能否自习及教学楼闭馆时间未知；如需查明天请传 --date tomorrow。"
            )
            return QueryWindow(
                mode="after_last_unit",
                target_units=[],
                lookahead_units=[],
                is_explicit_noon=False,
                short_circuit=True,
                metadata={
                    "mode": "after_last_unit",
                    "now": fmt_hhmm(now_min),
                    "last_unit_end": last_slot.end_str,
                    "units": [],
                    "earliest_confirmed_time": None,
                },
                warnings=[msg],
            )

        cur_slot = next(s for s in schedule if now_min < s.end_min)
        snapped = now_min < cur_slot.start_min
        earliest = cur_slot.start_str if snapped else fmt_hhmm(now_min)
        lookahead = [s.unit for s in schedule if s.unit >= cur_slot.unit]

        if cur_slot.is_noon:
            next_teaching = next((s for s in schedule if s.unit > cur_slot.unit and not s.is_noon), None)
            if next_teaching is not None:
                target_units = [s.unit for s in schedule if cur_slot.unit <= s.unit <= next_teaching.unit]
            else:
                target_units = [cur_slot.unit]
        else:
            target_units = [cur_slot.unit]

        return QueryWindow(
            mode="now",
            target_units=target_units,
            lookahead_units=lookahead,
            is_explicit_noon=False,
            short_circuit=False,
            metadata={
                "mode": "now",
                "now": fmt_hhmm(now_min),
                "current_unit": cur_slot.unit,
                "snapped_from_break": snapped,
                "is_noon": cur_slot.is_noon,
                "earliest_confirmed_time": earliest,
                "units": target_units,
                "lookahead_units": lookahead,
            },
            warnings=[],
        )

    s_min = now_min if use_now else parse_hhmm(start_time_arg or "")
    e_min = parse_hhmm(end_time_arg) if end_time_arg else last_slot.end_min

    if s_min >= e_min:
        raise InvalidArgsError(
            f"无效的时间区间：{fmt_hhmm(s_min)}–{fmt_hhmm(e_min)}（结束时间必须严格晚于开始时间）。",
            hint="请确认 --start-time 小于 --end-time（若使用 --now --end-time，请确保 --end-time 晚于当前时刻）。",
            stage="arg_parse",
        )

    overlapping = [s for s in schedule if s.start_min < e_min and s.end_min > s_min]
    if not overlapping:
        if s_min >= last_slot.end_min:
            mode = "after_last_unit"
            warn = (
                f"请求时段（{fmt_hhmm(s_min)}–{fmt_hhmm(e_min)}）已完全在当日最后一节"
                f"（第 {last_slot.unit} 节 {last_slot.end_str}）之后，无排课系统记录，能否自习及教学楼闭馆时间未知。"
            )
        else:
            mode = "no_overlapping_units"
            warn = f"请求时段（{fmt_hhmm(s_min)}–{fmt_hhmm(e_min)}）完全落在课间，未与任何教学节次相交。"
        return QueryWindow(
            mode=mode,
            target_units=[],
            lookahead_units=[],
            is_explicit_noon=False,
            short_circuit=True,
            metadata={
                "mode": mode,
                "start_time": fmt_hhmm(s_min),
                "end_time": fmt_hhmm(e_min),
                "units": [],
                "earliest_confirmed_time": None,
            },
            warnings=[warn],
        )

    units = [s.unit for s in overlapping]
    earliest = fmt_hhmm(max(s_min, overlapping[0].start_min))
    is_explicit_noon = all(s.is_noon for s in overlapping)

    if e_min > last_slot.end_min:
        warn = (
            f"请求结束时间（{fmt_hhmm(e_min)}）超出当日最后一节结束时间"
            f"（第 {last_slot.unit} 节 {last_slot.end_str}），{last_slot.end_str} 之后无排课系统记录，"
            "无法确认完整时段，以下仅展示截至末节确认空闲的参考教室。"
        )
        return QueryWindow(
            mode="truncated_after_last_unit",
            target_units=units,
            lookahead_units=units,
            is_explicit_noon=is_explicit_noon,
            short_circuit=False,
            metadata={
                "mode": "truncated_after_last_unit",
                "start_time": fmt_hhmm(s_min),
                "requested_end_time": fmt_hhmm(e_min),
                "latest_confirmable_time": last_slot.end_str,
                "earliest_confirmed_time": earliest,
                "units": units,
            },
            warnings=[warn],
        )

    return QueryWindow(
        mode="time_range",
        target_units=units,
        lookahead_units=units,
        is_explicit_noon=is_explicit_noon,
        short_circuit=False,
        metadata={
            "mode": "time_range",
            "start_time": fmt_hhmm(s_min),
            "end_time": fmt_hhmm(e_min),
            "earliest_confirmed_time": earliest,
            "units": units,
            "is_explicit_noon": is_explicit_noon,
        },
        warnings=[],
    )


def _fold_contiguous_units(unit_nums: Sequence[int], slot_map: dict[int, UnitSlot]) -> list[dict[str, Any]]:
    if not unit_nums:
        return []
    spans: list[dict[str, Any]] = []
    start = prev = unit_nums[0]
    for u in unit_nums[1:]:
        if u == prev + 1:
            prev = u
        else:
            spans.append(_make_span(start, prev, slot_map))
            start = prev = u
    spans.append(_make_span(start, prev, slot_map))
    return spans


def compute_day_spans(
    free_units: set[int],
    schedule: list[UnitSlot],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build objective contiguous free_spans and occupied_spans across 1..13 (any occupied unit breaks continuity)."""
    slot_map = {s.unit: s for s in schedule}
    all_units = [s.unit for s in schedule]
    free_list = [u for u in all_units if u in free_units]
    occ_list = [u for u in all_units if u not in free_units]
    return _fold_contiguous_units(free_list, slot_map), _fold_contiguous_units(occ_list, slot_map)


def _make_span(start_u: int, end_u: int, slot_map: dict[int, UnitSlot]) -> dict[str, Any]:
    return {
        "start_unit": start_u,
        "end_unit": end_u,
        "start_time": slot_map[start_u].start_str,
        "end_time": slot_map[end_u].end_str,
        "effective_unit_count": sum(1 for u in range(start_u, end_u + 1) if not slot_map[u].is_noon),
    }


def _contiguous_spans_in_subset(
    free_units: set[int],
    window_units: list[int],
    slot_map: dict[int, UnitSlot],
) -> list[dict[str, Any]]:
    in_win = sorted(u for u in window_units if u in free_units)
    return _fold_contiguous_units(in_win, slot_map)


def classify_room_filters(
    *,
    building: str,
    zone: str | None,
    floor: int | None,
    seats_for_lesson: int | None,
    enabled: bool | None,
    virtual: bool | None,
    non_study: bool,
    status: str = "ok",
    zone_filters: dict[str, set[str]] | None = None,
    floor_filter: set[int] | None = None,
    min_seats: int | None = None,
    effective_include_small: bool = False,
) -> tuple[str, bool, bool, bool]:
    """Classify a clean room against shared hard filters (`exclude` | `hidden_small` | `unknown` | `pass`)."""
    if zone_filters and building in zone_filters and zone not in zone_filters[building]:
        return "exclude", False, False, False
    if enabled is False or virtual is True:
        return "exclude", False, False, False
    if non_study:
        return "exclude", False, False, False
    if floor_filter is not None and floor is not None and floor not in floor_filter:
        return "exclude", False, False, False
    if min_seats is not None and seats_for_lesson is not None and seats_for_lesson < min_seats:
        return "exclude", False, False, False

    unk_status = status == "unknown"
    unk_floor = floor_filter is not None and floor is None
    unk_seats = min_seats is not None and seats_for_lesson is None

    if (
        not effective_include_small
        and seats_for_lesson is not None
        and seats_for_lesson <= SMALL_ROOM_SEATS_THRESHOLD
    ):
        return "hidden_small", unk_status, unk_floor, False

    if unk_status or unk_floor or unk_seats:
        return "unknown", unk_status, unk_floor, unk_seats

    return "pass", False, False, False


_UNPREFERRED_RANK = 999


def _build_floor_rank_map(preferred_floors: Sequence[int] | set[int] | None) -> dict[int, int]:
    """Map preferred floor numbers to priority rank (0 = highest). Ordered sequences preserve rank; sets tie at 0."""
    if not preferred_floors:
        return {}
    if isinstance(preferred_floors, (list, tuple)):
        ranks: dict[int, int] = {}
        for flr in preferred_floors:
            ranks.setdefault(flr, len(ranks))
        return ranks
    return {flr: 0 for flr in preferred_floors}


def _build_building_rank_maps(
    preferred_buildings: Sequence[str] | None,
) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
    """Map ordered building / `building:zone` preferences to priority ranks (0 = highest)."""
    bldg_ranks: dict[str, int] = {}
    zone_ranks: dict[tuple[str, str], int] = {}
    for idx, entry in enumerate(preferred_buildings or ()):
        if ":" in entry:
            bldg, zone = entry.split(":", 1)
            zone_ranks.setdefault((bldg, zone), idx)
        else:
            bldg_ranks.setdefault(entry, idx)
    return bldg_ranks, zone_ranks


def _building_pref_rank(
    building: str,
    zone: str | None,
    bldg_ranks: dict[str, int],
    zone_ranks: dict[tuple[str, str], int],
) -> int:
    best = _UNPREFERRED_RANK
    if zone is not None and (building, zone) in zone_ranks:
        best = min(best, zone_ranks[(building, zone)])
    if building in bldg_ranks:
        best = min(best, bldg_ranks[building])
    return best


def build_floor_summary(
    items: Sequence[tuple[str, str | None, int | None, str, int, str | None]],
    *,
    preferred_buildings: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Build untruncated per-(building, zone, floor) summary from ranked `(building, zone, floor, room, wing_prio, wing)` tuples."""
    bldg_ranks, zone_ranks = _build_building_rank_maps(preferred_buildings)
    floor_groups: dict[tuple[str, str | None, int | None], dict[str, Any]] = {}
    for building, zone, floor, room_name, wing_prio, wing in items:
        gkey = (building, zone, floor)
        grp = floor_groups.get(gkey)
        if grp is None:
            grp = {
                "building": building,
                "floor": floor,
                "count": 0,
                "sample_rooms": [],
                "_wing_prio": wing_prio,
                "_bldg_prio": _building_pref_rank(building, zone, bldg_ranks, zone_ranks),
            }
            if zone is not None:
                grp["zone"] = zone
            if wing is not None:
                grp["wing"] = wing
            floor_groups[gkey] = grp
        grp["count"] += 1
        if len(grp["sample_rooms"]) < 3:
            grp["sample_rooms"].append(room_name)

    sorted_floor_groups = sorted(
        floor_groups.values(),
        key=lambda g: (
            g["_wing_prio"],
            g["_bldg_prio"],
            g["building"],
            g.get("zone") is None,
            str(g.get("zone") or ""),
            g["floor"] is None,
            g["floor"] if g["floor"] is not None else 999,
        ),
    )
    return [{k: v for k, v in g.items() if k not in ("_wing_prio", "_bldg_prio")} for g in sorted_floor_groups]


def evaluate_free_rooms(
    records: list[RoomRecord],
    schedule: list[UnitSlot],
    window: QueryWindow,
    *,
    floor_filter: set[int] | None = None,
    preferred_floors: Sequence[int] | set[int] | None = None,
    preferred_buildings: Sequence[str] | None = None,
    zone_filters: dict[str, set[str]] | None = None,
    min_seats: int | None = None,
    include_small: bool = False,
    min_continuous_units: int = 2,
    min_continuous_units_explicit: bool = False,
    any_span: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """Pure compute engine: shared candidate pool C, rooms, partial_rooms, relay_pairs, floor_summary, counts."""
    slot_map = {s.unit: s for s in schedule}
    target_set = set(window.target_units)
    effective_include_small = include_small or (min_seats is not None and min_seats <= SMALL_ROOM_SEATS_THRESHOLD)
    pref_floor_ranks = _build_floor_rank_map(preferred_floors) if (preferred_floors and floor_filter is None) else {}
    pref_bldg_ranks, pref_zone_ranks = _build_building_rank_maps(preferred_buildings)

    pool: list[RoomRecord] = []
    hidden_small_pool: list[RoomRecord] = []
    unknown_excluded_count = 0
    unknown_status_count = 0
    unknown_floor_count = 0
    unknown_seats_count = 0

    for rec in records:
        verdict, unk_status, unk_floor, unk_seats = classify_room_filters(
            building=rec.building,
            zone=rec.zone,
            floor=rec.floor,
            seats_for_lesson=rec.seats_for_lesson,
            enabled=rec.enabled,
            virtual=rec.virtual,
            non_study=rec.non_study,
            status=rec.status,
            zone_filters=zone_filters,
            floor_filter=floor_filter,
            min_seats=min_seats,
            effective_include_small=effective_include_small,
        )
        if verdict == "exclude":
            continue
        if verdict == "hidden_small":
            if not unk_status and not unk_floor:
                hidden_small_pool.append(rec)
            continue
        if verdict == "unknown":
            if unk_status:
                unknown_status_count += 1
            if unk_floor:
                unknown_floor_count += 1
            if unk_seats:
                unknown_seats_count += 1
            unknown_excluded_count += 1
            continue
        pool.append(rec)

    spans_by_key: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {
        rec.room_key: compute_day_spans(rec.free_units, schedule) for rec in pool
    }

    matched_entries: list[tuple[tuple[Any, ...], dict[str, Any], RoomRecord]] = []
    matched_keys: set[str] = set()
    small_rooms_excluded_count = 0

    if window.mode != "truncated_after_last_unit" and window.target_units:
        t_start = window.target_units[0]
        small_rooms_excluded_count = sum(1 for rec in hidden_small_pool if target_set.issubset(rec.free_units))
        for rec in pool:
            if not target_set.issubset(rec.free_units):
                continue
            free_spans, occ_spans = spans_by_key[rec.room_key]
            covering = next((sp for sp in free_spans if sp["start_unit"] <= t_start <= sp["end_unit"]), None)
            if covering is None:
                continue
            free_until = covering["end_time"]
            next_occ = next((sp for sp in occ_spans if sp["start_unit"] > covering["end_unit"]), None)
            eff_forward = sum(
                1 for u in range(t_start, covering["end_unit"] + 1) if not slot_map[u].is_noon
            )
            raw_forward = covering["end_unit"] - t_start + 1

            item: dict[str, Any] = {
                "room": rec.display_name,
                "building": rec.building,
                "floor": rec.floor,
                "seats_for_lesson": rec.seats_for_lesson,
                "stale": rec.stale,
                "data_fetched_at": rec.data_fetched_at,
                "free_until": free_until,
                "next_occupied": (
                    {
                        "start_unit": next_occ["start_unit"],
                        "end_unit": next_occ["end_unit"],
                        "start_time": next_occ["start_time"],
                        "end_time": next_occ["end_time"],
                    }
                    if next_occ
                    else None
                ),
                "free_spans": free_spans,
            }
            if rec.zone is not None:
                item["zone"] = rec.zone
            if rec.wing is not None:
                item["wing"] = rec.wing
            if rec.metadata_degraded:
                item["metadata_degraded"] = True
            if rec.tags:
                item["tags"] = rec.tags

            floor_rank = pref_floor_ranks.get(rec.floor, _UNPREFERRED_RANK) if rec.floor is not None else _UNPREFERRED_RANK
            bldg_rank = _building_pref_rank(rec.building, rec.zone, pref_bldg_ranks, pref_zone_ranks)
            sort_key = (
                rec.stale,
                rec.wing_prio,
                floor_rank,
                -eff_forward,
                -raw_forward,
                bldg_rank,
                rec.floor is None,
                rec.floor if rec.floor is not None else 999,
                natural_sort_key(rec.display_name),
            )
            matched_entries.append((sort_key, item, rec))
            matched_keys.add(rec.room_key)

    matched_entries.sort(key=lambda x: x[0])
    total_matched = len(matched_entries)
    rooms_out = [entry[1] for entry in matched_entries[: max(1, limit)]]

    floor_summary = build_floor_summary(
        [(rec.building, rec.zone, rec.floor, rec.display_name, rec.wing_prio, rec.wing) for _sk, _item, rec in matched_entries],
        preferred_buildings=preferred_buildings,
    )

    partial_out: list[dict[str, Any]] = []
    want_partial = total_matched < 5 or any_span or window.mode == "truncated_after_last_unit"

    if want_partial and window.lookahead_units:
        if window.mode == "truncated_after_last_unit":
            req_units = (
                min_continuous_units
                if min_continuous_units_explicit
                else min(min_continuous_units, len(window.target_units))
            )
            latest_confirmable = window.metadata.get("latest_confirmable_time")
        else:
            req_units = min_continuous_units
            latest_confirmable = None

        partial_candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for rec in pool:
            if rec.room_key in matched_keys:
                continue
            win_spans = _contiguous_spans_in_subset(rec.free_units, window.lookahead_units, slot_map)
            qualifying: list[dict[str, Any]] = []
            for sp in win_spans:
                span_len = sp["end_unit"] - sp["start_unit"] + 1
                metric = span_len if window.is_explicit_noon else sp["effective_unit_count"]
                if metric >= req_units:
                    qualifying.append(sp)
            if not qualifying:
                continue

            full_free_spans, _ = spans_by_key[rec.room_key]
            best_metric = max(
                (sp["end_unit"] - sp["start_unit"] + 1) if window.is_explicit_noon else sp["effective_unit_count"]
                for sp in qualifying
            )
            earliest_start = min(sp["start_unit"] for sp in qualifying)

            p_item: dict[str, Any] = {
                "room": rec.display_name,
                "building": rec.building,
                "floor": rec.floor,
                "seats_for_lesson": rec.seats_for_lesson,
                "stale": rec.stale,
                "data_fetched_at": rec.data_fetched_at,
                "window_free_spans": qualifying,
                "free_spans": full_free_spans,
            }
            if rec.zone is not None:
                p_item["zone"] = rec.zone
            if rec.wing is not None:
                p_item["wing"] = rec.wing
            if latest_confirmable is not None:
                p_item["confirmed_from"] = qualifying[-1]["start_time"]
                p_item["confirmed_until"] = qualifying[-1]["end_time"]
            if rec.metadata_degraded:
                p_item["metadata_degraded"] = True
            if rec.tags:
                p_item["tags"] = rec.tags

            floor_rank_p = pref_floor_ranks.get(rec.floor, _UNPREFERRED_RANK) if rec.floor is not None else _UNPREFERRED_RANK
            bldg_rank_p = _building_pref_rank(rec.building, rec.zone, pref_bldg_ranks, pref_zone_ranks)
            p_sort = (
                rec.stale,
                rec.wing_prio,
                floor_rank_p,
                -best_metric,
                earliest_start,
                bldg_rank_p,
                rec.floor is None,
                rec.floor if rec.floor is not None else 999,
                natural_sort_key(rec.display_name),
            )
            partial_candidates.append((p_sort, p_item))

        partial_candidates.sort(key=lambda x: x[0])
        partial_out = [c[1] for c in partial_candidates[: max(1, limit)]]

    # Single-hop relay: complete prefix [t_start..k] + complete suffix [k+1..t_end].
    relay_out: list[dict[str, Any]] = []
    want_relay = (
        (total_matched < 5 or any_span)
        and window.mode != "truncated_after_last_unit"
        and len(window.target_units) >= 2
        and window.target_units == list(range(window.target_units[0], window.target_units[-1] + 1))
    )
    if want_relay:
        t_start = window.target_units[0]
        t_end = window.target_units[-1]
        non_full_pool = sorted(
            (rec for rec in pool if rec.room_key not in matched_keys),
            key=lambda r: (
                r.stale,
                _building_pref_rank(r.building, r.zone, pref_bldg_ranks, pref_zone_ranks),
                r.building,
                r.floor is None,
                r.floor or 999,
                natural_sort_key(r.display_name),
            ),
        )
        best_by_pair: dict[tuple[str, str], tuple[tuple[Any, ...], dict[str, Any]]] = {}

        for k in range(t_start, t_end):
            prefix_units = list(range(t_start, k + 1))
            suffix_units = list(range(k + 1, t_end + 1))

            prefix_metric = (
                len(prefix_units)
                if window.is_explicit_noon
                else sum(1 for u in prefix_units if not slot_map[u].is_noon)
            )
            suffix_metric = (
                len(suffix_units)
                if window.is_explicit_noon
                else sum(1 for u in suffix_units if not slot_map[u].is_noon)
            )
            if prefix_metric < min_continuous_units or suffix_metric < min_continuous_units:
                continue

            prefix_set = set(prefix_units)
            suffix_set = set(suffix_units)
            first_cands = [r for r in non_full_pool if prefix_set.issubset(r.free_units)]
            second_cands = [r for r in non_full_pool if suffix_set.issubset(r.free_units)]
            if not first_cands or not second_cands:
                continue

            switch_window = f"{slot_map[k].end_str}-{slot_map[k + 1].start_str}"
            p_span = _make_span(t_start, k, slot_map)
            s_span = _make_span(k + 1, t_end, slot_map)

            for a in first_cands[:30]:
                for b in second_cands[:30]:
                    if a.room_key == b.room_key:
                        continue
                    same_bldg = a.building == b.building
                    same_flr = same_bldg and a.floor is not None and a.floor == b.floor
                    any_stale = a.stale or b.stale
                    balance = abs(prefix_metric - suffix_metric)
                    rank = (
                        any_stale,
                        not same_bldg,
                        not same_flr,
                        balance,
                        _building_pref_rank(a.building, a.zone, pref_bldg_ranks, pref_zone_ranks),
                        _building_pref_rank(b.building, b.zone, pref_bldg_ranks, pref_zone_ranks),
                        a.floor is None,
                        a.floor if a.floor is not None else 999,
                        natural_sort_key(a.display_name),
                        natural_sort_key(b.display_name),
                    )
                    pair_key = (a.room_key, b.room_key)
                    if pair_key in best_by_pair and best_by_pair[pair_key][0] <= rank:
                        continue
                    pair_obj = {
                        "same_building": same_bldg,
                        "same_floor": same_flr,
                        "any_stale": any_stale,
                        "switch_after_unit": k,
                        "switch_window": switch_window,
                        "first": {
                            "room": a.display_name,
                            "building": a.building,
                            "floor": a.floor,
                            "seats_for_lesson": a.seats_for_lesson,
                            "stale": a.stale,
                            "data_fetched_at": a.data_fetched_at,
                            "span": p_span,
                        },
                        "second": {
                            "room": b.display_name,
                            "building": b.building,
                            "floor": b.floor,
                            "seats_for_lesson": b.seats_for_lesson,
                            "stale": b.stale,
                            "data_fetched_at": b.data_fetched_at,
                            "span": s_span,
                        },
                    }
                    best_by_pair[pair_key] = (rank, pair_obj)

        sorted_relays = sorted(best_by_pair.values(), key=lambda x: x[0])
        relay_out = [p[1] for p in sorted_relays[:3]]

    return {
        "total_matched": total_matched,
        "rooms": rooms_out,
        "floor_summary": floor_summary,
        "partial_rooms": partial_out,
        "relay_pairs": relay_out,
        "unknown_excluded_count": unknown_excluded_count,
        "unknown_status_count": unknown_status_count,
        "unknown_floor_count": unknown_floor_count,
        "unknown_seats_count": unknown_seats_count,
        "small_rooms_excluded_count": small_rooms_excluded_count,
    }


def evaluate_fallback_rooms(
    records: list[RoomRecord],
    *,
    floor_filter: set[int] | None = None,
    preferred_floors: Sequence[int] | set[int] | None = None,
    preferred_buildings: Sequence[str] | None = None,
    zone_filters: dict[str, set[str]] | None = None,
    min_seats: int | None = None,
    include_small: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """Filter, rank, and summarize clean RoomRecords from Entry B single-slice `free-list` fallback."""
    effective_include_small = include_small or (min_seats is not None and min_seats <= SMALL_ROOM_SEATS_THRESHOLD)
    pref_floor_ranks = _build_floor_rank_map(preferred_floors) if (preferred_floors and floor_filter is None) else {}
    pref_bldg_ranks, pref_zone_ranks = _build_building_rank_maps(preferred_buildings)

    matched: list[tuple[tuple[Any, ...], dict[str, Any], RoomRecord]] = []
    hidden_small_count = 0
    unknown_excluded_count = 0

    for rec in records:
        verdict, _unk_status, unk_floor, _unk_seats = classify_room_filters(
            building=rec.building,
            zone=rec.zone,
            floor=rec.floor,
            seats_for_lesson=rec.seats_for_lesson,
            enabled=rec.enabled,
            virtual=rec.virtual,
            non_study=rec.non_study,
            status="ok",
            zone_filters=zone_filters,
            floor_filter=floor_filter,
            min_seats=min_seats,
            effective_include_small=effective_include_small,
        )
        if verdict == "exclude":
            continue
        if verdict == "hidden_small":
            if not unk_floor:
                hidden_small_count += 1
            continue
        if verdict == "unknown":
            unknown_excluded_count += 1
            continue

        row: dict[str, Any] = {
            "room": rec.display_name,
            "building": rec.building,
            "floor": rec.floor,
            "seats_for_lesson": rec.seats_for_lesson,
            "stale": False,
            "data_fetched_at": rec.data_fetched_at,
            "free_until": None,
            "next_occupied": None,
            "free_spans": None,
        }
        if rec.zone is not None:
            row["zone"] = rec.zone
        if rec.wing is not None:
            row["wing"] = rec.wing
        if rec.tags:
            row["tags"] = rec.tags

        floor_rank = pref_floor_ranks.get(rec.floor, _UNPREFERRED_RANK) if rec.floor is not None else _UNPREFERRED_RANK
        bldg_rank = _building_pref_rank(rec.building, rec.zone, pref_bldg_ranks, pref_zone_ranks)
        sort_key = (
            rec.wing_prio,
            floor_rank,
            bldg_rank,
            rec.floor is None,
            rec.floor if rec.floor is not None else 999,
            natural_sort_key(rec.display_name),
        )
        matched.append((sort_key, row, rec))

    matched.sort(key=lambda x: x[0])
    rooms_out = [m[1] for m in matched[: max(1, limit)]]
    floor_summary = build_floor_summary(
        [(rec.building, rec.zone, rec.floor, rec.display_name, rec.wing_prio, rec.wing) for _sk, _row, rec in matched],
        preferred_buildings=preferred_buildings,
    )
    return {
        "total_matched": len(matched),
        "rooms": rooms_out,
        "floor_summary": floor_summary,
        "unknown_excluded_count": unknown_excluded_count,
        "small_rooms_excluded_count": hidden_small_count,
    }


def compute_zero_match_certainty(
    *,
    query_window_mode: str,
    covered_count: int,
    requested_count: int,
    stale_building_count: int,
    unknown_excluded_count: int,
) -> str:
    """Zero-match certainty: truncated_after_last_unit takes highest precedence."""
    if query_window_mode == "truncated_after_last_unit":
        return "no_confirmed_match"
    if covered_count == requested_count and stale_building_count == 0 and unknown_excluded_count == 0:
        return "confirmed_none"
    return "no_confirmed_match"


def find_week_for_date(weeks: list[dict[str, Any]], target_date: date) -> dict[str, Any] | None:
    target_s = target_date.isoformat()
    for w in weeks:
        if w["start_date"] <= target_s <= w["end_date"]:
            return w
    return None


def _is_monotonic_single_semester(weeks: list[dict[str, Any]]) -> bool:
    """Fallback guard when `semesterName` is absent: allow only strictly monotonic single-semester calendars."""
    if not weeks:
        return False
    prev_end: date | None = None
    prev_week: int | None = None
    for w in weeks:
        w_num = w.get("week_of_semester")
        if not isinstance(w_num, int) or isinstance(w_num, bool) or w_num < 1:
            return False
        try:
            s_d = date.fromisoformat(str(w.get("start_date") or ""))
            e_d = date.fromisoformat(str(w.get("end_date") or ""))
        except ValueError:
            return False
        if s_d > e_d:
            return False
        if prev_end is not None and (s_d <= prev_end or w_num <= (prev_week or 0)):
            return False
        prev_end = e_d
        prev_week = w_num
    return True


def _get_semester_week_range(
    weeks: list[dict[str, Any]],
    *,
    ref_date: date | None = None,
) -> tuple[date, date, str | None] | None:
    """Resolve [min_start, max_end, semester_name] for a single semester (never merges across semesters)."""
    if not weeks:
        return None
    sem_names = {w.get("semester_name") for w in weeks if isinstance(w.get("semester_name"), str) and w.get("semester_name")}
    has_unlabeled = any(not w.get("semester_name") for w in weeks)

    chosen_weeks: list[dict[str, Any]] | None = None
    if not sem_names:
        if not _is_monotonic_single_semester(weeks):
            return None
        chosen_weeks = list(weeks)
    else:
        if ref_date is not None:
            hit = find_week_for_date(weeks, ref_date)
            if hit is not None:
                hit_sem = hit.get("semester_name")
                if isinstance(hit_sem, str) and hit_sem:
                    chosen_weeks = [w for w in weeks if w.get("semester_name") == hit_sem]
                else:
                    return None

        if chosen_weeks is None:
            if len(sem_names) == 1 and not has_unlabeled:
                chosen_weeks = list(weeks)
            else:
                return None

    chosen_weeks.sort(key=lambda w: w["start_date"])
    return (
        date.fromisoformat(chosen_weeks[0]["start_date"]),
        date.fromisoformat(chosen_weeks[-1]["end_date"]),
        chosen_weeks[0].get("semester_name"),
    )


def is_b_start_date_aligned(
    start_date_raw: Any,
    weeks: list[dict[str, Any]],
    *,
    ref_date: date | None = None,
) -> tuple[bool, date | None, tuple[date, date, str | None] | None]:
    """Verify Entry B's official startDate falls inside Entry A's target semester [A_min_start, A_max_end]."""
    if not isinstance(start_date_raw, str) or not start_date_raw.strip():
        return False, None, None
    try:
        b_start = date.fromisoformat(start_date_raw.strip()[:10])
    except ValueError:
        return False, None, None
    sem_range = _get_semester_week_range(weeks, ref_date=ref_date)
    if sem_range is None:
        return False, b_start, None
    sem_min, sem_max, _ = sem_range
    return (sem_min <= b_start <= sem_max), b_start, sem_range


def _week_calendar_signature(weeks: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (w.get("start_date"), w.get("end_date"), w.get("week_of_semester"), w.get("semester_name"))
        for w in weeks
    ]


def is_new_semester_weeks(old_weeks: list[dict[str, Any]], new_weeks: list[dict[str, Any]]) -> bool:
    """Distinguish new semester publication from same-semester week extension."""
    if not old_weeks or not new_weeks:
        return True
    if _week_calendar_signature(new_weeks) == _week_calendar_signature(old_weeks):
        return False
    old_sems = {w.get("semester_name") for w in old_weeks if w.get("semester_name")}
    new_sems = {w.get("semester_name") for w in new_weeks if w.get("semester_name")}
    if old_sems and new_sems and old_sems != new_sems:
        return True
    if (not old_sems and not _is_monotonic_single_semester(old_weeks)) or (
        not new_sems and not _is_monotonic_single_semester(new_weeks)
    ):
        return True
    if new_weeks[0]["start_date"] != old_weeks[0]["start_date"]:
        return True
    return False


def layout_has_valid_units(layout_resp: Any) -> bool:
    """Validate every courseUnit's unit number, `time`, and non-placeholder `changeTime` before persisting."""
    if not isinstance(layout_resp, dict):
        return False
    raw_units = layout_resp.get("courseUnits")
    if not isinstance(raw_units, list) or not raw_units:
        return False
    for item in raw_units:
        if not isinstance(item, dict):
            return False
        val_raw = item.get("value")
        if isinstance(val_raw, bool):
            return False
        try:
            u_num = int(str(val_raw))
        except (TypeError, ValueError):
            return False
        if u_num < 1:
            return False
        if _try_parse_time_range(item.get("time")) is None:
            return False
        c_raw = item.get("changeTime")
        if c_raw is not None:
            if not isinstance(c_raw, str):
                return False
            c_trimmed = c_raw.strip()
            if c_trimmed and c_trimmed != "00:00-00:00" and _try_parse_time_range(c_trimmed) is None:
                return False
    return True
