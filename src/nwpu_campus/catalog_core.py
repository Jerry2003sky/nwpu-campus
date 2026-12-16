"""Pure school-wide catalog parsing, room occupancy clue lookup, and course search projection (zero I/O)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from typing import Any

from nwpu_campus.campus import (
    BUILTIN_SCHEDULES,
    CAMPUS_DISPLAY,
    UnitSlot,
    infer_campus_key,
    parse_hhmm,
    parse_room_name,
    resolve_effective_schedule,
)
from nwpu_campus.courses_core import (
    ONLINE_KEYWORDS,
    RAW_JWXT_SEMESTER_KEYS,
    first_text,
    infer_building_from_room,
    parse_date_str,
    parse_teachers,
    resolve_unit_times,
    semester_week1_monday,
    extract_raw_jwxt_semesters,
)
from nwpu_campus.errors import InvalidArgsError, UpstreamError, build_schema_diff


_CN_UNIT_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
    "十三": 13,
}

_WEEKDAY_MAP: dict[str, int] = {
    "周一": 1,
    "星期一": 1,
    "周二": 2,
    "星期二": 2,
    "周三": 3,
    "星期三": 3,
    "周四": 4,
    "星期四": 4,
    "周五": 5,
    "星期五": 5,
    "周六": 6,
    "星期六": 6,
    "周日": 7,
    "周天": 7,
    "星期日": 7,
    "星期天": 7,
}

_WEEK_TOKEN_RE = re.compile(r"^(\d{1,2})(?:\s*[~～\-]\s*(\d{1,2}))?(?:\s*[\(（]?(单|双)[\)）]?)?$")
_UNIT_TOKEN_RE = re.compile(r"^第(十三|十二|十一|[一二三四五六七八九十]|\d{1,2})节$")
_NOISE_SEGMENT_RE = re.compile(r"^#\d+$")
_SCHED_SEGMENT_RE = re.compile(
    r"^(?P<weeks>[0-9,~～、\-\(\)（）单双\s]+?)\s*周\s+"
    r"(?P<weekday>(?:周|星期)[一二三四五六日天])\s+"
    r"(?:"
    r"(?P<start_unit>第(?:十三|十二|十一|[一二三四五六七八九十]|\d{1,2})节)(?:（[^）]*）|\([^)]*\))?"
    r"(?:\s*[~～\-]\s*(?P<end_unit>第(?:十三|十二|十一|[一二三四五六七八九十]|\d{1,2})节)(?:（[^）]*）|\([^)]*\))?)?"
    r"|"
    r"(?P<start_clock>\d{1,2}:\d{2})\s*[~～\-]\s*(?P<end_clock>\d{1,2}:\d{2})"
    r")"
    r"(?:\s+(?P<location>.+))?$"
)
_LEADING_CAMPUS_TOKEN_RE = re.compile(r"^(长安校区|友谊校区|长安|友谊)\s+(.+)$")
_OTHER_CAMPUS_PREFIX_RE = re.compile(r"^(?:太仓|太仓校区|太仓智汇港)")

CATALOG_NOT_INDEXED_NOTE = "当前学期该楼栋未建开课索引，无法反查占用事由。"
CATALOG_NO_MATCH_NOTE = "已索引的学期开课快照中未命中对应排课，可能为调停课、临时借用、索引过时或个别排课文本未解析。"


def _parse_catalog_teachers(row: dict[str, Any]) -> list[str]:
    """Extract clean teacher names without employee IDs (never reads `teacherAssignmentStr`)."""
    names: list[str] = []
    assign_list = row.get("teacherAssignmentList")
    if isinstance(assign_list, list):
        for item in assign_list:
            if not isinstance(item, dict):
                continue
            person = item.get("person")
            if isinstance(person, dict):
                nm = first_text(person, "nameZh", "name")
                if nm:
                    names.append(nm)
                    continue
            nm = first_text(item, "nameZh", "name", "teacherName")
            if nm:
                names.append(nm)
    if names:
        return list(dict.fromkeys(names))
    return parse_teachers(row.get("teacherAssignmentString"))


def _nested_name(val: Any) -> str | None:
    if isinstance(val, dict):
        txt = first_text(val, "nameZh", "name")
        return txt or None
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _parse_opt_number(val: Any) -> int | float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else val
    if isinstance(val, str) and val.strip():
        try:
            f = float(val.strip())
            return int(f) if f.is_integer() else f
        except ValueError:
            return None
    return None


def extract_raw_lesson_search_page(
    payload: Any,
    *,
    include_extended_meta: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, Any] | None]:
    """Validate one `lesson-search` page and return `(raw_rows, page_info, raw_semester_meta)`."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not isinstance(payload.get("_page_"), dict):
        raise UpstreamError(
            "教务全校开课查询接口缺少 data 或 _page_ 字段，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:lesson-search/search/{identify}",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["data", "_page_"], payload),
        )

    pg = payload["_page_"]

    def _parse_nonneg_int(val: Any) -> int | None:
        if isinstance(val, bool) or val is None:
            return None
        if isinstance(val, int):
            return val if val >= 0 else None
        if isinstance(val, str):
            s = val.strip()
            if s.isdigit():
                return int(s)
        return None

    current_page = _parse_nonneg_int(pg.get("currentPage"))
    total_rows = _parse_nonneg_int(pg.get("totalRows"))
    if current_page is None or current_page < 1 or total_rows is None:
        raise UpstreamError(
            "教务全校开课查询接口 _page_ 缺少合法的 currentPage 或 totalRows 字段，无法确认分页完整性。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:lesson-search/search/{identify}",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["currentPage", "totalRows"], pg),
        )

    rows_per_page = _parse_nonneg_int(pg.get("rowsPerPage"))
    raw_total_pages = _parse_nonneg_int(pg.get("totalPages"))
    if raw_total_pages is not None:
        if total_rows > 0 and raw_total_pages == 0:
            raise UpstreamError(
                "教务全校开课查询接口 _page_.totalPages 为 0 但 totalRows 大于 0，分页元数据矛盾。",
                hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
                stage="schema_parse",
                endpoint_template="jwxt:lesson-search/search/{identify}",
                http_status=200,
                schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["totalPages", "totalRows"], pg),
            )
        total_pages = raw_total_pages
    elif total_rows == 0:
        total_pages = 0
    elif rows_per_page is not None and rows_per_page > 0:
        total_pages = (total_rows + rows_per_page - 1) // rows_per_page
    else:
        raise UpstreamError(
            "教务全校开课查询接口 _page_ 缺少可用的 totalPages / rowsPerPage，无法计算分页总数。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:lesson-search/search/{identify}",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:lesson-search/search/{identify}", ["totalPages", "rowsPerPage"], pg),
        )

    page_info = {
        "current_page": current_page,
        "rows_per_page": rows_per_page or 0,
        "total_rows": total_rows,
        "total_pages": total_pages,
    }

    raw_rows: list[dict[str, Any]] = []
    semester_meta: dict[str, Any] | None = None

    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        if semester_meta is None and isinstance(item.get("semester"), dict):
            extracted = extract_raw_jwxt_semesters([item["semester"]])
            if extracted:
                semester_meta = extracted[0]

        course_obj = item.get("course") if isinstance(item.get("course"), dict) else {}
        course_name = first_text(course_obj, "nameZh", "name") or first_text(item, "nameZh")
        course_code = first_text(course_obj, "code")
        lesson_code = first_text(item, "code")
        teachers = _parse_catalog_teachers(item)

        sched_obj = item.get("scheduleText") if isinstance(item.get("scheduleText"), dict) else {}
        dtp_obj = sched_obj.get("dateTimePlaceText") if isinstance(sched_obj.get("dateTimePlaceText"), dict) else {}
        dtp_text = first_text(dtp_obj, "textZh", "text")

        rec: dict[str, Any] = {
            "courseName": course_name,
            "teachers": teachers,
            "dateTimePlaceText": dtp_text or None,
        }
        if lesson_code:
            rec["code"] = lesson_code
        if course_code:
            rec["courseCode"] = course_code
        if include_extended_meta:
            campus_name = _nested_name(item.get("campus"))
            open_dept = _nested_name(item.get("openDepartment")) or _nested_name(course_obj.get("defaultOpenDepart"))
            course_type = _nested_name(item.get("courseType")) or _nested_name(course_obj.get("courseType"))
            credits = _parse_opt_number(course_obj.get("credits"))
            if credits is None:
                credits = _parse_opt_number(item.get("credits"))
            req_period = item.get("requiredPeriodInfo") if isinstance(item.get("requiredPeriodInfo"), dict) else {}
            course_period = course_obj.get("periodInfo") if isinstance(course_obj.get("periodInfo"), dict) else {}
            total_hours = _parse_opt_number(req_period.get("total"))
            if total_hours is None:
                total_hours = _parse_opt_number(course_period.get("total"))
            exam_mode = _nested_name(item.get("examMode")) or _nested_name(course_obj.get("defaultExamMode"))
            teach_lang = _nested_name(item.get("teachLang")) or _nested_name(course_obj.get("teachLang"))
            if campus_name:
                rec["campus"] = campus_name
            if open_dept:
                rec["openDepartment"] = open_dept
            if course_type:
                rec["courseType"] = course_type
            if credits is not None:
                rec["credits"] = credits
            if total_hours is not None:
                rec["totalHours"] = total_hours
            if exam_mode:
                rec["examMode"] = exam_mode
            if teach_lang:
                rec["teachLang"] = teach_lang
        raw_rows.append(rec)

    return raw_rows, page_info, semester_meta


def _parse_weeks_expr(expr: str) -> set[int] | None:
    tokens = [t.strip() for t in re.split(r"[,，、]+", expr.strip()) if t.strip()]
    if not tokens:
        return None
    weeks: set[int] = set()
    for tok in tokens:
        m = _WEEK_TOKEN_RE.match(tok)
        if not m:
            return None
        start_w = int(m.group(1))
        end_w = int(m.group(2)) if m.group(2) is not None else start_w
        parity = m.group(3)
        if not (1 <= start_w <= end_w <= 30):
            return None
        for w in range(start_w, end_w + 1):
            if parity == "单" and w % 2 == 0:
                continue
            if parity == "双" and w % 2 == 1:
                continue
            weeks.add(w)
    return weeks if weeks else None


def _parse_unit_token(token: str) -> int | None:
    m = _UNIT_TOKEN_RE.match(token.strip())
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        val = int(raw)
        return val if 1 <= val <= 13 else None
    return _CN_UNIT_MAP.get(raw)


def _parse_clock_token(token: str) -> tuple[str, int] | None:
    try:
        mins = parse_hhmm(token)
    except InvalidArgsError:
        return None
    return f"{mins // 60:02d}:{mins % 60:02d}", mins


def _map_clock_range_to_units(
    start_clock: str,
    end_clock: str,
    schedule: Sequence[UnitSlot],
) -> tuple[int, int] | None:
    """Map clock range to overlapping units by positive-length overlap against query-day schedule."""
    sc = _parse_clock_token(start_clock)
    ec = _parse_clock_token(end_clock)
    if sc is None or ec is None or ec[1] <= sc[1]:
        return None
    s_min, e_min = sc[1], ec[1]
    overlapping = [slot.unit for slot in schedule if max(s_min, slot.start_min) < min(e_min, slot.end_min)]
    if not overlapping:
        return None
    return overlapping[0], overlapping[-1]


def parse_schedule_text(
    text: str | None,
    *,
    default_campus: str | None = None,
    include_all_locations: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse raw `scheduleText.dateTimePlaceText.textZh` into clean schedule segments with `room_join_key`."""
    if not isinstance(text, str) or not text.strip():
        return [], False

    raw_parts = [p.strip() for p in re.split(r"[;；]\s*\n?", text) if p.strip()]
    if not raw_parts:
        return [], False

    parsed_segments: list[dict[str, Any]] = []
    recognized_schedule_count = 0
    has_unknown = False

    for part in raw_parts:
        if _NOISE_SEGMENT_RE.match(part):
            continue
        m = _SCHED_SEGMENT_RE.match(part)
        if not m:
            has_unknown = True
            continue
        weeks = _parse_weeks_expr(m.group("weeks"))
        weekday = _WEEKDAY_MAP.get(m.group("weekday"))
        if not weeks or weekday is None:
            has_unknown = True
            continue

        start_u: int | None = None
        end_u: int | None = None
        start_clock: str | None = None
        end_clock: str | None = None
        if m.group("start_unit") is not None:
            start_u = _parse_unit_token(m.group("start_unit"))
            end_u = _parse_unit_token(m.group("end_unit")) if m.group("end_unit") else start_u
            if start_u is None or end_u is None or end_u < start_u:
                has_unknown = True
                continue
        else:
            sc = _parse_clock_token(m.group("start_clock") or "")
            ec = _parse_clock_token(m.group("end_clock") or "")
            if sc is None or ec is None or ec[1] <= sc[1]:
                has_unknown = True
                continue
            start_clock, end_clock = sc[0], ec[0]

        loc = (m.group("location") or "").strip()
        is_online = bool(loc and any(kw in loc for kw in ONLINE_KEYWORDS))
        is_other_campus = bool(loc and _OTHER_CAMPUS_PREFIX_RE.match(loc))
        if not loc or is_other_campus or is_online:
            recognized_schedule_count += 1
            if include_all_locations:
                parsed_segments.append(
                    {
                        "weeks": weeks,
                        "weekday": weekday,
                        "start_unit": start_u,
                        "end_unit": end_u,
                        "start_clock": start_clock,
                        "end_clock": end_clock,
                        "campus_key": None,
                        "building": None,
                        "zone": None,
                        "room": None,
                        "location": loc or None,
                        "room_join_key": None,
                        "is_online": is_online,
                    }
                )
            continue

        campus_raw = ""
        room_raw = loc
        cm = _LEADING_CAMPUS_TOKEN_RE.match(loc)
        if cm:
            campus_raw = cm.group(1)
            room_raw = cm.group(2).strip()
        campus_key = infer_campus_key(campus_raw) or infer_campus_key(room_raw) or default_campus
        if not room_raw or campus_key is None:
            if include_all_locations and loc:
                recognized_schedule_count += 1
                parsed_segments.append(
                    {
                        "weeks": weeks,
                        "weekday": weekday,
                        "start_unit": start_u,
                        "end_unit": end_u,
                        "start_clock": start_clock,
                        "end_clock": end_clock,
                        "campus_key": campus_key,
                        "building": None,
                        "zone": None,
                        "room": None,
                        "location": room_raw or loc,
                        "room_join_key": None,
                        "is_online": False,
                    }
                )
                continue
            has_unknown = True
            continue

        parsed_room = parse_room_name(campus_key, room_raw)
        recognized_schedule_count += 1
        seg: dict[str, Any] = {
            "weeks": weeks,
            "weekday": weekday,
            "start_unit": start_u,
            "end_unit": end_u,
            "start_clock": start_clock,
            "end_clock": end_clock,
            "campus_key": campus_key,
            "room": parsed_room.canonical_name,
            "room_join_key": parsed_room.join_key,
        }
        if include_all_locations:
            inferred_bldg = infer_building_from_room(campus_key, parsed_room.canonical_name) or infer_building_from_room(
                campus_key, room_raw
            )
            seg["building"] = inferred_bldg
            seg["zone"] = parsed_room.zone
            seg["location"] = parsed_room.canonical_name if inferred_bldg else room_raw
            seg["room_join_key"] = parsed_room.join_key if inferred_bldg else None
            seg["is_online"] = False
        parsed_segments.append(seg)

    return parsed_segments, (not has_unknown and recognized_schedule_count > 0)


def summarize_catalog_building_rows(
    rows: Sequence[dict[str, Any]],
    *,
    default_campus: str | None = None,
) -> tuple[int, int]:
    """Compute `(parsed_rows, unparsed_rows)` in memory from raw catalog rows."""
    parsed_rows = 0
    unparsed_rows = 0
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("courseName") or "").strip():
            unparsed_rows += 1
            continue
        _segs, ok = parse_schedule_text(row.get("dateTimePlaceText"), default_campus=default_campus)
        if ok:
            parsed_rows += 1
        else:
            unparsed_rows += 1
    return parsed_rows, unparsed_rows


def build_catalog_semester_meta(
    semester_id: int,
    *,
    row_semester: dict[str, Any] | None = None,
    dropdown_semesters: Sequence[dict[str, Any]] | None = None,
    fallback_semesters: Sequence[dict[str, Any]] | None = None,
    existing_semester: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble whitelisted raw semester metadata for a catalog semester bucket."""
    merged: dict[str, Any] = {"id": int(semester_id)}
    sources: list[dict[str, Any]] = []
    if isinstance(existing_semester, dict):
        sources.append(existing_semester)
    for sem_list in (fallback_semesters, dropdown_semesters):
        if sem_list:
            for item in sem_list:
                if isinstance(item, dict) and str(item.get("id") or "") == str(semester_id):
                    sources.append(item)
                    break
    if isinstance(row_semester, dict):
        sources.append(row_semester)

    for src in sources:
        for key in RAW_JWXT_SEMESTER_KEYS:
            if key == "id":
                continue
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                merged[key] = val.strip()
    return merged


def format_semester_summary(sem_meta: dict[str, Any] | None, *, semester_id: int | None = None) -> dict[str, Any]:
    """Project raw catalog semester dict into public CLI response shape."""
    src = sem_meta if isinstance(sem_meta, dict) else {}
    return {
        "id": src.get("id") if src.get("id") is not None else semester_id,
        "name": src.get("nameZh") or src.get("name") or None,
        "code": src.get("code") or None,
        "start_date": src.get("startDate") or src.get("start_date") or None,
        "end_date": src.get("endDate") or src.get("end_date") or None,
    }


def compute_jwxt_week_for_date(sem_meta: dict[str, Any] | None, target_date: date) -> int | None:
    """Compute jwxt 1-based week number only when target_date falls within `[monday_w1, endDate]`."""
    if not isinstance(sem_meta, dict):
        return None
    sd = parse_date_str(sem_meta.get("startDate") or sem_meta.get("start_date"))
    ed = parse_date_str(sem_meta.get("endDate") or sem_meta.get("end_date"))
    if sd is None or ed is None:
        return None
    monday_w1 = semester_week1_monday(sd)
    if target_date < monday_w1 or target_date > ed:
        return None
    return (target_date - monday_w1).days // 7 + 1


def _merged_catalog_semesters(
    catalog: dict[str, Any] | None,
    *,
    fallback_semesters: Sequence[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    merged_by_id: dict[str, dict[str, Any]] = {}
    if fallback_semesters:
        for sem in fallback_semesters:
            if not isinstance(sem, dict):
                continue
            sid = sem.get("id")
            if sid is None or isinstance(sid, bool):
                continue
            sid_str = str(sid).strip()
            if sid_str:
                merged_by_id[sid_str] = dict(sem)

    if isinstance(catalog, dict):
        for sem_id, sem_block in catalog.items():
            if not isinstance(sem_id, str) or not isinstance(sem_block, dict):
                continue
            sem_meta = sem_block.get("semester")
            if isinstance(sem_meta, dict):
                base = dict(merged_by_id.get(sem_id, {}))
                for k, v in sem_meta.items():
                    if v is not None and (not isinstance(v, str) or v.strip()):
                        base[k] = v
                merged_by_id[sem_id] = base
    return merged_by_id


def semester_covers_date(sem_meta: dict[str, Any] | None, target_date: date) -> bool:
    """Return True when `sem_meta` has valid dates and covers `target_date` under reverse-lookup week rules."""
    if not isinstance(sem_meta, dict):
        return False
    return compute_jwxt_week_for_date(sem_meta, target_date) is not None


def select_catalog_semester_candidate(
    catalog: dict[str, Any] | None,
    target_date: date,
    *,
    fallback_semesters: Sequence[dict[str, Any]] | None = None,
    allowed_semester_ids: set[str] | None = None,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Select `(sem_id_str, sem_meta, mode)` for catalog sync: `'covers_today'` first, else nearest `'upcoming'`."""
    merged_by_id = _merged_catalog_semesters(catalog, fallback_semesters=fallback_semesters)
    candidates = [
        (sid, meta)
        for sid, meta in merged_by_id.items()
        if allowed_semester_ids is None or sid in allowed_semester_ids
    ]

    for sid, meta in candidates:
        if compute_jwxt_week_for_date(meta, target_date) is not None:
            return sid, meta, "covers_today"

    upcoming: list[tuple[date, str, dict[str, Any]]] = []
    for sid, meta in candidates:
        sd = parse_date_str(meta.get("startDate") or meta.get("start_date"))
        ed = parse_date_str(meta.get("endDate") or meta.get("end_date"))
        if sd is None or ed is None:
            continue
        monday_w1 = semester_week1_monday(sd)
        if monday_w1 > target_date:
            upcoming.append((monday_w1, sid, meta))
    if upcoming:
        upcoming.sort(key=lambda t: t[0])
        _, sid, meta = upcoming[0]
        return sid, meta, "upcoming"

    return None, None, None


def find_catalog_semester_for_date(
    catalog: dict[str, Any],
    target_date: date,
    *,
    fallback_semesters: Sequence[dict[str, Any]] | None = None,
    allowed_semester_ids: set[str] | None = None,
) -> tuple[str | None, dict[str, Any] | None, int | None]:
    """Map `target_date` to `(semester_id_str, sem_meta, jwxt_week)` strictly without cross-semester fallback."""
    merged_by_id = _merged_catalog_semesters(catalog, fallback_semesters=fallback_semesters)
    for sem_id_str, sem_meta in merged_by_id.items():
        if allowed_semester_ids is not None and sem_id_str not in allowed_semester_ids:
            continue
        wk = compute_jwxt_week_for_date(sem_meta, target_date)
        if wk is not None:
            return sem_id_str, sem_meta, wk
    return None, None, None


def _format_course_clue(course_name: str, teachers: Sequence[str]) -> str:
    clean_teachers = [t for t in teachers if t]
    if clean_teachers:
        return f"《{course_name}》（{'、'.join(clean_teachers)}）"
    return f"《{course_name}》"


def _format_unit_range(start_unit: int, end_unit: int) -> str:
    return f"第{start_unit}节" if start_unit == end_unit else f"第{start_unit}–{end_unit}节"


def _build_occupied_span_output(
    occ: dict[str, Any],
    *,
    next_free: dict[str, Any] | None,
    last_unit_num: int,
    clue_status: str,
    reason: str | None,
    note: str | None,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble one occupied span dict with consistent end-of-day boundary notes."""
    occ_start = int(occ["start_unit"])
    occ_end = int(occ["end_unit"])
    span_obj: dict[str, Any] = {
        "start_unit": occ_start,
        "end_unit": occ_end,
        "start_time": occ["start_time"],
        "end_time": occ["end_time"],
        "occupied_until_label": f"{occ['end_time']} 已知占用段结束",
        "next_free_span": next_free,
        "clue_status": clue_status,
        "reason": reason,
        "note": note,
        "segments": segments,
    }
    if occ_end >= last_unit_num and next_free is None:
        occ_end_str = str(occ["end_time"])
        occ_end_parsed = _parse_clock_token(occ_end_str)
        max_course_end: tuple[int, str] | None = None
        if occ_end_parsed is not None:
            for seg_item in segments:
                for c_item in seg_item.get("courses") or []:
                    c_end = c_item.get("end_time")
                    c_parsed = _parse_clock_token(str(c_end)) if c_end else None
                    if c_parsed is not None and c_parsed[1] > occ_end_parsed[1]:
                        if max_course_end is None or c_parsed[1] > max_course_end[0]:
                            max_course_end = (c_parsed[1], c_parsed[0])
        if max_course_end is not None:
            span_obj["after_last_unit_note"] = (
                f"入口 A 空闲系统仅覆盖至当日末节（{occ_end_str}），排课索引显示课程排至 {max_course_end[1]}；"
                "末节之后能否自习及教学楼闭馆时间未知（请以所在楼宇物业规定为准）。"
            )
        else:
            span_obj["after_last_unit_note"] = (
                f"入口 A 空闲系统仅覆盖至当日末节（{occ_end_str}），之后无空闲系统记录，能否自习及教学楼闭馆时间未知（请以所在楼宇物业规定为准）。"
            )
    return span_obj


def resolve_room_occupancy_clues(
    catalog: dict[str, Any] | None,
    *,
    campus_key: str,
    building: str,
    room_join_key: str,
    target_date: date,
    raw_occupied_spans: Sequence[dict[str, Any]],
    free_spans: Sequence[dict[str, Any]],
    schedule: Sequence[UnitSlot],
    fallback_semesters: Sequence[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Enrich Entry A `occupied_spans` with 3-state school catalog clues and per-segment breakdown."""
    slot_map = {s.unit: s for s in schedule}
    last_unit_num = schedule[-1].unit if schedule else 13
    cat = catalog if isinstance(catalog, dict) else {}

    sem_id_str, sem_meta, jwxt_week = find_catalog_semester_for_date(
        cat,
        target_date,
        fallback_semesters=fallback_semesters,
    )
    sem_id_int: int | None = None
    if sem_id_str is not None:
        try:
            sem_id_int = int(sem_id_str)
        except ValueError:
            sem_id_int = None
    sem_name = (
        str(sem_meta.get("nameZh") or sem_meta.get("name") or "").strip() or None
        if isinstance(sem_meta, dict)
        else None
    )

    bldg_block: dict[str, Any] | None = None
    if sem_id_str is not None and jwxt_week is not None:
        sem_bucket = cat.get(sem_id_str)
        if isinstance(sem_bucket, dict):
            campus_bucket = sem_bucket.get(campus_key)
            if isinstance(campus_bucket, dict):
                cand_blk = campus_bucket.get(building)
                if isinstance(cand_blk, dict) and cand_blk.get("complete") is True:
                    bldg_block = cand_blk

    if bldg_block is None:
        occupied_out = [
            _build_occupied_span_output(
                occ,
                next_free=next((fs for fs in free_spans if fs["start_unit"] > occ["end_unit"]), None),
                last_unit_num=last_unit_num,
                clue_status="catalog_not_indexed",
                reason=None,
                note=CATALOG_NOT_INDEXED_NOTE,
                segments=[],
            )
            for occ in raw_occupied_spans
        ]
        return occupied_out, {
            "indexed": False,
            "semester_id": sem_id_int,
            "semester_name": sem_name,
            "jwxt_week": jwxt_week,
            "synced_at": None,
            "total_rows": None,
            "parsed_rows": None,
            "unparsed_rows": None,
        }

    assert jwxt_week is not None
    raw_rows = bldg_block.get("rows") if isinstance(bldg_block.get("rows"), list) else []
    weekday = target_date.isoweekday()
    parsed_rows = 0
    unparsed_rows = 0

    matched_occurrences: list[dict[str, Any]] = []
    seen_occ_keys: set[tuple[Any, ...]] = set()
    for row in raw_rows:
        if not isinstance(row, dict):
            unparsed_rows += 1
            continue
        course_name = str(row.get("courseName") or "").strip()
        if not course_name:
            unparsed_rows += 1
            continue
        segs, ok = parse_schedule_text(row.get("dateTimePlaceText"), default_campus=campus_key)
        if ok:
            parsed_rows += 1
        else:
            unparsed_rows += 1
        teachers = [str(t).strip() for t in (row.get("teachers") or []) if isinstance(t, str) and t.strip()]
        course_code = str(row.get("courseCode") or "").strip() or None
        lesson_code = str(row.get("code") or "").strip() or None
        for seg in segs:
            if (
                seg["room_join_key"] == room_join_key
                and seg["weekday"] == weekday
                and jwxt_week in seg["weeks"]
            ):
                if seg["start_unit"] is not None and seg["end_unit"] is not None:
                    s_u = int(seg["start_unit"])
                    e_u = int(seg["end_unit"])
                    s_time, e_time = resolve_unit_times(s_u, e_u, schedule)
                else:
                    mapped = _map_clock_range_to_units(str(seg["start_clock"]), str(seg["end_clock"]), schedule)
                    if mapped is None:
                        continue
                    s_u, e_u = mapped
                    s_time, e_time = str(seg["start_clock"]), str(seg["end_clock"])
                dedup_key = (course_name, tuple(teachers), s_u, e_u, s_time, e_time, course_code, lesson_code)
                if dedup_key in seen_occ_keys:
                    continue
                seen_occ_keys.add(dedup_key)
                matched_occurrences.append(
                    {
                        "course_name": course_name,
                        "course_code": course_code,
                        "lesson_code": lesson_code,
                        "teachers": teachers,
                        "start_unit": s_u,
                        "end_unit": e_u,
                        "start_time": s_time,
                        "end_time": e_time,
                    }
                )

    matched_occurrences.sort(
        key=lambda c: (c["start_unit"], c["end_unit"], c["course_name"], c["lesson_code"] or "")
    )

    occupied_out = []
    for occ in raw_occupied_spans:
        occ_start = int(occ["start_unit"])
        occ_end = int(occ["end_unit"])
        next_free = next((fs for fs in free_spans if fs["start_unit"] > occ_end), None)

        # Partition [occ_start..occ_end] by identical sets of overlapping course occurrences.
        segments: list[dict[str, Any]] = []
        seg_start = occ_start
        prev_ids: tuple[int, ...] | None = None
        for u in range(occ_start, occ_end + 1):
            cur_ids = tuple(
                idx
                for idx, c in enumerate(matched_occurrences)
                if c["start_unit"] <= u <= c["end_unit"]
            )
            if prev_ids is None:
                prev_ids = cur_ids
                seg_start = u
            elif cur_ids != prev_ids:
                segments.append(_build_clue_segment(seg_start, u - 1, prev_ids, matched_occurrences, slot_map))
                seg_start = u
                prev_ids = cur_ids
        if prev_ids is not None:
            segments.append(_build_clue_segment(seg_start, occ_end, prev_ids, matched_occurrences, slot_map))

        matched_segs = [s for s in segments if s["clue_status"] == "scheduled_course"]
        unmatched_segs = [s for s in segments if s["clue_status"] == "catalog_no_match"]

        if not matched_segs:
            span_clue_status = "catalog_no_match"
            span_reason: str | None = None
            span_note: str | None = CATALOG_NO_MATCH_NOTE
        else:
            span_clue_status = "scheduled_course"
            span_reason = "；".join(dict.fromkeys(str(s["reason"]) for s in matched_segs if s.get("reason")))
            if unmatched_segs:
                gap_labels = [_format_unit_range(int(s["start_unit"]), int(s["end_unit"])) for s in unmatched_segs]
                span_note = (
                    f"开课索引仅覆盖部分占用节次，{'、'.join(gap_labels)}在已索引快照中未命中排课"
                    "（可能为调停课、临时借用、索引过时或个别排课文本未解析）。"
                )
            else:
                span_note = None

        occupied_out.append(
            _build_occupied_span_output(
                occ,
                next_free=next_free,
                last_unit_num=last_unit_num,
                clue_status=span_clue_status,
                reason=span_reason,
                note=span_note,
                segments=segments,
            )
        )

    catalog_index = {
        "indexed": True,
        "semester_id": sem_id_int,
        "semester_name": sem_name,
        "jwxt_week": jwxt_week,
        "synced_at": bldg_block.get("synced_at"),
        "total_rows": bldg_block.get("total_rows"),
        "parsed_rows": parsed_rows,
        "unparsed_rows": unparsed_rows,
    }
    return occupied_out, catalog_index


def _build_clue_segment(
    start_unit: int,
    end_unit: int,
    occ_indices: tuple[int, ...],
    occurrences: Sequence[dict[str, Any]],
    slot_map: dict[int, UnitSlot],
) -> dict[str, Any]:
    s_time = slot_map[start_unit].start_str if start_unit in slot_map else None
    e_time = slot_map[end_unit].end_str if end_unit in slot_map else None
    if not occ_indices:
        return {
            "start_unit": start_unit,
            "end_unit": end_unit,
            "start_time": s_time,
            "end_time": e_time,
            "clue_status": "catalog_no_match",
            "reason": None,
            "courses": [],
            "note": CATALOG_NO_MATCH_NOTE,
        }
    seg_courses = [dict(occurrences[i]) for i in occ_indices]
    labels = list(dict.fromkeys(_format_course_clue(c["course_name"], c["teachers"]) for c in seg_courses))
    return {
        "start_unit": start_unit,
        "end_unit": end_unit,
        "start_time": s_time,
        "end_time": e_time,
        "clue_status": "scheduled_course",
        "reason": " / ".join(labels),
        "courses": seg_courses,
        "note": None,
    }


_ASCII_COURSE_CODE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_weekday_arg(weekday_arg: str | int | None) -> int | None:
    """Parse `--weekday` (`1`–`7` or `周一`–`星期天`) into ISO weekday 1..7."""
    if weekday_arg is None:
        return None
    if isinstance(weekday_arg, bool):
        raise InvalidArgsError("星期参数格式无效。", hint="请使用 1–7 或 周一–周日。", stage="arg_parse")
    if isinstance(weekday_arg, int):
        if 1 <= weekday_arg <= 7:
            return weekday_arg
        raise InvalidArgsError(f"星期参数 {weekday_arg} 超出范围。", hint="请使用 1–7 或 周一–周日。", stage="arg_parse")
    text = str(weekday_arg).strip()
    if not text:
        return None
    if text.isdigit():
        val = int(text)
        if 1 <= val <= 7:
            return val
    if text in _WEEKDAY_MAP:
        return _WEEKDAY_MAP[text]
    raise InvalidArgsError(
        f"无法识别的星期参数：{text!r}。",
        hint="请使用 1–7 或 周一–周日（如 --weekday 3 或 --weekday 周三）。",
        stage="arg_parse",
    )


def classify_course_query(query: str) -> str:
    """Classify `--query` as `'section_code'` (`UMSG11001.01`), `'course_code'` (`UMSG11001`), or `'course_name'`."""
    s = query.strip()
    if not s or not _ASCII_COURSE_CODE_RE.match(s):
        return "course_name"
    has_letter = any(ch.isascii() and ch.isalpha() for ch in s)
    has_digit = any(ch.isascii() and ch.isdigit() for ch in s)
    if not (has_letter and has_digit):
        return "course_name"
    return "section_code" if "." in s else "course_code"


def is_broad_single_cjk_search(query: str | None, teacher: str | None) -> bool:
    """Detect accidental 1-character CJK broad queries (without a second narrowing filter) to skip caching."""
    q = (query or "").strip()
    t = (teacher or "").strip()
    if q and t:
        return False
    solo = q or t
    if len(solo) != 1:
        return False
    ch = solo[0]
    return "\u4e00" <= ch <= "\u9fff"


def build_search_cache_key(
    semester_id: int,
    *,
    query: str | None,
    teacher: str | None,
    campus_scope: str,
) -> str:
    """Build deterministic cache key for server-side query parameters (excluding in-memory date/building filters)."""
    q = (query or "").strip()
    t = (teacher or "").strip().lower()
    if q:
        kind = classify_course_query(q)
        prefix = {"section_code": "sec", "course_code": "code", "course_name": "name"}[kind]
        q_part = f"{prefix}:{q.lower()}"
    else:
        q_part = "none:"
    return f"{int(semester_id)}|{q_part}|t:{t}|c:{campus_scope}"


def format_weeks_compact(weeks: Sequence[int] | set[int]) -> str | None:
    """Format a set of teaching week numbers into a compact Chinese range (e.g. `1–16周`, `2–10(双)周`)."""
    nums = sorted({int(w) for w in weeks if isinstance(w, int) and not isinstance(w, bool) and w > 0})
    if not nums:
        return None
    if len(nums) == 1:
        return f"{nums[0]}周"

    if len(nums) >= 2 and all(nums[i] - nums[i - 1] == 2 for i in range(1, len(nums))):
        parity = "单" if nums[0] % 2 == 1 else "双"
        return f"{nums[0]}–{nums[-1]}({parity})周"

    runs: list[str] = []
    start = prev = nums[0]
    for w in nums[1:]:
        if w == prev + 1:
            prev = w
        else:
            runs.append(f"{start}" if start == prev else f"{start}–{prev}")
            start = prev = w
    runs.append(f"{start}" if start == prev else f"{start}–{prev}")
    return ",".join(runs) + "周"


def _row_match_rank(row: dict[str, Any], query: str | None) -> int:
    if not query:
        return 0
    q_low = query.strip().lower()
    if not q_low:
        return 0
    cname = str(row.get("courseName") or "").strip().lower()
    ccode = str(row.get("courseCode") or "").strip().lower()
    scode = str(row.get("code") or "").strip().lower()
    if q_low in (cname, ccode, scode):
        return 0
    if cname.startswith(q_low) or ccode.startswith(q_low) or scode.startswith(q_low):
        return 1
    return 2


_COURSE_LEVEL_META_KEYS = (
    "open_department",
    "course_type",
    "credits",
    "total_hours",
    "exam_mode",
    "teach_lang",
)


def _consolidate_search_sessions(
    entries: Sequence[tuple[set[int], int, str | None, str | None, str | None, str | None, str | None, bool]],
) -> list[dict[str, Any]]:
    """Merge same-(units, time, location) segments into flat digital `{weeks, weekdays, units, time, location}` entries."""
    slot_groups: dict[tuple[str | None, str | None, str | None, str | None, str | None, bool], dict[int, set[int]]] = {}
    for seg_weeks, weekday, units_str, time_str, location, diff_ck, diff_campus, is_online in entries:
        slot_key = (units_str, time_str, location, diff_ck, diff_campus, is_online)
        wd_map = slot_groups.setdefault(slot_key, {})
        wd_map.setdefault(weekday, set()).update(seg_weeks)

    out: list[dict[str, Any]] = []
    for (units_str, time_str, location, diff_ck, diff_campus, is_online), wd_map in slot_groups.items():
        by_wset: dict[frozenset[int], list[int]] = {}
        for wd in sorted(wd_map):
            by_wset.setdefault(frozenset(wd_map[wd]), []).append(wd)

        w_to_days: dict[int, set[int]] = {}
        for wd, wset in wd_map.items():
            for w in wset:
                w_to_days.setdefault(w, set()).add(wd)
        by_dset: dict[frozenset[int], list[int]] = {}
        for w in sorted(w_to_days):
            by_dset.setdefault(frozenset(w_to_days[w]), []).append(w)

        if len(by_dset) <= len(by_wset):
            pairs = [(format_weeks_compact(ws), sorted(dset)) for dset, ws in by_dset.items()]
        else:
            pairs = [(format_weeks_compact(wset), sorted(wds)) for wset, wds in by_wset.items()]

        for wk_str, wds in pairs:
            sess_obj: dict[str, Any] = {
                "weeks": wk_str,
                "weekdays": wds,
                "units": units_str,
                "time": time_str,
                "location": location,
            }
            if diff_ck is not None:
                sess_obj["campus"] = diff_campus
                sess_obj["campus_key"] = diff_ck
            if is_online:
                sess_obj["is_online"] = True
            out.append(sess_obj)
    return out


def search_course_rows(
    rows: Sequence[dict[str, Any]],
    *,
    query: str | None = None,
    teacher: str | None = None,
    campus_key: str | None = None,
    target_buildings: Sequence[str] | None = None,
    zone_filters: dict[str, set[str]] | None = None,
    target_date: date | None = None,
    target_weekday: int | None = None,
    jwxt_week: int | None = None,
    schedule_by_campus: dict[str, dict[str, Any]],
    ref_date: date,
    limit: int = 8,
) -> dict[str, Any]:
    """Filter, deduplicate, rank, group, and project raw lesson-search rows purely in memory."""
    q_low = (query or "").strip().lower()
    t_low = (teacher or "").strip().lower()
    bldg_set = set(target_buildings) if target_buildings else None
    z_filters = zone_filters or {}
    time_ref_date = target_date if target_date is not None else ref_date
    effective_weekday = target_date.isoweekday() if target_date is not None else target_weekday

    slots_cache: dict[str, list[UnitSlot]] = {}

    def _slots_for(ck: str | None) -> list[UnitSlot]:
        eff = ck if ck in ("changan", "youyi") else "changan"
        if eff not in slots_cache:
            raw_sched = schedule_by_campus.get(eff) or BUILTIN_SCHEDULES.get(eff, BUILTIN_SCHEDULES["changan"])
            slots_cache[eff] = resolve_effective_schedule(raw_sched, time_ref_date)
        return slots_cache[eff]

    dedup_seen: set[tuple[Any, ...]] = set()
    matched_sections: list[
        tuple[
            tuple[Any, ...],
            dict[str, Any],
            set[int],
            dict[str, Any],
            list[tuple[set[int], int, str | None, str | None, str | None, str | None, str | None, bool]],
        ]
    ] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        course_name = str(row.get("courseName") or "").strip()
        if not course_name:
            continue
        course_code = str(row.get("courseCode") or "").strip() or None
        section_code = str(row.get("code") or "").strip() or None
        teachers = [str(t).strip() for t in (row.get("teachers") or []) if isinstance(t, str) and t.strip()]
        raw_dtp = row.get("dateTimePlaceText") if isinstance(row.get("dateTimePlaceText"), str) else None

        if section_code:
            dedup_key: tuple[Any, ...] = ("sec", section_code, course_code or "", course_name)
        else:
            dedup_key = ("raw", course_code or "", course_name, tuple(teachers), raw_dtp or "")
        if dedup_key in dedup_seen:
            continue
        dedup_seen.add(dedup_key)

        if q_low:
            hay_name = course_name.lower()
            hay_cc = (course_code or "").lower()
            hay_sc = (section_code or "").lower()
            if q_low not in hay_name and q_low not in hay_cc and q_low not in hay_sc:
                continue

        if t_low and not any(t_low in t.lower() for t in teachers):
            continue

        row_campus_raw = str(row.get("campus") or "").strip() or None
        row_campus_key = infer_campus_key(row_campus_raw) if row_campus_raw else None
        raw_segs, parse_ok = parse_schedule_text(
            raw_dtp,
            default_campus=row_campus_key,
            include_all_locations=True,
        )

        # Infer section campus if raw row lacked `campus` (e.g. older catalog snapshots).
        seg_campus_keys = [s["campus_key"] for s in raw_segs if s.get("campus_key") in ("changan", "youyi")]
        eff_row_campus_key = row_campus_key or (seg_campus_keys[0] if seg_campus_keys else None)
        eff_row_campus = (
            CAMPUS_DISPLAY[eff_row_campus_key]
            if eff_row_campus_key in CAMPUS_DISPLAY
            else row_campus_raw
        )

        if campus_key is not None:
            if eff_row_campus_key != campus_key and campus_key not in seg_campus_keys:
                continue

        def _seg_matches_scope(seg: dict[str, Any]) -> bool:
            seg_ck = seg.get("campus_key") or eff_row_campus_key
            if campus_key is not None and seg_ck is not None and seg_ck != campus_key:
                return False
            if bldg_set is None:
                return True
            bldg = seg.get("building")
            if not bldg or bldg not in bldg_set:
                return False
            allowed_zones = z_filters.get(bldg)
            if allowed_zones:
                return seg.get("zone") in allowed_zones
            return True

        if bldg_set is not None and not any(_seg_matches_scope(s) for s in raw_segs):
            continue

        matched_seg_entries: list[
            tuple[set[int], int, str | None, str | None, str | None, str | None, str | None, bool]
        ] = []
        matched_start_times: list[str] = []
        other_sessions_count = 0
        section_weeks: set[int] = set()

        for seg in raw_segs:
            seg_weeks: set[int] = set(seg["weeks"])
            section_weeks.update(seg_weeks)

            if target_date is not None:
                is_time_match = jwxt_week is not None and jwxt_week in seg_weeks and seg["weekday"] == effective_weekday
            elif target_weekday is not None:
                is_time_match = seg["weekday"] == effective_weekday
            else:
                is_time_match = True

            if not (is_time_match and _seg_matches_scope(seg)):
                other_sessions_count += 1
                continue

            seg_ck = seg.get("campus_key") or eff_row_campus_key
            slots = _slots_for(seg_ck)
            start_u = seg.get("start_unit")
            end_u = seg.get("end_unit")
            start_clock = seg.get("start_clock")
            end_clock = seg.get("end_clock")
            if start_u is not None and end_u is not None:
                s_time, e_time = resolve_unit_times(start_u, end_u, slots)
            else:
                s_time, e_time = start_clock, end_clock
                if start_clock and end_clock:
                    mapped = _map_clock_range_to_units(start_clock, end_clock, slots)
                    if mapped is not None:
                        start_u, end_u = mapped

            if start_u is not None and end_u is not None:
                units_str: str | None = f"{start_u}" if start_u == end_u else f"{start_u}-{end_u}"
            else:
                units_str = None
            time_str: str | None = f"{s_time}-{e_time}" if s_time and e_time else None
            diff_ck = seg_ck if (seg_ck is not None and seg_ck != eff_row_campus_key) else None
            diff_campus = (CAMPUS_DISPLAY[diff_ck] if diff_ck in CAMPUS_DISPLAY else eff_row_campus) if diff_ck else None

            matched_seg_entries.append(
                (seg_weeks, int(seg["weekday"]), units_str, time_str, seg.get("location"), diff_ck, diff_campus, bool(seg.get("is_online")))
            )
            if s_time:
                matched_start_times.append(s_time)

        if target_date is not None or target_weekday is not None:
            if not matched_seg_entries:
                continue
        elif raw_segs and not matched_seg_entries:
            continue

        sec_meta: dict[str, Any] = {
            "open_department": row.get("openDepartment") if isinstance(row.get("openDepartment"), str) else None,
            "course_type": row.get("courseType") if isinstance(row.get("courseType"), str) else None,
            "credits": row.get("credits"),
            "total_hours": row.get("totalHours"),
            "exam_mode": row.get("examMode") if isinstance(row.get("examMode"), str) else None,
            "teach_lang": row.get("teachLang") if isinstance(row.get("teachLang"), str) else None,
        }
        section_obj: dict[str, Any] = {
            "section_code": section_code,
            "course_code": course_code,
            "course_name": course_name,
            "teachers": teachers,
            "campus": eff_row_campus,
            "campus_key": eff_row_campus_key,
            "week_range": format_weeks_compact(section_weeks),
            "sessions": [],
            "other_sessions_count": other_sessions_count,
            "parse_ok": parse_ok,
        }
        if not parse_ok:
            section_obj["schedule_raw"] = raw_dtp

        rank = _row_match_rank(row, query)
        if target_date is not None or target_weekday is not None:
            earliest_time = min(matched_start_times, default="99:99")
            sort_key: tuple[Any, ...] = (rank, earliest_time, course_code or "", section_code or "", course_name)
        else:
            sort_key = (rank, course_code or "", course_name, section_code or "")
        matched_sections.append((sort_key, section_obj, section_weeks, sec_meta, matched_seg_entries))

    matched_sections.sort(key=lambda item: item[0])

    # Build full untruncated `course_summary` preserving match-rank order, hoisting uniform course-level metadata.
    summary_map: dict[tuple[str, str], dict[str, Any]] = {}
    summary_weeks: dict[tuple[str, str], set[int]] = {}
    summary_campuses: dict[tuple[str, str], list[str]] = {}
    summary_meta_vals: dict[tuple[str, str], dict[str, list[Any]]] = {}

    for _sk, sec, sec_wks, sec_meta, _seg_entries in matched_sections:
        gkey = (sec["course_code"] or "", sec["course_name"])
        if gkey not in summary_map:
            summary_map[gkey] = {
                "course_code": sec["course_code"],
                "course_name": sec["course_name"],
                "open_department": None,
                "course_type": None,
                "credits": None,
                "total_hours": None,
                "exam_mode": None,
                "teach_lang": None,
                "section_count": 0,
                "campuses": [],
                "week_range": None,
            }
            summary_weeks[gkey] = set()
            summary_campuses[gkey] = []
            summary_meta_vals[gkey] = {k: [] for k in _COURSE_LEVEL_META_KEYS}
        grp = summary_map[gkey]
        grp["section_count"] += 1
        for mk in _COURSE_LEVEL_META_KEYS:
            mv = sec_meta[mk]
            if mv not in summary_meta_vals[gkey][mk]:
                summary_meta_vals[gkey][mk].append(mv)
        summary_weeks[gkey].update(sec_wks)
        if sec["campus"] and sec["campus"] not in summary_campuses[gkey]:
            summary_campuses[gkey].append(sec["campus"])

    mixed_meta_keys: dict[tuple[str, str], set[str]] = {}
    course_summary: list[dict[str, Any]] = []
    for gkey, grp in summary_map.items():
        mixed: set[str] = set()
        for mk in _COURSE_LEVEL_META_KEYS:
            vals = summary_meta_vals[gkey][mk]
            if len(vals) == 1:
                grp[mk] = vals[0]
            elif len(vals) > 1:
                mixed.add(mk)
        mixed_meta_keys[gkey] = mixed
        grp["campuses"] = summary_campuses[gkey]
        grp["week_range"] = format_weeks_compact(summary_weeks[gkey])
        course_summary.append(grp)

    eff_limit = max(1, int(limit))
    projected_sections: list[dict[str, Any]] = []
    for _sk, sec, _wks, sec_meta, seg_entries in matched_sections[:eff_limit]:
        gkey = (sec["course_code"] or "", sec["course_name"])
        for mk in _COURSE_LEVEL_META_KEYS:
            if mk in mixed_meta_keys[gkey]:
                sec[mk] = sec_meta[mk]
        sec["sessions"] = _consolidate_search_sessions(seg_entries)
        projected_sections.append(sec)

    return {
        "total_courses": len(course_summary),
        "total_matched": len(matched_sections),
        "truncated": len(matched_sections) > eff_limit,
        "course_summary": course_summary,
        "sections": projected_sections,
    }
