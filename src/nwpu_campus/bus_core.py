"""Pure campus bus cleaning and 5-state booking engine (zero I/O, zero storage imports)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from nwpu_campus.campus import (
    CAMPUS_DISPLAY,
    infer_campus_key,
    normalize_campus,
    parse_hhmm,
)
from nwpu_campus.errors import (
    CAMPUS_TZ,
    InvalidArgsError,
    UpstreamError,
    build_schema_diff,
)

_RAW_ROUTE_KEYS = ("Objid", "Type", "Name", "StartStation", "EndStation", "StudentCharge", "TeacherStaffCharge")
_RAW_TRIP_KEYS = ("objId", "rq", "fcsj", "yyrs", "kyyrs", "sfkyy", "tsxx", "yyjzxx", "xshyrs", "jshyrs", "zhyrs", "bcms")
_RAW_RESERVATION_KEYS = (
    "yydh", "YYDH", "orderNo", "OrderNo", "yybh",
    "yyzt", "YYZT", "status", "Status",
    "shr", "SHR", "reviewer",
    "xlmc", "XLMC", "routeName", "lineName", "Name", "name",
    "ccrq", "CCRQ", "yyrq", "YYRQ", "date", "Date",
    "fcsj", "FCSJ", "sjd", "SJD", "time", "Time",
    "fy", "FY", "fee",
)

_OPEN_AT_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})\s*开放预约")
_DEADLINE_AT_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})\s*截止预约?")
_ISO_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_HHMM_RE = re.compile(r"(\d{1,2}):(\d{2})")


@dataclass(frozen=True, slots=True)
class CleanBusRoute:
    obj_id: str
    bus_type: str
    name: str
    start_station: str
    end_station: str
    origin_campus: str | None
    dest_campus: str | None
    student_charge: str | None
    staff_charge: str | None


def _parse_dt_match(m: re.Match[str]) -> datetime | None:
    try:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            0,
            tzinfo=CAMPUS_TZ,
        )
    except ValueError:
        return None


def parse_open_at(tsxx: Any) -> datetime | None:
    """Extract open-booking timestamp from `tsxx` (e.g. '2026-12-03 11:30 开放预约')."""
    if not isinstance(tsxx, str) or not tsxx.strip():
        return None
    m = _OPEN_AT_RE.search(tsxx)
    return _parse_dt_match(m) if m else None


def parse_deadline_at(yyjzxx: Any) -> datetime | None:
    """Extract booking deadline timestamp from `yyjzxx` (e.g. '2026-12-02 13:30截止预约')."""
    if not isinstance(yyjzxx, str) or not yyjzxx.strip():
        return None
    m = _DEADLINE_AT_RE.search(yyjzxx)
    return _parse_dt_match(m) if m else None


def _parse_int_field(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            return int(s)
    return None


def _parse_departure_dt(target_date: date, fcsj: Any) -> tuple[str | None, int | None, datetime | None]:
    if not isinstance(fcsj, str) or not fcsj.strip():
        return None, None, None
    m = _HHMM_RE.search(fcsj.strip())
    if not m:
        return None, None, None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None, None, None
    dep_dt = datetime(target_date.year, target_date.month, target_date.day, hh, mm, 0, tzinfo=CAMPUS_TZ)
    return f"{hh:02d}:{mm:02d}", hh * 60 + mm, dep_dt


def _first_text(item: dict[str, Any], *keys: str) -> str:
    for k in keys:
        val = item.get(k)
        if val is None:
            continue
        s = str(val).strip()
        if s and s.lower() != "null":
            return s
    return ""


def extract_raw_bus_routes(payload: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Validate `/api/GetRouteByType` response and extract whitelisted raw route dicts + reservationDays."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True or not isinstance(payload.get("data"), dict):
        raise UpstreamError(
            "校车线路接口响应结构与预期不符，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="hq-bus:get-route-by-type",
            http_status=200,
            schema_diff=build_schema_diff("hq-bus:get-route-by-type", ["isSuccess", "data"], payload),
        )
    data = payload["data"]
    raw_routes = data.get("filteredBusRoutes")
    if not isinstance(raw_routes, list):
        raise UpstreamError(
            "校车线路接口缺少 filteredBusRoutes 字段，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="hq-bus:get-route-by-type",
            http_status=200,
            schema_diff=build_schema_diff("hq-bus:get-route-by-type", ["filteredBusRoutes"], data),
        )

    items: list[dict[str, Any]] = []
    for raw in raw_routes:
        if not isinstance(raw, dict):
            continue
        trimmed = {k: raw[k] for k in _RAW_ROUTE_KEYS if k in raw and raw[k] is not None}
        if str(trimmed.get("Objid") or "").strip():
            items.append(trimmed)

    raw_days = data.get("reservationDays")
    res_days: dict[str, str] = {}
    if isinstance(raw_days, dict):
        for k in ("TQYYXZTS", "YYWYXZTS", "JCTQYYXZTS"):
            if k in raw_days and raw_days[k] is not None:
                res_days[k] = str(raw_days[k]).strip()

    return items, res_days


def extract_raw_bus_trips(payload: Any) -> list[dict[str, Any]]:
    """Validate `/api/GetReserveInfoList` response and extract whitelisted raw trip dicts."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True or not isinstance(payload.get("data"), list):
        raise UpstreamError(
            "校车班次接口响应结构与预期不符，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="hq-bus:get-reserve-info-list",
            http_status=200,
            schema_diff=build_schema_diff("hq-bus:get-reserve-info-list", ["isSuccess", "data"], payload),
        )
    rows: list[dict[str, Any]] = []
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_TRIP_KEYS if k in item}
        if trimmed:
            rows.append(trimmed)
    return rows


def extract_raw_bus_reservations(payload: Any) -> list[dict[str, Any]]:
    """Validate `/api/GetMyAppointment` response (`data.list`) and extract whitelisted raw rows."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True or not isinstance(payload.get("data"), dict):
        raise UpstreamError(
            "校车个人预约接口响应结构与预期不符，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="hq-bus:get-my-appointment",
            http_status=200,
            schema_diff=build_schema_diff("hq-bus:get-my-appointment", ["isSuccess", "data"], payload),
        )
    data = payload["data"]
    raw_list = data.get("list")
    if raw_list is None:
        raw_list = data.get("List")
    if not isinstance(raw_list, list):
        raise UpstreamError(
            "校车个人预约接口缺少 data.list 列表，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="hq-bus:get-my-appointment",
            http_status=200,
            schema_diff=build_schema_diff("hq-bus:get-my-appointment", ["list"], data),
        )
    rows: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_RESERVATION_KEYS if k in item and item[k] is not None}
        if trimmed:
            rows.append(trimmed)
    return rows


def parse_advance_booking_days(res_days: dict[str, Any] | None) -> int | None:
    """Parse commuter advance booking window (`TQYYXZTS`) from raw reservationDays."""
    if not isinstance(res_days, dict):
        return None
    raw = str(res_days.get("TQYYXZTS") or "").strip()
    return int(raw) if raw.isdigit() else None


def clean_bus_routes(raw_items: Sequence[dict[str, Any]]) -> list[CleanBusRoute]:
    """Project raw `GetRouteByType` items into normalized CleanBusRoute records using `campus.py` rules."""
    out: list[CleanBusRoute] = []
    for item in raw_items:
        obj_id = _first_text(item, "Objid", "objId", "ObjId")
        name = _first_text(item, "Name", "name")
        if not obj_id and not name:
            continue
        start_st = _first_text(item, "StartStation", "startStation")
        end_st = _first_text(item, "EndStation", "endStation")
        origin_c = infer_campus_key(start_st)
        dest_c = infer_campus_key(end_st)
        # Fallback: infer from route name like "长安到友谊" if station names omit campus keyword.
        if (origin_c is None or dest_c is None) and "到" in name:
            left, right = name.split("到", 1)
            origin_c = origin_c or infer_campus_key(left)
            dest_c = dest_c or infer_campus_key(right)
        out.append(
            CleanBusRoute(
                obj_id=obj_id,
                bus_type=_first_text(item, "Type", "type") or "通勤车",
                name=name or f"{start_st}到{end_st}",
                start_station=start_st,
                end_station=end_st,
                origin_campus=origin_c,
                dest_campus=dest_c,
                student_charge=_first_text(item, "StudentCharge", "studentCharge") or None,
                staff_charge=_first_text(item, "TeacherStaffCharge", "teacherStaffCharge") or None,
            )
        )
    return out


def filter_routes(
    routes: Sequence[CleanBusRoute],
    *,
    origin_arg: str | None = None,
    dest_arg: str | None = None,
) -> list[CleanBusRoute]:
    """Filter routes by `--origin` / `--dest` using campus alias normalization with station substring fallback."""
    origin_campus: str | None = None
    dest_campus: str | None = None
    origin_raw = origin_arg.strip() if isinstance(origin_arg, str) and origin_arg.strip() else None
    dest_raw = dest_arg.strip() if isinstance(dest_arg, str) and dest_arg.strip() else None

    if origin_raw is not None:
        origin_campus = infer_campus_key(origin_raw)
        if origin_campus is None:
            # Raise deterministic InvalidArgsError if clearly invalid campus/station
            if not any(origin_raw in r.start_station or origin_raw in r.name for r in routes):
                normalize_campus(origin_raw)
    if dest_raw is not None:
        dest_campus = infer_campus_key(dest_raw)
        if dest_campus is None:
            if not any(dest_raw in r.end_station or dest_raw in r.name for r in routes):
                normalize_campus(dest_raw)

    if origin_campus and dest_campus and origin_campus == dest_campus:
        raise InvalidArgsError(
            f"起点与终点不能同为{CAMPUS_DISPLAY[origin_campus]}。",
            hint="通勤车线路为 长安 ↔ 友谊，请检查 --origin 与 --dest。",
            stage="arg_parse",
        )

    matched: list[CleanBusRoute] = []
    for r in routes:
        if origin_campus is not None:
            if r.origin_campus != origin_campus:
                continue
        elif origin_raw is not None:
            if origin_raw not in r.start_station and not r.name.startswith(origin_raw):
                continue

        if dest_campus is not None:
            if r.dest_campus != dest_campus:
                continue
        elif dest_raw is not None:
            if dest_raw not in r.end_station and not r.name.endswith(dest_raw):
                continue

        matched.append(r)
    return matched


def compute_effective_expires_at(
    raw_rows: Sequence[dict[str, Any]],
    fetched_at: datetime,
    *,
    ttl_minutes: int = 3,
) -> datetime:
    """Compute event-aware expiry: min(fetched_at + TTL, earliest open_at > fetched_at, earliest deadline_at > fetched_at)."""
    expires = fetched_at + timedelta(minutes=max(1, ttl_minutes))
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        open_dt = parse_open_at(row.get("tsxx"))
        if open_dt is not None and fetched_at < open_dt < expires:
            expires = open_dt
        deadline_dt = parse_deadline_at(row.get("yyjzxx"))
        if deadline_dt is not None and fetched_at < deadline_dt < expires:
            expires = deadline_dt
    return expires


def crossed_unopened_release_window(
    raw_rows: Sequence[dict[str, Any]],
    req_start: datetime,
    req_end: datetime,
) -> bool:
    """Return True when a fetch started before a trip's open_at, returned at/after it, and still saw sfkyy=False."""
    if req_end <= req_start:
        return False
    for row in raw_rows:
        if not isinstance(row, dict) or row.get("sfkyy") is not False:
            continue
        open_dt = parse_open_at(row.get("tsxx"))
        if open_dt is not None and req_start < open_dt <= req_end:
            return True
    return False


def evaluate_trip_row(
    raw_row: dict[str, Any],
    route: CleanBusRoute,
    target_date: date,
    *,
    now_dt: datetime,
    data_is_fresh: bool,
    fetched_at_str: str,
    stale_reason: str | None = None,
) -> dict[str, Any] | None:
    """Evaluate one raw bus trip row using strict 5-state priority (live-verified `full` before `closed`)."""
    dep_str, dep_min, dep_dt = _parse_departure_dt(target_date, raw_row.get("fcsj"))
    if dep_str is None or dep_min is None or dep_dt is None:
        return None

    booked = _parse_int_field(raw_row.get("yyrs"))
    capacity = _parse_int_field(raw_row.get("kyyrs"))
    remaining = max(0, capacity - booked) if (capacity is not None and booked is not None) else None
    sfkyy = raw_row.get("sfkyy") if isinstance(raw_row.get("sfkyy"), bool) else None
    tsxx = str(raw_row.get("tsxx") or "").strip() or None
    yyjzxx = str(raw_row.get("yyjzxx") or "").strip() or None
    bcms = str(raw_row.get("bcms") or "").strip() or None

    open_dt = parse_open_at(tsxx)
    deadline_dt = parse_deadline_at(yyjzxx)

    booking_status: str
    closed_reason: str | None = None
    stale = False
    deadline_unknown = False
    status_note: str | None = None

    # Priority 1: physical departure always overrides stale cache or old sfkyy=true.
    if now_dt >= dep_dt:
        booking_status = "closed"
        closed_reason = "departed"
    elif deadline_dt is not None and now_dt >= deadline_dt:
        booking_status = "closed"
        closed_reason = "past_deadline"
    elif not data_is_fresh:
        booking_status = "unknown_stale"
        stale = True
        if stale_reason == "expired_during_query":
            status_note = "查询期间该线路快照已到达有效期或放票时间点，余位与可约态无法确认，建议重新查询。"
        else:
            status_note = "缓存已过期且实时刷新失败，旧余位无法确认当前可约状态。"
    elif sfkyy is False and open_dt is not None:
        booking_status = "not_open_yet"
        if now_dt >= open_dt:
            status_note = "已过预计开放时间，但校方本次实查仍显示暂未开放预约，请以官方页面为准。"
    # Priority 4b: live hq-bus sets sfkyy=false when yyrs == kyyrs, so check full before closed_by_server.
    elif capacity is not None and capacity > 0 and remaining is not None and remaining <= 0:
        booking_status = "full"
    elif sfkyy is False:
        booking_status = "closed"
        closed_reason = "closed_by_server"
    elif sfkyy is True and (remaining is None or remaining > 0):
        booking_status = "open"
        if deadline_dt is None:
            deadline_unknown = True
            status_note = "未解析到预约截止时间，请以官方页面为准。"
    else:
        booking_status = "unknown_stale"
        stale = True
        status_note = "上游未返回明确可约标记，无法确认当前是否可约。"

    item: dict[str, Any] = {
        "trip_id": str(raw_row.get("objId") or "").strip(),
        "date": target_date.isoformat(),
        "depart_time": dep_str,
        "departure_at": dep_dt.isoformat(timespec="seconds"),
        "route_id": route.obj_id,
        "route_name": route.name,
        "origin": route.start_station,
        "dest": route.end_station,
        "origin_campus": route.origin_campus,
        "dest_campus": route.dest_campus,
        "booked": booked,
        "capacity": capacity,
        "remaining": remaining,
        "booking_status": booking_status,
        "closed_reason": closed_reason,
        "stale": stale,
        "open_at": open_dt.isoformat(timespec="seconds") if open_dt is not None else None,
        "deadline_at": deadline_dt.isoformat(timespec="seconds") if deadline_dt is not None else None,
        "deadline_unknown": deadline_unknown,
        "student_charge": route.student_charge,
        "staff_charge": route.staff_charge,
        "hint": tsxx,
        "deadline_text": yyjzxx,
        "note": bcms,
        "status_note": status_note,
        "data_fetched_at": fetched_at_str,
        "_depart_min": dep_min,
    }
    return item


def evaluate_bus_trips(
    route_blocks: Sequence[tuple[CleanBusRoute, list[dict[str, Any]], bool, str | None, str | None]],
    target_date: date,
    *,
    now_dt: datetime,
    after_arg: str | None = None,
    before_arg: str | None = None,
    available_only: bool = False,
    include_departed: bool = False,
) -> dict[str, Any]:
    """Evaluate, filter, sort, and summarize bus trips across selected routes."""
    after_min = parse_hhmm(after_arg) if after_arg else None
    before_min = parse_hhmm(before_arg) if before_arg else None
    if after_min is not None and before_min is not None and after_min > before_min:
        raise InvalidArgsError(
            f"无效的时间过滤范围：--after {after_arg} 晚于 --before {before_arg}。",
            hint="请确保 --after 不晚于 --before。",
            stage="arg_parse",
        )

    route_rank: dict[tuple[str, str], int] = {}
    evaluated: list[dict[str, Any]] = []
    for idx, (route, raw_rows, data_is_fresh, fetched_at_str, stale_reason) in enumerate(route_blocks):
        route_rank.setdefault((route.obj_id, route.name), idx)
        for row in raw_rows:
            ev = evaluate_trip_row(
                row,
                route,
                target_date,
                now_dt=now_dt,
                data_is_fresh=data_is_fresh,
                fetched_at_str=fetched_at_str,
                stale_reason=stale_reason,
            )
            if ev is not None:
                evaluated.append(ev)

    departed_filtered_count = 0
    filtered: list[dict[str, Any]] = []
    for item in evaluated:
        dep_min = item["_depart_min"]
        if not include_departed and item["closed_reason"] == "departed":
            departed_filtered_count += 1
            continue
        if after_min is not None and dep_min < after_min:
            continue
        if before_min is not None and dep_min > before_min:
            continue
        if available_only and item["booking_status"] != "open":
            continue
        filtered.append(item)

    # Group by route order first so multi-route queries never interleave opposing directions.
    filtered.sort(
        key=lambda t: (route_rank.get((t["route_id"], t["route_name"]), 0), t["route_name"], t["_depart_min"], t["trip_id"])
    )

    status_counts = {
        "open": 0,
        "full": 0,
        "not_open_yet": 0,
        "closed": 0,
        "unknown_stale": 0,
    }
    next_open_at: str | None = None
    public_trips: list[dict[str, Any]] = []
    for item in filtered:
        st = item["booking_status"]
        if st in status_counts:
            status_counts[st] += 1
        if st == "not_open_yet" and item["open_at"]:
            if next_open_at is None or item["open_at"] < next_open_at:
                next_open_at = item["open_at"]
        clean_item = {k: v for k, v in item.items() if k != "_depart_min"}
        public_trips.append(clean_item)

    return {
        "trips": public_trips,
        "summary": {
            "total_count": len(public_trips),
            "open_count": status_counts["open"],
            "full_count": status_counts["full"],
            "not_open_yet_count": status_counts["not_open_yet"],
            "closed_count": status_counts["closed"],
            "unknown_stale_count": status_counts["unknown_stale"],
            "departed_filtered_count": departed_filtered_count,
            "next_open_at": next_open_at,
        },
    }


def _normalize_iso_date(raw: str) -> str:
    if not raw:
        return ""
    m = _ISO_DATE_RE.search(raw)
    if not m:
        return raw
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return raw


def _normalize_hhmm(raw: str) -> str:
    if not raw:
        return ""
    m = _HHMM_RE.search(raw)
    if not m:
        return raw
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return raw


def clean_bus_reservations(raw_rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Clean and deduplicate raw `GetMyAppointment` records into unified reservation dicts."""
    out: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        order_no = _first_text(item, "yydh", "YYDH", "orderNo", "OrderNo", "yybh")
        status = _first_text(item, "yyzt", "YYZT", "status", "Status")
        route_name = _first_text(item, "xlmc", "XLMC", "routeName", "lineName", "Name", "name")
        date_str = _normalize_iso_date(_first_text(item, "ccrq", "CCRQ", "yyrq", "YYRQ", "date", "Date"))
        depart_time = _normalize_hhmm(_first_text(item, "fcsj", "FCSJ", "sjd", "SJD", "time", "Time"))
        fee = _first_text(item, "fy", "FY", "fee") or None
        reviewer = _first_text(item, "shr", "SHR", "reviewer") or None

        dedup_key = (order_no, date_str, depart_time, route_name, status)
        if not any(dedup_key) or dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        origin_c: str | None = None
        dest_c: str | None = None
        if "到" in route_name:
            left, right = route_name.split("到", 1)
            origin_c = infer_campus_key(left)
            dest_c = infer_campus_key(right)

        out.append(
            {
                "order_no": order_no or None,
                "status": status or None,
                "route_name": route_name or None,
                "origin_campus": origin_c,
                "dest_campus": dest_c,
                "date": date_str or None,
                "depart_time": depart_time or None,
                "fee": fee,
                "reviewer": reviewer,
            }
        )
    out.sort(key=lambda r: (r["date"] or "", r["depart_time"] or "", r["order_no"] or ""))
    return out
