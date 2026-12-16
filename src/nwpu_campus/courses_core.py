"""Pure personal course schedule cleaning and date/week projection (zero I/O)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from nwpu_campus.campus import (
    BUILDING_SINGLE_ALIASES,
    BUILTIN_SCHEDULES,
    CAMPUS_DISPLAY,
    UnitSlot,
    infer_campus_key,
    parse_hhmm,
    parse_room_name,
    resolve_effective_schedule,
)
from nwpu_campus.errors import InvalidArgsError, UpstreamError, build_schema_diff

_RAW_JWXT_ACTIVITY_KEYS = (
    "courseName",
    "courseCode",
    "weekday",
    "startUnit",
    "endUnit",
    "weekIndexes",
    "weeksStr",
    "campus",
    "building",
    "room",
    "teachers",
    "credits",
    "startTime",
    "endTime",
)
RAW_JWXT_SEMESTER_KEYS = ("id", "nameZh", "code", "startDate", "endDate")
_RAW_AXXT_WEEK_KEYS = ("week", "start_time", "end_time", "startTime", "endTime", "start_date", "end_date")
_RAW_AXXT_ITEM_KEYS = (
    "course_name",
    "courseName",
    "name",
    "course_number",
    "courseCode",
    "course_code",
    "course_begin",
    "courseBegin",
    "course_end",
    "courseEnd",
    "section",
    "teacher",
    "area",
    "room",
    "location",
    "credits",
)

ONLINE_KEYWORDS = ("网课", "线上", "在线", "慕课", "MOOC", "腾讯会议", "雨课堂")
_DATE_PREFIX_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_TIME_PART_RE = re.compile(r"(\d{1,2}):(\d{2})")
_DIGITS_RE = re.compile(r"\d+")
_CAMPUS_PREFIX_RE = re.compile(r"^(?:长安校区|友谊校区|长安|友谊)[\s\-—:：/]*")


def parse_date_str(raw: Any) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = _DATE_PREFIX_RE.search(raw.strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _parse_hhmm_from_dt(raw: Any) -> tuple[str | None, int | None]:
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    # Strip leading YYYY-MM-DD so regex hits HH:MM time part rather than date digits.
    rest = _DATE_PREFIX_RE.sub("", raw.strip(), count=1)
    m = _TIME_PART_RE.search(rest)
    if not m:
        return None, None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None, None
    return f"{hh:02d}:{mm:02d}", hh * 60 + mm


def first_text(item: dict[str, Any], *keys: str) -> str:
    for k in keys:
        val = item.get(k)
        if val is None:
            continue
        s = str(val).strip()
        if s and s.lower() != "null":
            return s
    return ""


def parse_teachers(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in re.split(r"[,，、;；]+", raw) if p.strip()]
    if isinstance(raw, list):
        names: list[str] = []
        for el in raw:
            if isinstance(el, str) and el.strip():
                names.append(el.strip())
            elif isinstance(el, dict):
                nm = first_text(el, "nameZh", "name", "teacherName", "teacher_name")
                if nm:
                    names.append(nm)
        return list(dict.fromkeys(names))
    if isinstance(raw, dict):
        nm = first_text(raw, "nameZh", "name", "teacherName")
        return [nm] if nm else []
    return []


def extract_raw_jwxt_semesters(raw_semesters: Any) -> list[dict[str, Any]]:
    """Whitelist raw semester entries from jwxt `window.semesters`."""
    if not isinstance(raw_semesters, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_semesters:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, int) or isinstance(sid, bool):
            try:
                sid = int(str(sid))
            except (TypeError, ValueError):
                continue
        rec: dict[str, Any] = {"id": sid}
        for k in RAW_JWXT_SEMESTER_KEYS:
            if k != "id" and k in item and item[k] is not None:
                rec[k] = str(item[k]).strip()
        out.append(rec)
    return out


def choose_jwxt_semester(semesters: Sequence[dict[str, Any]], target_date: date) -> dict[str, Any] | None:
    """Select semester covering target_date; else nearest upcoming semester; else latest started semester."""
    parsed: list[tuple[date, date, dict[str, Any]]] = []
    for s in semesters:
        sd = parse_date_str(s.get("startDate"))
        ed = parse_date_str(s.get("endDate"))
        if sd is not None and ed is not None:
            parsed.append((sd, ed, s))
    if not parsed:
        return dict(semesters[0]) if semesters else None

    parsed.sort(key=lambda t: t[0])
    for sd, ed, s in parsed:
        if sd <= target_date <= ed:
            return dict(s)

    upcoming = [s for sd, _ed, s in parsed if sd > target_date]
    if upcoming:
        return dict(upcoming[0])
    return dict(parsed[-1][2])


def jwxt_cache_covers_ref_date(my_courses: dict[str, Any], ref_date: date) -> bool:
    """Return True only when cached jwxt semester matches `ref_date` and `ref_date` has not passed its known endDate."""
    cur_sem = my_courses.get("semester")
    if not isinstance(cur_sem, dict):
        return False
    sems = my_courses.get("semesters")
    chosen: dict[str, Any] | None
    if isinstance(sems, list) and sems:
        chosen = choose_jwxt_semester(sems, ref_date)
        if chosen is None or chosen.get("id") != cur_sem.get("id"):
            return False
    else:
        chosen = cur_sem
    end_d = parse_date_str(chosen.get("endDate"))
    return end_d is not None and ref_date <= end_d


def build_jwxt_semester_summary(chosen: dict[str, Any]) -> dict[str, Any]:
    """Project one raw jwxt semester dict into canonical metadata stored in `my_courses.semester`."""
    return {
        "id": int(chosen["id"]),
        "name": str(chosen.get("nameZh") or ""),
        "code": str(chosen.get("code") or ""),
        "startDate": str(chosen.get("startDate") or ""),
        "endDate": str(chosen.get("endDate") or ""),
    }


def extract_raw_jwxt_activities(payload: Any) -> list[dict[str, Any]]:
    """Validate `/student/for-std/course-table/semester/{semesterId}/print-data/{studentId}` and extract raw activities."""
    if not isinstance(payload, dict) or not isinstance(payload.get("studentTableVm"), dict):
        raise UpstreamError(
            "教务个人课表接口缺少 studentTableVm 字段，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:course-table/print-data/{studentId}",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:course-table/print-data/{studentId}", ["studentTableVm"], payload),
        )
    vm = payload["studentTableVm"]
    acts = vm.get("activities")
    if not isinstance(acts, list):
        raise UpstreamError(
            "教务个人课表接口缺少 activities 列表，无法解析。",
            hint="请运行 nwpu-campus status 并将输出连同本报错提交 GitHub Issue。",
            stage="schema_parse",
            endpoint_template="jwxt:course-table/print-data/{studentId}",
            http_status=200,
            schema_diff=build_schema_diff("jwxt:course-table/print-data/{studentId}", ["activities"], vm),
        )
    out: list[dict[str, Any]] = []
    for item in acts:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_JWXT_ACTIVITY_KEYS if k in item and item[k] is not None}
        if trimmed:
            out.append(trimmed)
    return out


def extract_raw_axxt_weeks(raw_weeks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Whitelist raw axxt week entries (`week`, `start_time`, `end_time`)."""
    out: list[dict[str, Any]] = []
    for item in raw_weeks:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_AXXT_WEEK_KEYS if k in item and item[k] is not None}
        if trimmed:
            out.append(trimmed)
    return out


def extract_raw_axxt_items(raw_items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Whitelist raw axxt course schedule items."""
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        trimmed = {k: item[k] for k in _RAW_AXXT_ITEM_KEYS if k in item and item[k] is not None}
        if trimmed:
            out.append(trimmed)
    return out


def clean_axxt_weeks(raw_weeks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project raw axxt weeks into sorted `{week, start_date, end_date}` records."""
    out: list[dict[str, Any]] = []
    for item in raw_weeks:
        if not isinstance(item, dict):
            continue
        wk_raw = item.get("week")
        if isinstance(wk_raw, bool) or wk_raw is None:
            continue
        try:
            wk = int(str(wk_raw))
        except ValueError:
            continue
        sd = parse_date_str(item.get("start_time") or item.get("startTime") or item.get("start_date"))
        ed = parse_date_str(item.get("end_time") or item.get("endTime") or item.get("end_date"))
        if wk > 0 and sd is not None and ed is not None:
            out.append({"week": wk, "start_date": sd, "end_date": ed})
    out.sort(key=lambda w: w["week"])
    return out


def find_axxt_week_for_date(clean_weeks: Sequence[dict[str, Any]], target_date: date) -> dict[str, Any] | None:
    for w in clean_weeks:
        if w["start_date"] <= target_date <= w["end_date"]:
            return w
    return None


def get_axxt_week_entry(my_courses: dict[str, Any], week_num: int) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read `(raw_items, fetched_at)` for one cached axxt week; returns `(None, None)` if absent or legacy format."""
    by_wk = my_courses.get("axxt_items_by_week")
    if not isinstance(by_wk, dict):
        return None, None
    entry = by_wk.get(str(week_num))
    if not isinstance(entry, dict):
        return None, None
    items = entry.get("items")
    fetched_at = entry.get("fetched_at")
    if isinstance(items, list) and isinstance(fetched_at, str) and fetched_at.strip():
        return items, fetched_at
    return None, None


def infer_building_from_room(campus_key: str, room_text: str) -> str | None:
    """Infer official building name via longest unique single-building alias prefix (never group aliases)."""
    single_map = BUILDING_SINGLE_ALIASES.get(campus_key, {})
    if not single_map or not room_text:
        return None
    cand = room_text.strip().lower()
    matches: list[tuple[int, str]] = []
    for alias, official in single_map.items():
        if not cand.startswith(alias):
            continue
        # Avoid matching an ASCII-letter alias against a longer ASCII word prefix.
        if alias[-1].isascii() and alias[-1].isalpha() and len(cand) > len(alias):
            nxt = cand[len(alias)]
            if nxt.isascii() and nxt.isalpha():
                continue
        matches.append((len(alias), official))
    if not matches:
        return None
    max_len = max(m[0] for m in matches)
    top_officials = {official for length, official in matches if length == max_len}
    return next(iter(top_officials)) if len(top_officials) == 1 else None


def _normalize_location(
    *,
    campus_raw: str,
    building_raw: str,
    room_raw: str,
    course_name: str,
) -> dict[str, Any]:
    """Normalize campus, building, room, and room_join_key using shared `campus.py` rules."""
    parts = [p for p in (campus_raw, building_raw, room_raw) if p]
    raw_loc = " ".join(dict.fromkeys(parts))
    combined_for_online = f"{course_name} {raw_loc}"
    is_online = any(kw in combined_for_online for kw in ONLINE_KEYWORDS)

    campus_key = infer_campus_key(campus_raw) or infer_campus_key(building_raw) or infer_campus_key(room_raw)
    campus_display = CAMPUS_DISPLAY[campus_key] if campus_key in CAMPUS_DISPLAY else (campus_raw or None)

    if is_online or not (building_raw or room_raw):
        return {
            "campus_key": campus_key,
            "campus": campus_display,
            "building": building_raw or None,
            "room": room_raw or None,
            "room_join_key": None,
            "floor": None,
            "zone": None,
            "raw_location": raw_loc or None,
            "is_online": is_online,
        }

    # Combine building + room cleanly without duplicating building prefix.
    b_clean = _CAMPUS_PREFIX_RE.sub("", building_raw).strip()
    r_clean = _CAMPUS_PREFIX_RE.sub("", room_raw).strip()
    if b_clean and r_clean:
        if r_clean.startswith(b_clean) or (b_clean.startswith("教学") and r_clean.startswith("教")):
            room_input = r_clean
        else:
            room_input = f"{b_clean}{r_clean}"
    else:
        room_input = r_clean or b_clean

    effective_campus = campus_key or "changan"
    parsed = parse_room_name(effective_campus, room_input)
    canonical_bldg = building_raw or None
    if campus_key is not None and b_clean:
        single_map = BUILDING_SINGLE_ALIASES.get(campus_key, {})
        mapped = single_map.get(b_clean.lower())
        if mapped:
            canonical_bldg = mapped
    if canonical_bldg is None and campus_key is not None and room_input:
        canonical_bldg = infer_building_from_room(campus_key, parsed.canonical_name) or infer_building_from_room(
            campus_key, room_input
        )

    return {
        "campus_key": campus_key,
        "campus": campus_display,
        "building": canonical_bldg,
        "room": parsed.canonical_name if room_input else None,
        "room_join_key": parsed.join_key if (campus_key is not None and room_input) else None,
        "floor": parsed.floor,
        "zone": parsed.zone,
        "raw_location": raw_loc or None,
        "is_online": False,
    }


def resolve_unit_times(
    start_unit: int | None,
    end_unit: int | None,
    slots: Sequence[UnitSlot],
    *,
    fallback_start: str | None = None,
    fallback_end: str | None = None,
) -> tuple[str | None, str | None]:
    slot_map = {s.unit: s for s in slots}
    s_str = slot_map[start_unit].start_str if (start_unit in slot_map) else fallback_start
    e_str = slot_map[end_unit].end_str if (end_unit in slot_map) else fallback_end
    return s_str, e_str


def _parse_section_range(raw_section: Any, begin_min: int | None, end_min: int | None, slots: Sequence[UnitSlot]) -> tuple[int | None, int | None]:
    if raw_section is not None:
        nums = [int(m) for m in _DIGITS_RE.findall(str(raw_section)) if 1 <= int(m) <= 13]
        if nums:
            return min(nums), max(nums)
    if begin_min is None or end_min is None or not slots:
        return None, None
    start_u = min(slots, key=lambda s: abs(s.start_min - begin_min)).unit
    end_u = min(slots, key=lambda s: abs(s.end_min - end_min)).unit
    if end_u < start_u:
        end_u = start_u
    return start_u, end_u


def _normalize_jwxt_activity(
    act: dict[str, Any],
    *,
    session_date: date,
    week_num: int,
    schedule_by_campus: dict[str, dict[str, Any]],
    default_campus: str,
) -> dict[str, Any] | None:
    name = first_text(act, "courseName")
    if not name:
        return None
    weekday = act.get("weekday")
    start_u = act.get("startUnit")
    end_u = act.get("endUnit")
    if not isinstance(weekday, int) or isinstance(weekday, bool):
        return None
    s_unit = int(start_u) if isinstance(start_u, int) and not isinstance(start_u, bool) else None
    e_unit = int(end_u) if isinstance(end_u, int) and not isinstance(end_u, bool) else s_unit

    loc = _normalize_location(
        campus_raw=first_text(act, "campus"),
        building_raw=first_text(act, "building"),
        room_raw=first_text(act, "room"),
        course_name=name,
    )
    eff_campus = loc["campus_key"] or default_campus
    sched_raw = schedule_by_campus.get(eff_campus) or BUILTIN_SCHEDULES.get(eff_campus, BUILTIN_SCHEDULES["changan"])
    slots = resolve_effective_schedule(sched_raw, session_date)

    fb_start = first_text(act, "startTime") or None
    fb_end = first_text(act, "endTime") or None
    start_time, end_time = resolve_unit_times(s_unit, e_unit, slots, fallback_start=fb_start, fallback_end=fb_end)

    return {
        "course_name": name,
        "course_code": first_text(act, "courseCode") or None,
        "teachers": parse_teachers(act.get("teachers")),
        "date": session_date.isoformat(),
        "weekday": weekday,
        "week": week_num,
        "start_unit": s_unit,
        "end_unit": e_unit,
        "start_time": start_time,
        "end_time": end_time,
        "campus_key": loc["campus_key"],
        "campus": loc["campus"],
        "building": loc["building"],
        "room": loc["room"],
        "room_join_key": loc["room_join_key"],
        "floor": loc["floor"],
        "zone": loc["zone"],
        "raw_location": loc["raw_location"],
        "is_online": loc["is_online"],
    }


def _normalize_axxt_item(
    item: dict[str, Any],
    *,
    week_num: int,
    schedule_by_campus: dict[str, dict[str, Any]],
    default_campus: str,
) -> dict[str, Any] | None:
    name = first_text(item, "course_name", "courseName", "name")
    begin_raw = first_text(item, "course_begin", "courseBegin")
    end_raw = first_text(item, "course_end", "courseEnd")
    course_d = parse_date_str(begin_raw)
    if not name or course_d is None:
        return None
    begin_str, begin_min = _parse_hhmm_from_dt(begin_raw)
    end_str, end_min = _parse_hhmm_from_dt(end_raw)

    area_raw = first_text(item, "area", "room", "location")
    loc = _normalize_location(
        campus_raw="",
        building_raw="",
        room_raw=area_raw,
        course_name=name,
    )
    eff_campus = loc["campus_key"] or default_campus
    sched_raw = schedule_by_campus.get(eff_campus) or BUILTIN_SCHEDULES.get(eff_campus, BUILTIN_SCHEDULES["changan"])
    slots = resolve_effective_schedule(sched_raw, course_d)
    s_unit, e_unit = _parse_section_range(item.get("section"), begin_min, end_min, slots)
    start_time, end_time = resolve_unit_times(s_unit, e_unit, slots, fallback_start=begin_str, fallback_end=end_str)
    # Prefer exact axxt clock times if provided cleanly.
    if begin_str:
        start_time = begin_str
    if end_str:
        end_time = end_str

    return {
        "course_name": name,
        "course_code": first_text(item, "course_number", "courseCode", "course_code") or None,
        "teachers": parse_teachers(item.get("teacher")),
        "date": course_d.isoformat(),
        "weekday": course_d.isoweekday(),
        "week": week_num,
        "start_unit": s_unit,
        "end_unit": e_unit,
        "start_time": start_time,
        "end_time": end_time,
        "campus_key": loc["campus_key"],
        "campus": loc["campus"],
        "building": loc["building"],
        "room": loc["room"],
        "room_join_key": loc["room_join_key"],
        "floor": loc["floor"],
        "zone": loc["zone"],
        "raw_location": loc["raw_location"],
        "is_online": loc["is_online"],
    }


def parse_week_arg(raw: str | None) -> str | int | None:
    """Parse `--week current` or `--week <1..30>`."""
    if raw is None or not raw.strip():
        return None
    low = raw.strip().lower()
    if low in ("current", "本周", "this"):
        return "current"
    if low.isdigit():
        val = int(low)
        if 1 <= val <= 30:
            return val
    raise InvalidArgsError(
        f"无效的周次参数：{raw!r}。",
        hint="请使用 --week current 或正整数周次（如 --week 14）。",
        stage="arg_parse",
    )


def semester_week1_monday(start_date: date) -> date:
    """Return the Monday of teaching week 1 anchored to `start_date`."""
    return start_date - timedelta(days=start_date.isoweekday() - 1)


def resolve_semester_week_bounds(my_courses: dict[str, Any], target_date: date) -> tuple[int | None, date | None, date | None]:
    """Compute `(week_num, week_start_date, week_end_date)` for `target_date` from raw `my_courses`."""
    source = my_courses.get("source")
    if source == "axxt":
        weeks = clean_axxt_weeks(my_courses.get("axxt_weeks") or [])
        found = find_axxt_week_for_date(weeks, target_date)
        if found is not None:
            return int(found["week"]), found["start_date"], found["end_date"]
        return None, None, None

    sem = my_courses.get("semester") or {}
    sd = parse_date_str(sem.get("startDate"))
    ed = parse_date_str(sem.get("endDate"))
    if sd is None:
        return None, None, None
    monday_w1 = semester_week1_monday(sd)
    if target_date < monday_w1:
        return None, None, None
    if ed is not None and target_date > ed:
        return None, None, None
    wk = (target_date - monday_w1).days // 7 + 1
    w_start = monday_w1 + timedelta(days=(wk - 1) * 7)
    w_end = w_start + timedelta(days=6)
    return wk, w_start, w_end


def resolve_week_date_range(my_courses: dict[str, Any], week_num: int) -> tuple[date | None, date | None]:
    """Resolve `(week_start_date, week_end_date)` for an integer `week_num >= 1`."""
    if week_num < 1:
        return None, None
    if my_courses.get("source") == "axxt":
        for w in clean_axxt_weeks(my_courses.get("axxt_weeks") or []):
            if w["week"] == week_num:
                return w["start_date"], w["end_date"]
        return None, None

    sem = my_courses.get("semester") or {}
    sd = parse_date_str(sem.get("startDate"))
    ed = parse_date_str(sem.get("endDate"))
    if sd is None:
        return None, None
    monday_w1 = semester_week1_monday(sd)
    w_start = monday_w1 + timedelta(days=(week_num - 1) * 7)
    if ed is not None and w_start > ed:
        return None, None
    return w_start, w_start + timedelta(days=6)


def project_my_courses(
    my_courses: dict[str, Any],
    *,
    mode: str,  # "date" | "week"
    target_date: date | None,
    target_week: int | None,
    now_dt: datetime,
    schedule_by_campus: dict[str, dict[str, Any]],
    default_campus: str = "changan",
    ref_covered: bool = True,
) -> dict[str, Any]:
    """Project raw `my_courses` into sorted clean course sessions for one day or one week."""
    source = str(my_courses.get("source") or "jwxt")
    sem = my_courses.get("semester") if isinstance(my_courses.get("semester"), dict) else {}
    warnings: list[str] = []

    eff_week: int | None = target_week
    week_start: date | None = None
    week_end: date | None = None

    if mode == "date":
        assert target_date is not None
        eff_week, week_start, week_end = resolve_semester_week_bounds(my_courses, target_date)
        in_semester = eff_week is not None
    elif not ref_covered:
        in_semester = False
    else:
        assert eff_week is not None
        week_start, week_end = resolve_week_date_range(my_courses, eff_week)
        in_semester = week_start is not None

    sessions: list[dict[str, Any]] = []
    if in_semester and eff_week is not None and week_start is not None:
        if source == "jwxt":
            for act in my_courses.get("jwxt_activities") or []:
                if not isinstance(act, dict):
                    continue
                wk_idx = act.get("weekIndexes")
                if isinstance(wk_idx, list):
                    valid_weeks = {int(w) for w in wk_idx if isinstance(w, int) and not isinstance(w, bool)}
                    if eff_week not in valid_weeks:
                        continue
                wd = act.get("weekday")
                if not isinstance(wd, int) or isinstance(wd, bool) or not (1 <= wd <= 7):
                    continue
                session_d = week_start + timedelta(days=wd - 1)
                if mode == "date" and session_d != target_date:
                    continue
                norm = _normalize_jwxt_activity(
                    act,
                    session_date=session_d,
                    week_num=eff_week,
                    schedule_by_campus=schedule_by_campus,
                    default_campus=default_campus,
                )
                if norm is not None:
                    sessions.append(norm)
        else:
            raw_items_opt, _ = get_axxt_week_entry(my_courses, eff_week)
            raw_items = raw_items_opt or []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                norm = _normalize_axxt_item(
                    item,
                    week_num=eff_week,
                    schedule_by_campus=schedule_by_campus,
                    default_campus=default_campus,
                )
                if norm is None:
                    continue
                if mode == "date" and target_date is not None and norm["date"] != target_date.isoformat():
                    continue
                sessions.append(norm)
    else:
        if source == "axxt":
            sem_name = sem.get("name") or sem.get("nameZh") or "当前学期"
            s_d = sem.get("startDate") or sem.get("start_date") or ""
            e_d = sem.get("endDate") or sem.get("end_date") or ""
            range_part = f"（{sem_name}，{s_d} 至 {e_d}）" if (s_d and e_d) else f"（{sem_name}）"
            if mode == "date" and target_date is not None:
                warnings.append(
                    f"目标日期（{target_date.isoformat()}）不在翱翔学堂当前学期{range_part}教学周范围内；"
                    "当前仅检查了该学期，无法确认目标日期是否有排课。"
                )
            elif eff_week is not None and eff_week >= 1:
                warnings.append(
                    f"第 {eff_week} 周不在翱翔学堂当前学期{range_part}教学周范围内；"
                    "当前仅检查了该学期，无法确认该周是否有排课。"
                )
            else:
                eff_week = None
                warnings.append(
                    f"当前日期不在翱翔学堂当前学期{range_part}教学周范围内；"
                    "当前仅检查了该学期，无法确认本周是否有排课。"
                )
        elif mode == "week" and not ref_covered and eff_week is not None and eff_week >= 1:
            warnings.append(
                f"教务尚未发布覆盖今天（{now_dt.date().isoformat()}）的学期，第 {eff_week} 周无法定位。"
            )
        elif mode == "date" and target_date is not None:
            warnings.append(f"目标日期（{target_date.isoformat()}）不在当前学期教学周范围内，当日无排课记录。")
        elif eff_week is not None and eff_week >= 1:
            warnings.append(f"第 {eff_week} 周不在当前学期教学周范围内。")
        else:
            eff_week = None
            warnings.append("当前日期不在学期教学周范围内，本周无排课记录。")

    sessions.sort(
        key=lambda s: (
            s["date"],
            s["start_unit"] if s["start_unit"] is not None else 99,
            s["start_time"] or "99:99",
            s["course_name"],
        )
    )

    ongoing_course: dict[str, Any] | None = None
    next_course: dict[str, Any] | None = None
    if mode == "date" and target_date == now_dt.date():
        now_min = now_dt.hour * 60 + now_dt.minute
        for s in sessions:
            st_s, en_s = s.get("start_time"), s.get("end_time")
            if not isinstance(st_s, str) or not isinstance(en_s, str):
                continue
            try:
                st_m = parse_hhmm(st_s)
                en_m = parse_hhmm(en_s)
            except InvalidArgsError:
                continue
            if st_m <= now_min < en_m and ongoing_course is None:
                ongoing_course = s
            elif st_m > now_min and next_course is None:
                next_course = s

    return {
        "semester": {
            "id": sem.get("id"),
            "name": sem.get("name") or sem.get("nameZh") or None,
            "code": sem.get("code") or None,
            "start_date": sem.get("startDate") or sem.get("start_date") or None,
            "end_date": sem.get("endDate") or sem.get("end_date") or None,
        },
        "query": {
            "mode": mode,
            "date": target_date.isoformat() if target_date is not None else None,
            "week": eff_week,
            "week_start_date": week_start.isoformat() if week_start is not None else None,
            "week_end_date": week_end.isoformat() if week_end is not None else None,
            "in_semester": in_semester,
        },
        "total_count": len(sessions),
        "ongoing_course": ongoing_course,
        "next_course": next_course,
        "courses": sessions,
        "warnings": warnings,
    }
