"""Pure cleaning & projection layer: wire validation, read-time cleaning, and Entry A/B fusion (zero I/O)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from nwpu_campus.campus import (
    BUILTIN_BUILDINGS,
    BUILTIN_SCHEDULES,
    default_campus_building_names,
    parse_room_name,
    resolve_symmetric_room_identity,
)
from nwpu_campus.errors import (
    CAMPUS_TZ,
    UpstreamError,
    build_schema_diff,
)

# Whitelisted raw upstream keys persisted into meta.json
_RAW_WEEK_KEYS = (
    "startDay",
    "endDay",
    "startDateOfWeek",
    "endDateOfWeek",
    "startDate",
    "endDate",
    "weekOfSemester",
    "week",
    "semesterName",
)


@dataclass(slots=True)
class RoomRecord:
    """Clean, fused classroom domain entity consumed by `rooms_compute.py` and `rooms.py`."""

    room_key: str
    display_name: str
    building: str
    floor: int | None
    seats_for_lesson: int | None
    enabled: bool | None
    virtual: bool | None
    non_study: bool
    non_study_reason: str | None
    tags: list[str]
    status: str  # "ok" | "occupied" | "unknown"
    free_units: set[int]
    stale: bool
    data_fetched_at: str
    metadata_degraded: bool
    zone: str | None = None
    wing_prio: int = 0
    wing: str | None = None


@dataclass(frozen=True, slots=True)
class CleanEntryARow:
    raw_name: str
    join_key: str
    status: str  # "ok" | "occupied" | "unknown"
    free_units: frozenset[int]


@dataclass(frozen=True, slots=True)
class CleanArchiveRoom:
    raw_name: str
    join_key: str
    canonical_name: str
    building: str
    seats_for_lesson: int | None
    enabled: bool | None
    virtual: bool | None
    experiment: bool | None
    active_ids: frozenset[int] = frozenset()
    active_source_count: int = 1


@dataclass(slots=True)
class CleanCampusMeta:
    campus_key: str
    buildings: list[str]
    jwxt_building_ids: dict[str, int]
    building_size_hints: dict[str, int]
    weeks: list[dict[str, Any]]
    schedule_raw: dict[str, Any]
    schedule_verified: bool
    jwxt_permission_denied: bool
    metadata_degraded: bool
    archive_by_building: dict[str, list[CleanArchiveRoom]]
    archive_by_join_key: dict[str, list[CleanArchiveRoom]]


def extract_raw_entry_a_buildings(payload: Any) -> list[str]:
    """Validate `/api/idleclassroom/building/{campus}` and extract raw physical building names."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise UpstreamError(
            "校方教学楼接口响应结构与预期不符。",
            hint="请运行 nwpu-campus status 并将输出提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="idle-classroom:building/{campus}",
            http_status=200,
            schema_diff=build_schema_diff("idle-classroom:building/{campus}", ["data"], payload),
        )
    return [str(x).strip() for x in payload["data"] if str(x).strip()]


def extract_raw_entry_a_weeks(payload: Any) -> list[dict[str, Any]]:
    """Validate `/api/idleclassroom/week/{campus}` and keep whitelisted raw week entries."""
    if not isinstance(payload, dict) or "data" not in payload:
        raise UpstreamError(
            "校方教学周接口响应结构与预期不符，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="idle-classroom:week/{campus}",
            http_status=200,
            schema_diff=build_schema_diff("idle-classroom:week/{campus}", ["data"], payload),
        )
    raw_list = payload.get("data")
    if not isinstance(raw_list, list):
        raise UpstreamError(
            "校方教学周接口 data 字段不是列表，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="idle-classroom:week/{campus}",
            http_status=200,
            schema_diff=build_schema_diff("idle-classroom:week/{campus}", ["data"], payload),
        )
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_WEEK_KEYS if k in item and item[k] is not None}
        if trimmed:
            out.append(trimmed)
    return out


def extract_raw_entry_a_day_rows(
    payload: Any,
    week_start: date,
) -> dict[str, list[dict[str, Any]]]:
    """Validate `/api/idleclassroom/classroom` and extract raw 3-field rows per YYYY-MM-DD (zero derived fields)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise UpstreamError(
            "校方空教室接口响应结构与预期不符，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="idle-classroom:classroom",
            http_status=200,
            exception_type="KeyError",
            schema_diff=build_schema_diff("idle-classroom:classroom", ["data"], payload),
        )

    data_obj = payload["data"]
    count_map = data_obj.get("countMap")
    if not isinstance(count_map, dict):
        raise UpstreamError(
            "校方空教室接口缺少 countMap 字段，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="idle-classroom:classroom",
            http_status=200,
            exception_type="KeyError",
            schema_diff=build_schema_diff("idle-classroom:classroom", ["countMap"], data_obj),
        )

    days_out: dict[str, list[dict[str, Any]]] = {}
    for day_idx in range(1, 8):
        day_key = str(day_idx)
        day_date_str = (week_start + timedelta(days=day_idx - 1)).isoformat()
        rows = count_map.get(day_key)
        raw_day_rows: list[dict[str, Any]] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    raise UpstreamError(
                        "校方空教室接口条目结构异常，无法解析。",
                        hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                        stage="schema_parse",
                        endpoint_template="idle-classroom:classroom",
                        http_status=200,
                        exception_type="TypeError",
                        schema_diff=build_schema_diff(
                            "idle-classroom:classroom", ["classroomName", "unitList", "isIdle"], row
                        ),
                    )
                if "classroomName" not in row:
                    raise UpstreamError(
                        "校方空教室接口响应结构与预期不符，无法解析。",
                        hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                        stage="schema_parse",
                        endpoint_template="idle-classroom:classroom",
                        http_status=200,
                        exception_type="KeyError",
                        schema_diff=build_schema_diff(
                            "idle-classroom:classroom", ["classroomName", "unitList", "isIdle"], row
                        ),
                    )
                raw_name = row.get("classroomName")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                raw_day_rows.append(
                    {
                        "classroomName": raw_name.strip(),
                        "isIdle": row.get("isIdle"),
                        "unitList": row.get("unitList"),
                    }
                )
        if raw_day_rows:
            days_out[day_date_str] = raw_day_rows
    return days_out


def extract_raw_entry_b_buildings(payload: Any) -> dict[str, int]:
    """Validate `/student/ws/room/get-buildings` and return `{nameZh: id}`."""
    if not isinstance(payload, list):
        raise UpstreamError(
            "教务楼栋目录接口响应结构与预期不符。",
            hint="请运行 nwpu-campus status 并将输出提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:get-buildings",
            http_status=200,
            exception_type="TypeError",
            final_page_category="known_target",
            schema_diff=build_schema_diff("jwxt:get-buildings", [], payload),
        )
    out: dict[str, int] = {}
    for jb in payload:
        if (
            isinstance(jb, dict)
            and isinstance(jb.get("nameZh"), str)
            and jb["nameZh"].strip()
            and isinstance(jb.get("id"), int)
            and not isinstance(jb.get("id"), bool)
        ):
            out[jb["nameZh"].strip()] = jb["id"]
    return out


def extract_raw_entry_b_rooms(payload: Any) -> list[dict[str, Any]]:
    """Validate `/student/ws/room/get-rooms` and return whitelisted raw Entry B room facts (zero derived keys)."""
    if not isinstance(payload, list) or any(not isinstance(r, dict) for r in payload):
        raise UpstreamError(
            "教务教室档案接口响应结构与预期不符。",
            hint="请运行 nwpu-campus status 并将输出提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:get-rooms",
            http_status=200,
            exception_type="TypeError",
            final_page_category="known_target",
            schema_diff=build_schema_diff("jwxt:get-rooms", [], payload),
        )
    out: list[dict[str, Any]] = []
    for r in payload:
        raw_name = str(r.get("nameZh") or "").strip()
        if not raw_name:
            continue
        rec: dict[str, Any] = {"nameZh": raw_name}
        rid = r.get("id")
        if isinstance(rid, int) and not isinstance(rid, bool):
            rec["id"] = rid
        code = r.get("code")
        if isinstance(code, str) and code.strip():
            rec["code"] = code.strip()
        seats = r.get("seatsForLesson")
        rec["seatsForLesson"] = int(seats) if isinstance(seats, int) and not isinstance(seats, bool) else None
        rec["enabled"] = r.get("enabled") if isinstance(r.get("enabled"), bool) else None
        rec["virtual"] = r.get("virtual") if isinstance(r.get("virtual"), bool) else None
        rec["experiment"] = r.get("experiment") if isinstance(r.get("experiment"), bool) else None
        out.append(rec)
    return out


def extract_raw_entry_b_schedule(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract whitelisted raw fields from `/student/ws/room-borrow/get-table-layout-campus`."""
    return {
        "startDate": payload.get("startDate"),
        "changeMonth": payload.get("changeMonth"),
        "changeDayOfMonth": payload.get("changeDayOfMonth"),
        "courseUnits": payload["courseUnits"],
    }


def _parse_week_date_value(raw: Any) -> str | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=CAMPUS_TZ).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.isdigit():
            return _parse_week_date_value(int(s))
        try:
            return date.fromisoformat(s[:10].replace("/", "-")).isoformat()
        except ValueError:
            return None
    return None


def clean_entry_a_weeks(raw_weeks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project raw Entry A week rows into sorted clean week records."""
    weeks: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_weeks, start=1):
        if not isinstance(item, dict):
            continue
        start_s = _parse_week_date_value(
            item.get("startDay")
            if item.get("startDay") is not None
            else (item.get("startDateOfWeek") or item.get("startDate"))
        )
        end_s = _parse_week_date_value(
            item.get("endDay")
            if item.get("endDay") is not None
            else (item.get("endDateOfWeek") or item.get("endDate"))
        )
        w_num_raw = item.get("weekOfSemester")
        if w_num_raw is None:
            w_num_raw = item.get("week")
        if w_num_raw is None:
            w_num_raw = idx
        if not start_s or not end_s or isinstance(w_num_raw, bool):
            continue
        try:
            w_num = int(str(w_num_raw))
        except (ValueError, TypeError):
            continue
        raw_sem = item.get("semesterName")
        sem_name = raw_sem.strip() if isinstance(raw_sem, str) and raw_sem.strip() else None
        entry: dict[str, Any] = {"week_of_semester": w_num, "start_date": start_s, "end_date": end_s}
        if sem_name is not None:
            entry["semester_name"] = sem_name
        weeks.append(entry)

    weeks.sort(key=lambda w: w["start_date"])
    return weeks


def decode_entry_a_row(campus_key: str, row: dict[str, Any]) -> CleanEntryARow | None:
    """Decode one raw Entry A row (`{classroomName, isIdle, unitList}`) with strict evidence boundaries."""
    raw_name = row.get("classroomName")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    parsed = parse_room_name(campus_key, raw_name)
    unit_list = row.get("unitList")
    is_idle = row.get("isIdle")

    if isinstance(unit_list, list) and (isinstance(is_idle, bool) or len(unit_list) > 0):
        parsed_units: list[int] = []
        bad_item = False
        for u in unit_list:
            try:
                u_int = int(str(u))
                if 1 <= u_int <= 13:
                    parsed_units.append(u_int)
            except (ValueError, TypeError):
                bad_item = True
        if bad_item and not parsed_units:
            status = "unknown"
            free_units: frozenset[int] = frozenset()
        elif len(parsed_units) == 0 and is_idle is False:
            status = "occupied"
            free_units = frozenset()
        elif len(parsed_units) == 0:
            status = "unknown"
            free_units = frozenset()
        else:
            status = "ok"
            free_units = frozenset(parsed_units)
    else:
        status = "unknown"
        free_units = frozenset()

    return CleanEntryARow(
        raw_name=parsed.raw_name,
        join_key=parsed.join_key,
        status=status,
        free_units=free_units,
    )


def clean_entry_a_day_rows(campus_key: str, raw_rows: Sequence[dict[str, Any]]) -> list[CleanEntryARow]:
    out: list[CleanEntryARow] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        decoded = decode_entry_a_row(campus_key, row)
        if decoded is not None:
            out.append(decoded)
    return out


def get_meta_building_names(meta: dict[str, Any] | None, campus_key: str) -> list[str]:
    """Read physical building names from raw meta.json with built-in fallback."""
    if isinstance(meta, dict):
        c_meta = (meta.get("campuses") or {}).get(campus_key)
        if isinstance(c_meta, dict) and isinstance(c_meta.get("buildings"), list) and c_meta["buildings"]:
            return [str(b) for b in c_meta["buildings"] if isinstance(b, str) and b.strip()]
    return default_campus_building_names(campus_key)


def get_meta_jwxt_building_ids(meta: dict[str, Any] | None, campus_key: str) -> dict[str, int]:
    """Read jwxt building ID map from raw meta.json with built-in fallback (zero room-archive parsing)."""
    jwxt_ids: dict[str, int] = {b["name"]: int(b["jwxt_id"]) for b in BUILTIN_BUILDINGS.get(campus_key, [])}
    if isinstance(meta, dict):
        c_meta = (meta.get("campuses") or {}).get(campus_key)
        if isinstance(c_meta, dict) and isinstance(c_meta.get("jwxt_building_ids"), dict):
            for k, v in c_meta["jwxt_building_ids"].items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                    jwxt_ids[k] = v
    return jwxt_ids


def get_meta_schedule_raw(meta: dict[str, Any] | None, campus_key: str) -> dict[str, Any]:
    """Read verified raw schedule from meta.json, falling back cleanly to live BUILTIN_SCHEDULES."""
    if isinstance(meta, dict):
        c_meta = (meta.get("campuses") or {}).get(campus_key)
        if isinstance(c_meta, dict) and c_meta.get("schedule_verified") is True:
            sched = c_meta.get("schedule")
            if isinstance(sched, dict) and sched.get("courseUnits"):
                return sched
    return BUILTIN_SCHEDULES[campus_key]


def clean_meta_campus(meta: dict[str, Any] | None, campus_key: str) -> CleanCampusMeta:
    """Project raw `meta.json` for one campus into clean in-memory indexes."""
    c_meta = (meta.get("campuses") or {}).get(campus_key) if isinstance(meta, dict) else None
    has_campus = isinstance(c_meta, dict)

    buildings = get_meta_building_names(meta, campus_key)
    jwxt_ids = get_meta_jwxt_building_ids(meta, campus_key)

    raw_weeks = c_meta.get("weeks") if has_campus and isinstance(c_meta.get("weeks"), list) else []
    weeks = clean_entry_a_weeks(raw_weeks)
    sched_verified = bool(c_meta.get("schedule_verified") is True) if has_campus else False
    perm_denied = bool(c_meta.get("jwxt_permission_denied") is True) if has_campus else False
    schedule_raw = get_meta_schedule_raw(meta, campus_key)

    archive_by_building: dict[str, list[CleanArchiveRoom]] = {}
    archive_by_join_key: dict[str, list[CleanArchiveRoom]] = {}
    size_hints: dict[str, int] = {b: 20 for b in buildings}

    raw_rooms_by_bldg = c_meta.get("rooms_by_building") if has_campus and isinstance(c_meta.get("rooms_by_building"), dict) else {}
    for bldg, rlist in raw_rooms_by_bldg.items():
        if not isinstance(bldg, str) or not isinstance(rlist, list):
            continue
        size_hints[bldg] = max(1, len(rlist))
        cleaned_list: list[CleanArchiveRoom] = []
        for r in rlist:
            if not isinstance(r, dict):
                continue
            raw_name = str(r.get("nameZh") or "").strip()
            if not raw_name:
                continue
            parsed = parse_room_name(campus_key, raw_name)
            seats_val = r.get("seatsForLesson")
            seats = int(seats_val) if isinstance(seats_val, int) and not isinstance(seats_val, bool) else None
            enabled_val = r.get("enabled") if isinstance(r.get("enabled"), bool) else None
            virtual_val = r.get("virtual") if isinstance(r.get("virtual"), bool) else None
            is_active = (enabled_val is not False) and (virtual_val is not True)
            rid = r.get("id")
            active_ids = (
                frozenset({rid})
                if (is_active and isinstance(rid, int) and not isinstance(rid, bool))
                else frozenset()
            )
            entry = CleanArchiveRoom(
                raw_name=parsed.raw_name,
                join_key=parsed.join_key,
                canonical_name=parsed.canonical_name,
                building=bldg,
                seats_for_lesson=seats,
                enabled=enabled_val,
                virtual=virtual_val,
                experiment=r.get("experiment") if isinstance(r.get("experiment"), bool) else None,
                active_ids=active_ids,
                active_source_count=1 if is_active else 0,
            )
            cleaned_list.append(entry)
        merged_list = _merge_duplicate_archive_rows(cleaned_list)
        archive_by_building[bldg] = merged_list
        for entry in merged_list:
            archive_by_join_key.setdefault(entry.join_key, []).append(entry)

    return CleanCampusMeta(
        campus_key=campus_key,
        buildings=buildings,
        jwxt_building_ids=jwxt_ids,
        building_size_hints=size_hints,
        weeks=weeks,
        schedule_raw=schedule_raw,
        schedule_verified=sched_verified,
        jwxt_permission_denied=perm_denied,
        metadata_degraded=not sched_verified,
        archive_by_building=archive_by_building,
        archive_by_join_key=archive_by_join_key,
    )


def _merge_duplicate_entry_a_rows(items: Sequence[CleanEntryARow]) -> list[CleanEntryARow]:
    """Intersect duplicate Entry A rows with the same `raw_name` so ghost records never mask active classes."""
    grouped: dict[str, list[CleanEntryARow]] = {}
    for item in items:
        grouped.setdefault(item.raw_name, []).append(item)

    merged: list[CleanEntryARow] = []
    for group in grouped.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        first = group[0]
        if any(r.status == "unknown" for r in group):
            merged.append(
                CleanEntryARow(
                    raw_name=first.raw_name,
                    join_key=first.join_key,
                    status="unknown",
                    free_units=frozenset(),
                )
            )
            continue
        intersected = frozenset.intersection(*(r.free_units for r in group))
        merged.append(
            CleanEntryARow(
                raw_name=first.raw_name,
                join_key=first.join_key,
                status="ok" if intersected else "occupied",
                free_units=intersected,
            )
        )
    return merged


def _merge_duplicate_archive_rows(items: Sequence[CleanArchiveRoom]) -> list[CleanArchiveRoom]:
    """Conservatively merge duplicate Entry B rows sharing an identical `raw_name` (e.g. `教西B1-503`)."""
    grouped: dict[str, list[CleanArchiveRoom]] = {}
    for item in items:
        grouped.setdefault(item.raw_name, []).append(item)

    merged: list[CleanArchiveRoom] = []
    for group in grouped.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        first = group[0]
        seat_vals = [r.seats_for_lesson for r in group if r.seats_for_lesson is not None]
        seats = min(seat_vals) if seat_vals else None

        exp_vals = [r.experiment for r in group if r.experiment is not None]
        experiment = True if any(exp_vals) else (False if exp_vals else None)

        en_vals = [r.enabled for r in group if r.enabled is not None]
        enabled = True if any(en_vals) else (False if en_vals else None)

        virt_vals = [r.virtual for r in group if r.virtual is not None]
        virtual = False if any(v is False for v in virt_vals) else (True if virt_vals else None)

        merged_active_ids: frozenset[int] = frozenset().union(*(r.active_ids for r in group))
        merged_active_count = sum(r.active_source_count for r in group)

        merged.append(
            CleanArchiveRoom(
                raw_name=first.raw_name,
                join_key=first.join_key,
                canonical_name=first.canonical_name,
                building=first.building,
                seats_for_lesson=seats,
                enabled=enabled,
                virtual=virtual,
                experiment=experiment,
                active_ids=merged_active_ids,
                active_source_count=merged_active_count,
            )
        )
    return merged


def _pair_building_rows(
    b_rows: Sequence[CleanArchiveRoom],
    a_rows: Sequence[CleanEntryARow],
) -> list[tuple[str, CleanArchiveRoom | None, CleanEntryARow | None]]:
    """Pair Entry B archive rows with Entry A day rows by `join_key`, never silently losing collisions."""
    b_by_jk: dict[str, list[CleanArchiveRoom]] = {}
    for b in b_rows:
        b_by_jk.setdefault(b.join_key, []).append(b)
    a_by_jk: dict[str, list[CleanEntryARow]] = {}
    for a in a_rows:
        a_by_jk.setdefault(a.join_key, []).append(a)

    paired: list[tuple[str, CleanArchiveRoom | None, CleanEntryARow | None]] = []
    for jk in sorted(set(b_by_jk) | set(a_by_jk)):
        bl = _merge_duplicate_archive_rows(b_by_jk.get(jk, ()))
        al = _merge_duplicate_entry_a_rows(a_by_jk.get(jk, ()))
        if len(bl) <= 1 and len(al) <= 1:
            paired.append((jk, bl[0] if bl else None, al[0] if al else None))
            continue

        b_map = {b.raw_name: b for b in bl}
        a_map = {a.raw_name: a for a in al}
        for rn in sorted(set(b_map) | set(a_map)):
            paired.append((f"{jk}#{rn}", b_map.get(rn), a_map.get(rn)))
    return paired


def fuse_room_records(
    campus_key: str,
    covered_buildings: Sequence[str],
    raw_day_rows_by_bldg: dict[str, list[dict[str, Any]]],
    building_freshness: dict[str, dict[str, Any]],
    clean_campus: CleanCampusMeta,
) -> tuple[list[RoomRecord], list[str]]:
    """Symmetrically fuse cleaned Entry A day rows with Entry B static archive into RoomRecords."""
    warnings: list[str] = []
    records: list[RoomRecord] = []
    missing_row_count = 0

    for bldg in covered_buildings:
        a_rows = clean_entry_a_day_rows(campus_key, raw_day_rows_by_bldg.get(bldg, ()))
        b_rows = clean_campus.archive_by_building.get(bldg, ())
        fresh_info = building_freshness[bldg]
        stale = bool(fresh_info.get("stale", False))
        fetched_at = str(fresh_info.get("fetched_at") or "")

        for eff_key, b_item, a_item in _pair_building_rows(b_rows, a_rows):
            if a_item is None:
                assert b_item is not None
                if b_item.enabled is False or b_item.virtual is True:
                    continue
                missing_row_count += 1
                status = "unknown"
                free_units: set[int] = set()
            else:
                status = a_item.status
                free_units = set(a_item.free_units)

            raw_names = [
                b_item.raw_name if b_item is not None else None,
                a_item.raw_name if a_item is not None else None,
            ]
            ident = resolve_symmetric_room_identity(
                campus_key,
                bldg,
                raw_names,
                experiment=b_item.experiment if b_item is not None else None,
            )

            records.append(
                RoomRecord(
                    room_key=eff_key,
                    display_name=ident.canonical_name,
                    building=bldg,
                    floor=ident.floor,
                    seats_for_lesson=b_item.seats_for_lesson if b_item is not None else None,
                    enabled=b_item.enabled if b_item is not None else None,
                    virtual=b_item.virtual if b_item is not None else None,
                    non_study=ident.non_study,
                    non_study_reason=ident.non_study_reason,
                    tags=ident.tags,
                    status=status,
                    free_units=free_units,
                    stale=stale,
                    data_fetched_at=fetched_at,
                    metadata_degraded=clean_campus.metadata_degraded if b_item is not None else True,
                    zone=ident.zone,
                    wing_prio=ident.wing_prio,
                    wing=ident.wing,
                )
            )

    if missing_row_count > 0:
        warnings.append(f"有 {missing_row_count} 间已知教室当日未出现在入口 A 返回列表中，已保守标记为 unknown（未误判为占用）。")
    return records, warnings


def clean_entry_b_fallback_rooms(
    campus_key: str,
    target_buildings: Sequence[str],
    free_list_payload: Any,
    clean_campus: CleanCampusMeta,
    *,
    fetched_at: str,
) -> list[RoomRecord]:
    """Validate & project Entry B `/student/ws/room-borrow/free-list` into clean RoomRecords."""
    if not isinstance(free_list_payload, dict) or not isinstance(free_list_payload.get("roomList"), list):
        raise UpstreamError(
            "入口 B 单切片兜底接口响应结构与预期不符。",
            stage="schema_parse",
            endpoint_template="jwxt:free-list",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:free-list", ["roomList"], free_list_payload),
        )

    target_set = set(target_buildings)
    grouped: dict[tuple[str, str], tuple[CleanArchiveRoom | None, list[dict[str, Any]], str]] = {}

    for item in free_list_payload["roomList"]:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("nameZh") or "").strip()
        if not raw_name:
            continue
        b_obj = item.get("building") if isinstance(item.get("building"), dict) else {}
        b_name = str(b_obj.get("nameZh") or "").strip()
        if b_name and b_name not in target_set:
            continue

        parsed = parse_room_name(campus_key, raw_name)
        cands = clean_campus.archive_by_join_key.get(parsed.join_key, ())
        arch = next((c for c in cands if c.raw_name == raw_name and (not b_name or c.building == b_name)), None)
        if arch is None:
            arch = next((c for c in cands if not b_name or c.building == b_name), None)
        if arch is None and cands:
            arch = cands[0]

        eff_building = b_name or (arch.building if arch is not None else "")
        if not eff_building or eff_building not in target_set:
            continue

        gkey = (eff_building, raw_name)
        if gkey not in grouped:
            grouped[gkey] = (arch, [item], parsed.join_key)
        else:
            grouped[gkey][1].append(item)

    records: list[RoomRecord] = []
    for (eff_building, raw_name), (arch, group_items, join_key) in grouped.items():
        # Mirror Entry A intersection: rooms with duplicate upstream DB rows are free only if all active rows appear.
        if arch is not None and arch.active_source_count > 1:
            returned_ids = {
                it["id"]
                for it in group_items
                if isinstance(it.get("id"), int) and not isinstance(it.get("id"), bool)
            }
            if len(arch.active_ids) == arch.active_source_count and returned_ids:
                if not arch.active_ids.issubset(returned_ids):
                    continue
            elif len(group_items) < arch.active_source_count:
                continue

        enabled = arch.enabled if arch is not None else None
        virt_vals = [it["virtual"] for it in group_items if isinstance(it.get("virtual"), bool)]
        virtual = (
            (False if any(v is False for v in virt_vals) else True)
            if virt_vals
            else (arch.virtual if arch is not None else None)
        )
        experiment = arch.experiment if arch is not None else None
        seat_vals = [
            int(it["seatsForLesson"])
            for it in group_items
            if isinstance(it.get("seatsForLesson"), int) and not isinstance(it.get("seatsForLesson"), bool)
        ]
        seats = min(seat_vals) if seat_vals else (arch.seats_for_lesson if arch is not None else None)

        ident = resolve_symmetric_room_identity(
            campus_key,
            eff_building,
            [raw_name, arch.raw_name if arch is not None else None],
            experiment=experiment,
        )
        records.append(
            RoomRecord(
                room_key=join_key,
                display_name=ident.canonical_name,
                building=eff_building,
                floor=ident.floor,
                seats_for_lesson=seats,
                enabled=enabled,
                virtual=virtual,
                non_study=ident.non_study,
                non_study_reason=ident.non_study_reason,
                tags=ident.tags,
                status="ok",
                free_units=set(),
                stale=False,
                data_fetched_at=fetched_at,
                metadata_degraded=clean_campus.metadata_degraded if arch is not None else True,
                zone=ident.zone,
                wing_prio=ident.wing_prio,
                wing=ident.wing,
            )
        )
    return records
