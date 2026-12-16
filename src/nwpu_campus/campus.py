"""Pure campus rules layer: building registry, room naming/purpose rules, and normalization (zero I/O)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
import re
from typing import Any

from nwpu_campus.errors import AmbiguousTargetError, InvalidArgsError, UpstreamError

__all__ = [
    "BUILDING_SPECS",
    "BUILTIN_SCHEDULES",
    "BuildingSpec",
    "CAMPUS_ALIASES",
    "CAMPUS_DISPLAY",
    "CAMPUS_JWXT_IDS",
    "NON_STUDY_PURPOSE_RULES",
    "ParsedRoomName",
    "QueryWindow",
    "ROOM_NAME_PREFIX_FIXES",
    "ResolvedRoomIdentity",
    "SMALL_ROOM_SEATS_THRESHOLD",
    "UnitSlot",
    "apply_room_name_fixes",
    "classify_non_study_purpose",
    "default_campus_building_names",
    "extract_room_zone",
    "fmt_hhmm",
    "infer_campus_key",
    "natural_sort_key",
    "normalize_campus",
    "parse_floor_arg",
    "parse_floor_from_room_name",
    "parse_hhmm",
    "parse_ordered_floors",
    "parse_room_name",
    "parse_target_date",
    "parse_units_arg",
    "resolve_building_targets",
    "resolve_effective_schedule",
    "resolve_symmetric_room_identity",
    "wing_label",
    "wing_priority",
]

CAMPUS_DISPLAY: dict[str, str] = {
    "changan": "长安校区",
    "youyi": "友谊校区",
}

CAMPUS_JWXT_IDS: dict[str, int] = {
    "changan": 3,
    "youyi": 2,
}

CAMPUS_ALIASES: dict[str, str] = {
    "changan": "changan",
    "长安": "changan",
    "长安校区": "changan",
    "ca": "changan",
    "youyi": "youyi",
    "友谊": "youyi",
    "友谊校区": "youyi",
    "yy": "youyi",
}

# Seat threshold for small Q&A rooms hidden by default; orthogonal to non-study exclusion.
SMALL_ROOM_SEATS_THRESHOLD = 10


@dataclass(frozen=True, slots=True)
class BuildingSpec:
    """Single source of truth for a physical teaching building."""

    campus_key: str
    official_name: str
    jwxt_id: int
    group: str | None = None
    letter: str | None = None
    zones: tuple[str, ...] = ()
    explicit_aliases: tuple[str, ...] = ()
    # None = neutral priority (no wing label); empty frozenset = whole building is main wing;
    # non-empty frozenset = main-wing zone codes (other zoned codes become side wing).
    main_wings: frozenset[str] | None = None


BUILDING_SPECS: dict[str, tuple[BuildingSpec, ...]] = {
    "changan": (
        BuildingSpec("changan", "教学东楼A座", 560, group="教东", letter="A"),
        BuildingSpec("changan", "教学东楼B座", 147, group="教东", letter="B", zones=("B1", "B2")),
        BuildingSpec("changan", "教学东楼C座", 148, group="教东", letter="C"),
        BuildingSpec("changan", "教学东楼D座", 149, group="教东", letter="D", zones=("D1", "D2")),
        BuildingSpec("changan", "教学西楼A座", 130, group="教西", letter="A", main_wings=frozenset()),
        BuildingSpec(
            "changan",
            "教学西楼B座",
            131,
            group="教西",
            letter="B",
            zones=("B1", "B2", "B3"),
            main_wings=frozenset({"B2"}),
        ),
        BuildingSpec(
            "changan",
            "教学西楼C座",
            132,
            group="教西",
            letter="C",
            zones=("C1", "C2", "C3"),
            main_wings=frozenset({"C2"}),
        ),
        BuildingSpec("changan", "教学西楼D座", 133, group="教西", letter="D", main_wings=frozenset()),
    ),
    "youyi": (
        BuildingSpec("youyi", "研究生西馆", 123, explicit_aliases=("研西", "西馆", "研究生西馆")),
        BuildingSpec("youyi", "诚字楼", 125, explicit_aliases=("诚字", "诚字楼")),
    ),
}

_GROUP_ALIASES: dict[tuple[str, str], tuple[str, ...]] = {
    ("changan", "教东"): ("教东", "教学东楼", "东楼"),
    ("changan", "教西"): ("教西", "教学西楼", "西楼"),
}

_GROUP_SINGLE_PREFIXES: dict[tuple[str, str], tuple[str, ...]] = {
    ("changan", "教东"): ("教东", "东", "东楼", "教学东楼"),
    ("changan", "教西"): ("教西", "西", "西楼", "教学西楼"),
}

_GROUP_WING_GROUP_ALIASES: dict[tuple[str, str], tuple[tuple[str, ...], tuple[str, ...]]] = {
    ("changan", "教西"): (("教西大楼", "西楼大楼"), ("教西小楼", "西楼小楼")),
}


def _build_building_registries() -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, list[str]]],
    dict[str, dict[str, str]],
    dict[str, dict[str, tuple[str, str]]],
    dict[str, dict[str, list[tuple[str, str | None]]]],
    dict[tuple[str, str], frozenset[str]],
]:
    builtin_buildings: dict[str, list[dict[str, Any]]] = {}
    group_aliases: dict[str, dict[str, list[str]]] = {}
    single_aliases: dict[str, dict[str, str]] = {}
    zone_aliases: dict[str, dict[str, tuple[str, str]]] = {}
    zone_group_aliases: dict[str, dict[str, list[tuple[str, str | None]]]] = {}
    main_wing_zones: dict[tuple[str, str], frozenset[str]] = {}

    for ck, specs in BUILDING_SPECS.items():
        builtin_buildings[ck] = [{"name": s.official_name, "jwxt_id": s.jwxt_id} for s in specs]
        g_map: dict[str, list[str]] = {}
        s_map: dict[str, str] = {}
        z_map: dict[str, tuple[str, str]] = {}
        zg_map: dict[str, list[tuple[str, str | None]]] = {}

        by_group: dict[str, list[BuildingSpec]] = {}
        for spec in specs:
            if spec.group:
                by_group.setdefault(spec.group, []).append(spec)
            if spec.main_wings is not None:
                main_wing_zones[(ck, spec.official_name)] = spec.main_wings

            for alias in spec.explicit_aliases:
                s_map[alias.lower()] = spec.official_name
            s_map[spec.official_name.lower()] = spec.official_name

            if spec.group and spec.letter:
                prefixes = _GROUP_SINGLE_PREFIXES.get((ck, spec.group), (spec.group,))
                low_letter = spec.letter.lower()
                for pref in prefixes:
                    s_map[f"{pref}{low_letter}".lower()] = spec.official_name
                    s_map[f"{pref}{low_letter}座".lower()] = spec.official_name
                for zone_code in spec.zones:
                    low_z = zone_code.lower()
                    for pref in prefixes:
                        z_map[f"{pref}{low_z}".lower()] = (spec.official_name, zone_code)

        for grp, grp_specs in by_group.items():
            names = [s.official_name for s in grp_specs]
            for alias in _GROUP_ALIASES.get((ck, grp), (grp,)):
                g_map[alias] = list(names)

            wing_names = _GROUP_WING_GROUP_ALIASES.get((ck, grp))
            if wing_names:
                main_aliases, side_aliases = wing_names
                main_targets: list[tuple[str, str | None]] = []
                side_targets: list[tuple[str, str | None]] = []
                for spec in grp_specs:
                    if spec.main_wings is None:
                        continue
                    if not spec.main_wings:
                        main_targets.append((spec.official_name, None))
                    else:
                        for z in spec.zones:
                            if z in spec.main_wings:
                                main_targets.append((spec.official_name, z))
                            else:
                                side_targets.append((spec.official_name, z))
                for alias in main_aliases:
                    zg_map[alias] = list(main_targets)
                for alias in side_aliases:
                    zg_map[alias] = list(side_targets)

        group_aliases[ck] = g_map
        single_aliases[ck] = s_map
        zone_aliases[ck] = z_map
        zone_group_aliases[ck] = zg_map

    return (
        builtin_buildings,
        group_aliases,
        single_aliases,
        zone_aliases,
        zone_group_aliases,
        main_wing_zones,
    )


(
    BUILTIN_BUILDINGS,
    BUILDING_GROUP_ALIASES,
    BUILDING_SINGLE_ALIASES,
    BUILDING_ZONE_ALIASES,
    BUILDING_ZONE_GROUP_ALIASES,
    MAIN_WING_ZONES,
) = _build_building_registries()

BUILTIN_SCHEDULES: dict[str, dict[str, Any]] = {
    "changan": {
        "startDate": None,
        "changeMonth": None,
        "changeDayOfMonth": None,
        "courseUnits": [
            {"value": "1", "name": "第一节", "time": "08:30-09:15", "changeTime": "00:00-00:00", "dayPart": "MORNING"},
            {"value": "2", "name": "第二节", "time": "09:25-10:10", "changeTime": "00:00-00:00", "dayPart": "MORNING"},
            {"value": "3", "name": "第三节", "time": "10:30-11:15", "changeTime": "00:00-00:00", "dayPart": "MORNING"},
            {"value": "4", "name": "第四节", "time": "11:25-12:10", "changeTime": "00:00-00:00", "dayPart": "MORNING"},
            {"value": "5", "name": "第五节（中午）", "time": "12:20-13:05", "changeTime": "00:00-00:00", "dayPart": "NOON"},
            {"value": "6", "name": "第六节（中午）", "time": "13:05-13:50", "changeTime": "00:00-00:00", "dayPart": "NOON"},
            {"value": "7", "name": "第七节", "time": "14:00-14:45", "changeTime": "00:00-00:00", "dayPart": "AFTERNOON"},
            {"value": "8", "name": "第八节", "time": "14:55-15:40", "changeTime": "00:00-00:00", "dayPart": "AFTERNOON"},
            {"value": "9", "name": "第九节", "time": "16:00-16:45", "changeTime": "00:00-00:00", "dayPart": "AFTERNOON"},
            {"value": "10", "name": "第十节", "time": "16:55-17:40", "changeTime": "00:00-00:00", "dayPart": "AFTERNOON"},
            {"value": "11", "name": "第十一节", "time": "19:00-19:45", "changeTime": "00:00-00:00", "dayPart": "EVENING"},
            {"value": "12", "name": "第十二节", "time": "19:55-20:40", "changeTime": "00:00-00:00", "dayPart": "EVENING"},
            {"value": "13", "name": "第十三节", "time": "20:40-21:25", "changeTime": "00:00-00:00", "dayPart": "EVENING"},
        ],
    },
    "youyi": {
        "startDate": None,
        "changeMonth": None,
        "changeDayOfMonth": None,
        "courseUnits": [
            {"value": "1", "name": "第一节", "time": "08:00-08:50", "changeTime": "08:00-08:50", "dayPart": "MORNING"},
            {"value": "2", "name": "第二节", "time": "09:00-09:50", "changeTime": "09:00-09:50", "dayPart": "MORNING"},
            {"value": "3", "name": "第三节", "time": "10:10-11:00", "changeTime": "10:10-11:00", "dayPart": "MORNING"},
            {"value": "4", "name": "第四节", "time": "11:10-12:00", "changeTime": "11:10-12:00", "dayPart": "MORNING"},
            {"value": "5", "name": "第五节（中午）", "time": "12:10-12:50", "changeTime": "12:10-12:50", "dayPart": "NOON"},
            {"value": "6", "name": "第六节（中午）", "time": "13:10-13:50", "changeTime": "13:10-13:50", "dayPart": "NOON"},
            {"value": "7", "name": "第七节", "time": "14:00-14:50", "changeTime": "14:30-15:20", "dayPart": "AFTERNOON"},
            {"value": "8", "name": "第八节", "time": "15:00-15:50", "changeTime": "15:30-16:20", "dayPart": "AFTERNOON"},
            {"value": "9", "name": "第九节", "time": "16:10-17:00", "changeTime": "16:40-17:30", "dayPart": "AFTERNOON"},
            {"value": "10", "name": "第十节", "time": "17:10-18:00", "changeTime": "17:40-18:30", "dayPart": "AFTERNOON"},
            {"value": "11", "name": "第十一节", "time": "19:00-19:50", "changeTime": "19:30-20:20", "dayPart": "EVENING"},
            {"value": "12", "name": "第十二节", "time": "20:00-20:50", "changeTime": "20:30-21:20", "dayPart": "EVENING"},
            {"value": "13", "name": "第十三节", "time": "21:00-21:50", "changeTime": "21:30-22:20", "dayPart": "EVENING"},
        ],
    },
}

# Applied at prefix boundary before join_key/canonical_name derivation for upstream data and CLI input.
ROOM_NAME_PREFIX_FIXES: dict[str, tuple[tuple[str, str], ...]] = {
    "changan": (
        ("教学东楼", "教东"),
        ("教学西楼", "教西"),
    ),
    "youyi": (
        ("诚子楼", "诚字楼"),
    ),
}

# Checked against raw names (including parenthesized remarks); parentheses alone never exclude a room.
NON_STUDY_PURPOSE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("行政/办公", ("注册中心", "办公室", "会议室")),
    ("实验室", ("实验室", "实验中心", "分析测试中心")),
    ("操作/机房", ("操作间", "机房", "微机室", "语音室", "演播室", "控制室", "设备室", "准备室", "仪器室")),
    ("艺术专用室", ("琴房", "画室")),
    ("报告厅", ("报告厅",)),
    ("专项学院教室", ("玛丽",)),
    ("体验/展馆", ("体验馆", "展览馆", "展厅")),
)

_PAREN_RE = re.compile(r"[（(]([^（）()]+)[）)]")
_DOOR_NUM_RE = re.compile(r"(?<!\d)([1-9]\d{2,3})(?!\d)")
_ROOM_ZONE_RE = re.compile(r"([A-Z]\d)-")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


@dataclass(frozen=True, slots=True)
class UnitSlot:
    unit: int
    name: str
    start_str: str
    end_str: str
    start_min: int
    end_min: int
    is_noon: bool
    day_part: str


@dataclass(frozen=True, slots=True)
class ParsedRoomName:
    raw_name: str
    canonical_name: str
    join_key: str
    floor: int | None
    zone: str | None
    tags: list[str]
    non_study: bool
    non_study_reason: str | None


@dataclass(frozen=True, slots=True)
class ResolvedRoomIdentity:
    join_key: str
    canonical_name: str
    floor: int | None
    zone: str | None
    wing_prio: int
    wing: str | None
    tags: list[str]
    non_study: bool
    non_study_reason: str | None


@dataclass(frozen=True, slots=True)
class QueryWindow:
    mode: str  # "units" | "now" | "time_range" | "no_overlapping_units" | "after_last_unit" | "truncated_after_last_unit"
    target_units: list[int]
    lookahead_units: list[int]
    is_explicit_noon: bool
    short_circuit: bool
    metadata: dict[str, Any]
    warnings: list[str]


def normalize_campus(raw: str | None, default_campus: str = "changan") -> str:
    if not raw or not raw.strip():
        return default_campus if default_campus in CAMPUS_DISPLAY else "changan"
    key = CAMPUS_ALIASES.get(raw.strip().lower())
    if key is None:
        raise InvalidArgsError(
            f"无法识别的校区名称：{raw!r}。",
            hint="请使用 长安 / 友谊（或 changan / youyi）。",
            stage="arg_parse",
        )
    return key


def infer_campus_key(raw: str | None) -> str | None:
    """Best-effort campus key inference from station/location text (e.g. '长安校区南门' -> 'changan')."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    low = raw.strip().lower()
    exact = CAMPUS_ALIASES.get(low)
    if exact is not None:
        return exact
    if "长安" in raw or "changan" in low:
        return "changan"
    if "友谊" in raw or "youyi" in low:
        return "youyi"
    return None


def parse_target_date(raw: str | None, *, today: date) -> date:
    if not raw or raw.strip().lower() in ("today", "今天"):
        return today
    low = raw.strip().lower()
    if low in ("tomorrow", "明天"):
        return today + timedelta(days=1)
    if low in ("after_tomorrow", "后天"):
        return today + timedelta(days=2)
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        raise InvalidArgsError(
            "日期格式无效。",
            hint="请使用 today、tomorrow、after_tomorrow（或 今天/明天/后天）或 YYYY-MM-DD（如 2026-11-28）。",
            stage="arg_parse",
        ) from None


def parse_hhmm(raw: str) -> int:
    m = _TIME_RE.match(raw.strip())
    if not m:
        raise InvalidArgsError(
            "时间格式无效。",
            hint="请使用 24 小时制 HH:MM（如 14:30、21:00）。",
            stage="arg_parse",
        )
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh == 24 and mm == 0:
        return 24 * 60
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise InvalidArgsError(
            "时间超出有效范围（00:00–23:59）。",
            hint="请使用 24 小时制 HH:MM（如 14:30、21:00）。",
            stage="arg_parse",
        )
    return hh * 60 + mm


def fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _try_parse_time_range(raw: Any) -> tuple[int, int] | None:
    """Parse an upstream `HH:MM-HH:MM` slot range without raising CLI InvalidArgsError."""
    if not isinstance(raw, str) or "-" not in raw:
        return None
    s_str, e_str = (x.strip() for x in raw.split("-", 1))
    try:
        s_min = parse_hhmm(s_str)
        e_min = parse_hhmm(e_str)
    except InvalidArgsError:
        return None
    return (s_min, e_min) if s_min < e_min else None


def resolve_effective_schedule(
    schedule_raw: dict[str, Any],
    target_date: date,
) -> list[UnitSlot]:
    """Apply official `reGetUnits()` season switching logic (never hardcodes 5/1 or 10/1)."""
    change_month = schedule_raw.get("changeMonth")
    change_day = schedule_raw.get("changeDayOfMonth")
    start_date_str = schedule_raw.get("startDate")

    use_change = False
    if (
        isinstance(change_month, int)
        and isinstance(change_day, int)
        and 1 <= change_month <= 12
        and 1 <= change_day <= 31
    ):
        if isinstance(start_date_str, str) and start_date_str:
            try:
                sd = date.fromisoformat(start_date_str[:10])
                sw_year = sd.year if (change_month, change_day) >= (sd.month, sd.day) else sd.year + 1
                switch_date = date(sw_year, change_month, change_day)
                use_change = target_date >= switch_date
            except ValueError:
                use_change = (target_date.month, target_date.day) >= (change_month, change_day)
        else:
            use_change = (target_date.month, target_date.day) >= (change_month, change_day)

    raw_units = schedule_raw.get("courseUnits") or []
    slots: list[UnitSlot] = []
    for item in raw_units:
        if not isinstance(item, dict):
            continue
        val_raw = item.get("value")
        if isinstance(val_raw, bool):
            continue
        try:
            u_num = int(str(val_raw))
        except (TypeError, ValueError):
            continue
        if u_num < 1:
            continue
        name = str(item.get("name") or f"第{u_num}节")
        day_part = str(item.get("dayPart") or "")
        t_str = str(item.get("time") or "")
        c_str = str(item.get("changeTime") or "")
        chosen = c_str if (use_change and c_str and c_str != "00:00-00:00") else t_str
        parsed_range = _try_parse_time_range(chosen)
        if parsed_range is None:
            continue
        s_min, e_min = parsed_range
        is_noon = u_num in (5, 6) or ("中午" in name) or (day_part.upper() == "NOON")
        slots.append(
            UnitSlot(
                unit=u_num,
                name=name,
                start_str=fmt_hhmm(s_min),
                end_str=fmt_hhmm(e_min),
                start_min=s_min,
                end_min=e_min,
                is_noon=is_noon,
                day_part=day_part,
            )
        )
    slots.sort(key=lambda s: s.unit)
    if not slots:
        raise UpstreamError("校区作息表为空或时间格式无效，无法换算节次。", stage="compute")
    return slots


def parse_units_arg(raw: str) -> list[int]:
    """Parse `--units 7-13` or `--units 1,2,7-9` into sorted unique ints in 1..13."""
    units: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        if "-" in p:
            pieces = p.split("-")
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise InvalidArgsError("节次范围格式无效。", hint="示例：--units 7-13 或 --units 5-6。", stage="arg_parse")
            lo, hi = int(pieces[0].strip()), int(pieces[1].strip())
            if lo > hi or lo < 1 or hi > 13:
                raise InvalidArgsError("节次范围须在 1–13 之间且起始不大于结束。", hint="示例：--units 7-13。", stage="arg_parse")
            units.update(range(lo, hi + 1))
        elif p.isdigit():
            u = int(p)
            if not (1 <= u <= 13):
                raise InvalidArgsError("节次编号须在 1–13 之间。", hint="示例：--units 7-13。", stage="arg_parse")
            units.add(u)
        else:
            raise InvalidArgsError("节次参数格式无效。", hint="示例：--units 7-13 或 --units 5,6。", stage="arg_parse")
    if not units:
        raise InvalidArgsError("未解析到任何有效节次。", hint="示例：--units 7-13。", stage="arg_parse")
    return sorted(units)


def parse_ordered_floors(raw: str | None) -> list[int]:
    """Parse floor specification preserving user input order and deduplicating (e.g. `3,2` -> `[3, 2]`, `2-3` -> `[2, 3]`)."""
    if not raw or not raw.strip():
        return []
    floors: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        if "-" in p:
            pieces = p.split("-")
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise InvalidArgsError("楼层范围格式无效。", hint="示例：--floor 1-3 或 --floor 2。", stage="arg_parse")
            lo, hi = int(pieces[0].strip()), int(pieces[1].strip())
            if lo > hi or lo < 1 or hi > 30:
                raise InvalidArgsError("楼层范围无效。", hint="示例：--floor 1-3。", stage="arg_parse")
            for val in range(lo, hi + 1):
                if val not in seen:
                    seen.add(val)
                    floors.append(val)
        elif p.isdigit():
            val = int(p)
            if not (1 <= val <= 30):
                raise InvalidArgsError("楼层编号无效。", hint="示例：--floor 2。", stage="arg_parse")
            if val not in seen:
                seen.add(val)
                floors.append(val)
        else:
            raise InvalidArgsError("楼层参数格式无效。", hint="示例：--floor 1-3 或 --floor 2。", stage="arg_parse")
    return floors


def parse_floor_arg(raw: str | None) -> set[int] | None:
    ordered = parse_ordered_floors(raw)
    return set(ordered) if ordered else None


def parse_floor_from_room_name(base_name: str) -> int | None:
    """Extract floor from trailing 3-digit door number; never uses upstream `floor`."""
    search_targets = [base_name.rsplit("-", 1)[-1], base_name] if "-" in base_name else [base_name]
    for segment in search_targets:
        matches = _DOOR_NUM_RE.findall(segment)
        if not matches:
            continue
        num = matches[-1]
        if len(num) == 3:
            return int(num[0])
        if len(num) == 4:
            top = int(num[:2])
            if 10 <= top <= 30:
                return top
            return None
    return None


def _ascii_upper(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xFF21 <= code <= 0xFF3A or 0xFF41 <= code <= 0xFF5A:
            ch = chr(code - 0xFEE0)
        elif 0xFF10 <= code <= 0xFF19:
            ch = chr(code - 0xFEE0)
        out.append(ch.upper() if ch.isascii() else ch)
    return "".join(out)


def apply_room_name_fixes(campus_key: str, text: str) -> str:
    """Apply declarative prefix unification and typo corrections before key/display derivation."""
    for wrong, right in ROOM_NAME_PREFIX_FIXES.get(campus_key, ()):
        if text.startswith(wrong):
            return right + text[len(wrong):]
    return text


def classify_non_study_purpose(
    raw_names: Sequence[str],
    *,
    experiment: bool | None = None,
) -> tuple[bool, str | None]:
    """Classify non-study venues symmetrically across raw names and optional jwxt `experiment` flag."""
    valid_names = [n for n in raw_names if n]
    for reason, keywords in NON_STUDY_PURPOSE_RULES:
        for name in valid_names:
            if any(kw in name for kw in keywords):
                return True, reason
    if experiment is True:
        return True, "实验室"
    return False, None


def extract_room_zone(display_name: str) -> str | None:
    """Extract sub-building wing/zone code (e.g., `教西B2-301` -> `'B2'`, `教东D1-102` -> `'D1'`)."""
    m = _ROOM_ZONE_RE.search(_ascii_upper(display_name))
    return m.group(1) if m else None


def parse_room_name(
    campus_key: str,
    raw_name: str,
) -> ParsedRoomName:
    """Parse an upstream or user-entered room name into canonical name, in-memory join_key, floor, zone, tags, and purpose."""
    cleaned_raw = raw_name.strip()
    tags = [m.strip() for m in _PAREN_RE.findall(cleaned_raw) if m.strip()]
    base_name = _PAREN_RE.sub("", cleaned_raw).strip()
    base_ascii = _ascii_upper(base_name)
    fixed_base = apply_room_name_fixes(campus_key, base_ascii)

    floor = parse_floor_from_room_name(fixed_base)
    zone = extract_room_zone(fixed_base)
    non_study, non_study_reason = classify_non_study_purpose([cleaned_raw])

    canonical_compact = re.sub(r"[\s\-_]+", "", fixed_base)
    if re.search(r"\d-\d", fixed_base):
        canonical_name = re.sub(r"\s+", "", fixed_base)
    else:
        canonical_name = canonical_compact

    return ParsedRoomName(
        raw_name=cleaned_raw,
        canonical_name=canonical_name or cleaned_raw,
        join_key=f"{campus_key}:{canonical_compact}",
        floor=floor,
        zone=zone,
        tags=tags,
        non_study=non_study,
        non_study_reason=non_study_reason,
    )


def resolve_symmetric_room_identity(
    campus_key: str,
    building: str,
    raw_names: Sequence[str | None],
    *,
    experiment: bool | None = None,
) -> ResolvedRoomIdentity:
    """Resolve room identity symmetrically across multiple upstream raw names (zone/tags/non-study union)."""
    valid_raws = [rn.strip() for rn in raw_names if isinstance(rn, str) and rn.strip()]
    if not valid_raws:
        raise ValueError("resolve_symmetric_room_identity requires at least one non-empty raw name")

    parsed_list = [parse_room_name(campus_key, rn) for rn in valid_raws]
    # Prefer any candidate with an explicit zone so `教西B2-301` symmetrically corrects unhyphenated `教西B2301`.
    zoned = next((p for p in parsed_list if p.zone is not None), None)
    if zoned is not None:
        zone = zoned.zone
        floor = zoned.floor
        canonical_name = zoned.canonical_name
    else:
        zone = None
        floor = next((p.floor for p in parsed_list if p.floor is not None), None)
        canonical_name = parsed_list[0].canonical_name

    tags: list[str] = []
    seen_tags: set[str] = set()
    for p in parsed_list:
        for t in p.tags:
            if t not in seen_tags:
                seen_tags.add(t)
                tags.append(t)

    non_study, non_study_reason = classify_non_study_purpose(valid_raws, experiment=experiment)
    return ResolvedRoomIdentity(
        join_key=parsed_list[0].join_key,
        canonical_name=canonical_name,
        floor=floor,
        zone=zone,
        wing_prio=wing_priority(campus_key, building, zone),
        wing=wing_label(campus_key, building, zone),
        tags=tags,
        non_study=non_study,
        non_study_reason=non_study_reason,
    )


def natural_sort_key(text: str) -> tuple[Any, ...]:
    parts = _NATURAL_SPLIT_RE.split(text)
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts if p)


def wing_priority(campus_key: str, building: str, zone: str | None) -> int:
    """Return 0 for main wing (大楼) or neutral buildings, 1 for known side wing (小楼), 2 for unzoned."""
    spec = MAIN_WING_ZONES.get((campus_key, building))
    if spec is None or not spec:
        return 0
    if zone is None:
        return 2
    return 0 if (zone in spec) else 1


def wing_label(campus_key: str, building: str, zone: str | None) -> str | None:
    """Return `'main'` / `'side'` for classified wings in MAIN_WING_ZONES, or None if neutral/unzoned."""
    spec = MAIN_WING_ZONES.get((campus_key, building))
    if spec is None:
        return None
    if not spec:
        return "main"
    if zone is None:
        return None
    return "main" if (zone in spec) else "side"


def default_campus_building_names(campus_key: str) -> list[str]:
    return [s.official_name for s in BUILDING_SPECS.get(campus_key, ())]


def resolve_building_targets(
    campus_key: str,
    raw_buildings: str | list[str] | None,
    available_buildings: Sequence[str] | None = None,
    default_buildings: list[str] | None = None,
) -> tuple[list[str], dict[str, set[str]], list[str]]:
    """Resolve building and sub-zone aliases into `(physical_buildings, zone_filters, canonical_targets)`."""
    available = [str(b) for b in available_buildings] if available_buildings else default_campus_building_names(campus_key)
    available_set = set(available)

    tokens: list[str] = []
    if isinstance(raw_buildings, str) and raw_buildings.strip():
        tokens = [t.strip() for t in re.split(r"[,，]+", raw_buildings) if t.strip()]
    elif isinstance(raw_buildings, list) and raw_buildings:
        tokens = [str(t).strip() for t in raw_buildings if str(t).strip()]
    elif default_buildings:
        tokens = [str(t).strip() for t in default_buildings if str(t).strip()]
    else:
        return list(available), {}, list(available)

    group_map = BUILDING_GROUP_ALIASES.get(campus_key, {})
    single_map = BUILDING_SINGLE_ALIASES.get(campus_key, {})
    zone_map = BUILDING_ZONE_ALIASES.get(campus_key, {})
    zone_group_map = BUILDING_ZONE_GROUP_ALIASES.get(campus_key, {})

    physical_order: list[str] = []
    physical_seen: set[str] = set()
    whole_buildings: set[str] = set()
    zone_sets: dict[str, set[str]] = {}
    canonical_targets: list[str] = []
    canonical_seen: set[str] = set()

    def _add_target(bldg: str, zone: str | None) -> None:
        if bldg not in available_set:
            return
        if bldg not in physical_seen:
            physical_seen.add(bldg)
            physical_order.append(bldg)
        if zone is None:
            whole_buildings.add(bldg)
            zone_sets.pop(bldg, None)
            canon = bldg
        else:
            if bldg not in whole_buildings:
                zone_sets.setdefault(bldg, set()).add(zone)
            canon = f"{bldg}:{zone}"
        if canon not in canonical_seen:
            canonical_seen.add(canon)
            canonical_targets.append(canon)

    for tok in tokens:
        if ":" in tok:
            b_part, z_part = tok.split(":", 1)
            z_norm = _ascii_upper(z_part.strip())
            if b_part in available_set and z_norm:
                _add_target(b_part, z_norm)
                continue

        low = _ascii_upper(tok).lower()
        if tok in available_set:
            _add_target(tok, None)
        elif tok in zone_group_map:
            for b, z in zone_group_map[tok]:
                _add_target(b, z)
        elif low in zone_map and zone_map[low][0] in available_set:
            b, z = zone_map[low]
            _add_target(b, z)
        elif tok in group_map:
            for b in group_map[tok]:
                _add_target(b, None)
        elif low in single_map and single_map[low] in available_set:
            _add_target(single_map[low], None)
        else:
            substr_matches = [b for b in available if low in b.lower()]
            if len(substr_matches) == 1:
                _add_target(substr_matches[0], None)
            elif len(substr_matches) > 1:
                raise AmbiguousTargetError(
                    f"教学楼名称「{tok}」在{CAMPUS_DISPLAY[campus_key]}存在多个候选匹配。",
                    hint="请指定更具体的教学楼名称（如 教西D 或 教东A）。",
                    stage="arg_parse",
                    candidates=substr_matches,
                )
            else:
                raise InvalidArgsError(
                    f"在{CAMPUS_DISPLAY[campus_key]}未找到教学楼「{tok}」。",
                    hint=f"可选教学楼：{', '.join(available)}。",
                    stage="arg_parse",
                )

    cleaned_canonical = [
        c for c in canonical_targets if not (":" in c and c.split(":", 1)[0] in whole_buildings)
    ]
    return physical_order, zone_sets, cleaned_canonical
