"""Unit tests for room normalization, season switching, time windows, noon rules, pool C, and single-split relays."""

from __future__ import annotations

from datetime import date

import pytest

from nwpu_campus.campus import (
    BUILTIN_SCHEDULES,
    extract_room_zone,
    parse_room_name,
    resolve_building_targets,
    resolve_symmetric_room_identity,
    resolve_effective_schedule,
    wing_label,
    wing_priority,
)
from nwpu_campus.errors import AmbiguousTargetError, InvalidArgsError
from nwpu_campus.rooms_clean import (
    RoomRecord,
    clean_entry_a_day_rows,
    clean_entry_a_weeks,
    extract_raw_entry_a_day_rows,
    extract_raw_entry_a_weeks,
)
from nwpu_campus.rooms_compute import (
    compute_zero_match_certainty,
    evaluate_free_rooms,
    resolve_query_window,
)
from tests.conftest import dt_campus


def test_room_name_normalization_and_floor_parsing() -> None:
    # Zone-prefixed rooms parse trailing 3-digit door number (not `B1-201` -> floor 1)
    r1 = parse_room_name("changan", "教西B1-201")
    assert r1.floor == 2
    assert r1.join_key == "changan:教西B1201"
    assert r1.non_study is False

    r2 = parse_room_name("changan", "教东D2-502")
    assert r2.floor == 5
    assert r2.zone == "D2"

    r3_a = parse_room_name("changan", "教西D-301")
    r3_b = parse_room_name("changan", "教西D301")
    r3_c = parse_room_name("changan", "教学西楼D301")
    assert r3_a.join_key == r3_b.join_key == r3_c.join_key == "changan:教西D301"
    assert r3_a.canonical_name == r3_c.canonical_name == "教西D301"
    assert r3_a.floor == 3

    # Prefix unification & typo fixes applied before key/display derivation
    r_hall = parse_room_name("changan", "教学东楼A110（报告厅）")
    assert r_hall.canonical_name == "教东A110"
    assert r_hall.join_key == "changan:教东A110"
    assert r_hall.tags == ["报告厅"]
    assert r_hall.non_study is True
    assert r_hall.non_study_reason == "报告厅"

    r_typo = parse_room_name("youyi", "诚子楼404")
    assert r_typo.canonical_name == "诚字楼404"
    assert r_typo.join_key == "youyi:诚字楼404"
    assert r_typo.floor == 4
    assert r_typo.non_study is False

    r4 = parse_room_name("changan", "教东A108（玛丽）")
    assert r4.floor == 1
    assert r4.tags == ["玛丽"]
    assert r4.join_key == "changan:教东A108"
    assert r4.non_study is True
    assert r4.non_study_reason == "专项学院教室"

    r5 = parse_room_name("changan", "教东A106操作间MS")
    assert r5.floor == 1
    assert r5.non_study is True
    assert r5.non_study_reason == "操作/机房"

    # Parentheses alone NEVER blindly exclude a regular classroom
    r_smart = parse_room_name("changan", "教西D101（智慧教室）")
    assert r_smart.canonical_name == "教西D101"
    assert r_smart.tags == ["智慧教室"]
    assert r_smart.non_study is False
    assert r_smart.non_study_reason is None

    r6 = parse_room_name("youyi", "研西报告厅")
    assert r6.floor is None
    assert r6.non_study is True
    assert r6.non_study_reason == "报告厅"


def test_building_aliases_and_ambiguity_exit_12() -> None:
    assert resolve_building_targets("changan", "教西", None)[0] == ["教学西楼A座", "教学西楼B座", "教学西楼C座", "教学西楼D座"]
    assert resolve_building_targets("changan", "教西D,教东A", None)[0] == ["教学西楼D座", "教学东楼A座"]

    with pytest.raises(AmbiguousTargetError) as exc_info:
        resolve_building_targets("changan", "A座", None)
    assert exc_info.value.exit_code == 12
    assert set(exc_info.value.candidates) == {"教学东楼A座", "教学西楼A座"}


def test_official_season_switching_follows_room_free_js() -> None:
    # When changeMonth/changeDayOfMonth are non-null, switch on/after that date; when null, stay on `time`
    sched_spring = dict(BUILTIN_SCHEDULES["youyi"], startDate="2026-02-23", changeMonth=5, changeDayOfMonth=1)
    before = {s.unit: (s.start_str, s.end_str) for s in resolve_effective_schedule(sched_spring, date(2026, 4, 30))}
    after = {s.unit: (s.start_str, s.end_str) for s in resolve_effective_schedule(sched_spring, date(2026, 5, 1))}
    assert before[7] == ("14:00", "14:50")
    assert after[7] == ("14:30", "15:20")

    sched_null = dict(BUILTIN_SCHEDULES["youyi"], startDate="2026-08-31", changeMonth=None, changeDayOfMonth=None)
    fall_oct = {s.unit: (s.start_str, s.end_str) for s in resolve_effective_schedule(sched_null, date(2026, 10, 5))}
    assert fall_oct[7] == ("14:00", "14:50")


def test_time_window_half_open_boundaries_and_empty_short_circuit() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    yy_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["youyi"], date(2026, 11, 28))

    # Reverse and zero-length intervals reject before intersection
    with pytest.raises(InvalidArgsError):
        resolve_query_window(ca_sched, start_time_arg="14:30", end_time_arg="14:30", now_dt=dt_campus(2026, 11, 28, 14, 0), target_date=date(2026, 11, 28))
    with pytest.raises(InvalidArgsError):
        resolve_query_window(ca_sched, start_time_arg="15:00", end_time_arg="14:30", now_dt=dt_campus(2026, 11, 28, 14, 0), target_date=date(2026, 11, 28))

    # 12:15 comparison: Changan snaps from break to unit 5 (earliest 12:20), Youyi is in progress in unit 5 (earliest 12:15)
    w_ca_1215 = resolve_query_window(ca_sched, use_now=True, now_dt=dt_campus(2026, 11, 28, 12, 15), target_date=date(2026, 11, 28))
    w_yy_1215 = resolve_query_window(yy_sched, use_now=True, now_dt=dt_campus(2026, 11, 28, 12, 15), target_date=date(2026, 11, 28))
    assert w_ca_1215.metadata["snapped_from_break"] is True
    assert w_ca_1215.metadata["earliest_confirmed_time"] == "12:20"
    assert w_ca_1215.target_units == [5, 6, 7]
    assert w_yy_1215.metadata["snapped_from_break"] is False
    assert w_yy_1215.metadata["earliest_confirmed_time"] == "12:15"

    # Exactly 13:50 snaps to unit 7 (is_noon=False) on both campuses
    for sched in (ca_sched, yy_sched):
        w_1350 = resolve_query_window(sched, use_now=True, now_dt=dt_campus(2026, 11, 28, 13, 50), target_date=date(2026, 11, 28))
        assert w_1350.target_units == [7]
        assert w_1350.metadata["is_noon"] is False

    # Pure break 12:12-12:18 on Changan -> short-circuit empty window
    w_break = resolve_query_window(ca_sched, start_time_arg="12:12", end_time_arg="12:18", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    assert w_break.short_circuit is True
    assert w_break.mode == "no_overlapping_units"
    assert w_break.target_units == []

    # 12:12-12:20 half-open excludes unit 5 starting at 12:20; 12:12-12:30 includes unit 5 with earliest 12:20
    w_edge = resolve_query_window(ca_sched, start_time_arg="12:12", end_time_arg="12:20", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    assert w_edge.short_circuit is True
    w_cross = resolve_query_window(ca_sched, start_time_arg="12:12", end_time_arg="12:30", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    assert w_cross.target_units == [5]
    assert w_cross.metadata["earliest_confirmed_time"] == "12:20"

    # Exactly 21:25 and 21:30 bare --now on Changan -> short-circuit after_last_unit
    for hm in ((21, 25), (21, 30)):
        w_late = resolve_query_window(ca_sched, use_now=True, now_dt=dt_campus(2026, 11, 28, hm[0], hm[1]), target_date=date(2026, 11, 28))
        assert w_late.short_circuit is True
        assert w_late.mode == "after_last_unit"


def _mk_room(
    name: str,
    free_units: set[int],
    *,
    building: str = "教学西楼D座",
    floor: int | None = 3,
    seats: int | None = 120,
    enabled: bool | None = True,
    virtual: bool | None = False,
    stale: bool = False,
    status: str = "ok",
    degraded: bool = False,
) -> RoomRecord:
    return RoomRecord(
        room_key=f"changan:{name}",
        display_name=name,
        building=building,
        floor=floor,
        seats_for_lesson=seats,
        enabled=enabled,
        virtual=virtual,
        non_study=False,
        non_study_reason=None,
        tags=[],
        status=status,
        free_units=free_units,
        stale=stale,
        data_fetched_at="2026-11-28T12:00:00+08:00",
        metadata_degraded=degraded,
    )


def test_evening_truncation_2100_to_2200_respects_explicit_min_units() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(
        ca_sched,
        start_time_arg="21:00",
        end_time_arg="22:00",
        now_dt=dt_campus(2026, 11, 28, 20, 30),
        target_date=date(2026, 11, 28),
    )
    assert w.mode == "truncated_after_last_unit"
    assert w.metadata["latest_confirmable_time"] == "21:25"
    assert w.target_units == [13]

    records = [_mk_room("教西D301", {11, 12, 13})]

    # Omitted --min-continuous-units: rooms=[] (cannot confirm past 21:25), partial_rooms includes D301 with confirmed_until
    res_default = evaluate_free_rooms(records, ca_sched, w, min_continuous_units=2, min_continuous_units_explicit=False)
    assert res_default["rooms"] == []
    assert len(res_default["partial_rooms"]) == 1
    assert res_default["partial_rooms"][0]["confirmed_until"] == "21:25"
    assert (
        compute_zero_match_certainty(
            query_window_mode=w.mode, covered_count=1, requested_count=1, stale_building_count=0, unknown_excluded_count=0
        )
        == "no_confirmed_match"
    )

    # Explicit --min-continuous-units 3: strictly respected -> partial_rooms=[]
    res_strict = evaluate_free_rooms(records, ca_sched, w, min_continuous_units=3, min_continuous_units_explicit=True)
    assert res_strict["rooms"] == []
    assert res_strict["partial_rooms"] == []


def test_noon_rules_at_1320() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    now_1320 = dt_campus(2026, 11, 28, 13, 20)
    records = [
        _mk_room("教西D101", {6, 7, 8, 9}),  # 甲: unit 5 occupied, 6-9 free
        _mk_room("教西D102", {5, 7, 8, 9}),  # 乙: unit 6 occupied, 7-9 free
        _mk_room("教西D103", {5, 6}),        # 丙: only 5-6 free, 7 occupied
    ]

    # Bare --now: target [6, 7], lookahead [6..13]
    w_bare = resolve_query_window(ca_sched, use_now=True, now_dt=now_1320, target_date=date(2026, 11, 28))
    res_bare = evaluate_free_rooms(records, ca_sched, w_bare)
    assert [r["room"] for r in res_bare["rooms"]] == ["教西D101"]
    assert [r["room"] for r in res_bare["partial_rooms"]] == ["教西D102"]

    # --now --end-time 13:50: noon subset only, no afternoon lookahead
    w_now_end = resolve_query_window(ca_sched, use_now=True, end_time_arg="13:50", now_dt=now_1320, target_date=date(2026, 11, 28))
    w_explicit = resolve_query_window(ca_sched, start_time_arg="13:20", end_time_arg="13:50", now_dt=now_1320, target_date=date(2026, 11, 28))
    assert w_now_end == w_explicit

    res_end = evaluate_free_rooms(records, ca_sched, w_now_end)
    assert [r["room"] for r in res_end["rooms"]] == ["教西D101", "教西D103"]
    assert res_end["partial_rooms"] == []


def test_cross_noon_continuity_and_explicit_units_5_6() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    records = [
        _mk_room("教西D101", {4, 5, 6, 7}),  # 甲
        _mk_room("教西D102", {4, 5, 7}),     # 乙: unit 6 occupied breaks continuity!
        _mk_room("教西D103", {5, 6}),        # 丙: noon only
    ]

    w_4_7 = resolve_query_window(ca_sched, units_arg="4-7", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    res_4_7 = evaluate_free_rooms(records, ca_sched, w_4_7, min_continuous_units=2)
    assert [r["room"] for r in res_4_7["rooms"]] == ["教西D101"]
    assert res_4_7["partial_rooms"] == []

    w_5_6 = resolve_query_window(ca_sched, units_arg="5-6", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    res_5_6 = evaluate_free_rooms(records, ca_sched, w_5_6, min_continuous_units=2)
    assert [r["room"] for r in res_5_6["rooms"]] == ["教西D101", "教西D103"]


def test_entry_a_explicit_empty_occupied_vs_null_unknown() -> None:
    payload = {
        "success": True,
        "code": 200,
        "data": {
            "countMap": {
                "6": [
                    {"classroomName": "教西D-103", "unitList": [], "isIdle": False},
                    {"classroomName": "教西D-104", "unitList": None, "isIdle": False},
                    {"classroomName": "教西D-105", "unitList": ["7", "8"], "isIdle": True},
                ]
            }
        },
    }
    raw_days = extract_raw_entry_a_day_rows(payload, date(2026, 11, 23))
    sat_by_key = {row.join_key: row for row in clean_entry_a_day_rows("changan", raw_days["2026-11-28"])}
    assert sat_by_key["changan:教西D103"].status == "occupied"
    assert sat_by_key["changan:教西D103"].free_units == frozenset()
    assert sat_by_key["changan:教西D104"].status == "unknown"
    assert sat_by_key["changan:教西D105"].status == "ok"
    assert sat_by_key["changan:教西D105"].free_units == frozenset({7, 8})


def test_parse_entry_a_weeks_epoch_ms_format() -> None:
    payload = {
        "success": True,
        "code": 200,
        "data": [
            {"semesterName": "2026-20271", "weekOfSemester": 1, "startDay": 1786291200000, "endDay": 1786895999000},
            {"semesterName": "2026-20271", "weekOfSemester": 2, "startDay": 1786896000000, "endDay": 1787500799000},
        ],
    }
    weeks = clean_entry_a_weeks(extract_raw_entry_a_weeks(payload))
    assert weeks == [
        {"week_of_semester": 1, "start_date": "2026-08-10", "end_date": "2026-08-16", "semester_name": "2026-20271"},
        {"week_of_semester": 2, "start_date": "2026-08-17", "end_date": "2026-08-23", "semester_name": "2026-20271"},
    ]


def test_three_value_metadata_degradation_with_and_without_min_seats() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(ca_sched, units_arg="7-8", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))
    degraded_room = _mk_room("教西D301", {7, 8, 9}, seats=None, enabled=None, virtual=None, degraded=True)

    # Without --min-seats: degraded unknown seats stay allowed
    res_no_seats = evaluate_free_rooms([degraded_room], ca_sched, w)
    assert len(res_no_seats["rooms"]) == 1
    assert res_no_seats["rooms"][0]["seats_for_lesson"] is None
    assert res_no_seats["rooms"][0]["metadata_degraded"] is True
    assert res_no_seats["unknown_excluded_count"] == 0

    # With --min-seats 150: strictly excluded from pool C -> unknown_excluded_count=1 -> no_confirmed_match
    res_with_seats = evaluate_free_rooms([degraded_room], ca_sched, w, min_seats=150)
    assert res_with_seats["rooms"] == []
    assert res_with_seats["partial_rooms"] == []
    assert res_with_seats["relay_pairs"] == []
    assert res_with_seats["unknown_excluded_count"] == 1
    assert (
        compute_zero_match_certainty(
            query_window_mode=w.mode, covered_count=1, requested_count=1, stale_building_count=0, unknown_excluded_count=1
        )
        == "no_confirmed_match"
    )


def test_single_split_relay_rejects_two_switch_pseudo_relay_and_prefers_fresh_same_floor() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(ca_sched, units_arg="7-12", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))

    # Pseudo-relay: A covers {7,8,11,12}, B covers {9,10} -> union is 7..12 but requires A->B->A (2 switches) -> MUST REJECT!
    pseudo = [_mk_room("教西D101", {7, 8, 11, 12}), _mk_room("教西D102", {9, 10})]
    res_pseudo = evaluate_free_rooms(pseudo, ca_sched, w, min_continuous_units=2)
    assert res_pseudo["relay_pairs"] == []

    # True single-split relays: fresh same-floor pair must rank ahead of stale or cross-building pairs
    valid = [
        _mk_room("教西D201", {7, 8, 9}, building="教学西楼D座", floor=2, stale=False),
        _mk_room("教西D202", {10, 11, 12}, building="教学西楼D座", floor=2, stale=False),
        _mk_room("教西B201", {7, 8, 9}, building="教学西楼B座", floor=2, stale=True),
        _mk_room("教西B202", {10, 11, 12}, building="教学西楼B座", floor=2, stale=True),
    ]
    res_valid = evaluate_free_rooms(valid, ca_sched, w, min_continuous_units=2)
    assert len(res_valid["relay_pairs"]) >= 1
    top = res_valid["relay_pairs"][0]
    assert top["same_building"] is True
    assert top["same_floor"] is True
    assert top["any_stale"] is False
    assert top["switch_after_unit"] == 9
    assert top["switch_window"] == "16:45-16:55"
    assert top["first"]["room"] == "教西D201"
    assert top["second"]["room"] == "教西D202"


def test_truncated_after_last_unit_confirmed_bounds_match_room_actual_span() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], dt_campus(2026, 11, 28).date())

    # Truncated evening query with unit 13 occupied: confirmed_until stops at 20:40
    w1 = resolve_query_window(
        ca_sched,
        start_time_arg="18:00",
        end_time_arg="22:00",
        now_dt=dt_campus(2026, 11, 28, 17, 0),
        target_date=dt_campus(2026, 11, 28).date(),
    )
    assert w1.mode == "truncated_after_last_unit"
    assert w1.metadata["latest_confirmable_time"] == "21:25"
    res1 = evaluate_free_rooms([_mk_room("教西D301", {11, 12})], ca_sched, w1)
    assert res1["rooms"] == []
    assert len(res1["partial_rooms"]) == 1
    pr1 = res1["partial_rooms"][0]
    assert pr1["confirmed_from"] == "19:00"
    assert pr1["confirmed_until"] == "20:40"

    # Disjoint spans 14:00-22:00 (free 7-8 & 11-12)
    w2 = resolve_query_window(
        ca_sched,
        start_time_arg="14:00",
        end_time_arg="22:00",
        now_dt=dt_campus(2026, 11, 28, 13, 0),
        target_date=dt_campus(2026, 11, 28).date(),
    )
    res2 = evaluate_free_rooms([_mk_room("教西D302", {7, 8, 11, 12})], ca_sched, w2)
    assert len(res2["partial_rooms"]) == 1
    pr2 = res2["partial_rooms"][0]
    assert len(pr2["window_free_spans"]) == 2
    assert pr2["window_free_spans"][0]["start_unit"] == 7 and pr2["window_free_spans"][0]["end_unit"] == 8
    assert pr2["window_free_spans"][1]["start_unit"] == 11 and pr2["window_free_spans"][1]["end_unit"] == 12
    # confirmed_from/confirmed_until match the last qualifying span (19:00-20:40), preserving gap 9-10!
    assert pr2["confirmed_from"] == "19:00"
    assert pr2["confirmed_until"] == "20:40"


def test_west_building_zone_aliases_and_wing_priority() -> None:
    phys, zf, canon = resolve_building_targets("changan", "教西B2", None)
    assert phys == ["教学西楼B座"]
    assert zf == {"教学西楼B座": {"B2"}}
    assert canon == ["教学西楼B座:B2"]

    phys_main, zf_main, canon_main = resolve_building_targets("changan", "教西大楼", None)
    assert phys_main == ["教学西楼A座", "教学西楼B座", "教学西楼C座", "教学西楼D座"]
    assert zf_main == {"教学西楼B座": {"B2"}, "教学西楼C座": {"C2"}}
    assert canon_main == ["教学西楼A座", "教学西楼B座:B2", "教学西楼C座:C2", "教学西楼D座"]

    phys_side, zf_side, _ = resolve_building_targets("changan", "教西小楼", None)
    assert phys_side == ["教学西楼B座", "教学西楼C座"]
    assert zf_side == {"教学西楼B座": {"B1", "B3"}, "教学西楼C座": {"C1", "C3"}}

    # Combining zone + whole building lifts the zone restriction cleanly
    phys_lift, zf_lift, canon_lift = resolve_building_targets("changan", "教西B2,教西B", None)
    assert phys_lift == ["教学西楼B座"]
    assert zf_lift == {}
    assert canon_lift == ["教学西楼B座"]

    # Stored canonical config round-trip
    phys_rt, zf_rt, _ = resolve_building_targets("changan", None, None, default_buildings=["教学西楼B座:B2", "教学西楼D座"])
    assert phys_rt == ["教学西楼B座", "教学西楼D座"]
    assert zf_rt == {"教学西楼B座": {"B2"}}

    # East Building B/D zone aliases supported neutrally (no main/side wing priority!)
    phys_eb1, zf_eb1, canon_eb1 = resolve_building_targets("changan", "教东B1", None)
    assert phys_eb1 == ["教学东楼B座"]
    assert zf_eb1 == {"教学东楼B座": {"B1"}}
    assert canon_eb1 == ["教学东楼B座:B1"]
    phys_ed2, zf_ed2, canon_ed2 = resolve_building_targets("changan", "教东D2", None)
    assert phys_ed2 == ["教学东楼D座"]
    assert zf_ed2 == {"教学东楼D座": {"D2"}}
    assert canon_ed2 == ["教学东楼D座:D2"]

    # Wing extraction & declarative priority (West configured, East/Youyi neutral)
    assert extract_room_zone("教西B2-301") == "B2"
    assert wing_priority("changan", "教学西楼B座", "B2") == 0
    assert wing_label("changan", "教学西楼B座", "B2") == "main"
    assert wing_priority("changan", "教学西楼B座", "B1") == 1
    assert wing_label("changan", "教学西楼B座", "B1") == "side"
    assert wing_priority("changan", "教学西楼A座", None) == 0
    assert wing_label("changan", "教学西楼A座", None) == "main"
    assert wing_priority("changan", "教学东楼B座", "B1") == 0
    assert wing_label("changan", "教学东楼B座", "B1") is None
    assert wing_priority("changan", "教学东楼D座", "D2") == 0
    assert wing_label("changan", "教学东楼D座", "D2") is None


def test_small_room_exclusion_wing_ranking_preferred_floors_and_floor_summary() -> None:
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(ca_sched, units_arg="7-8", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))

    def _b_room(name: str, free: set[int], floor: int, seats: int | None, *, degraded: bool = False) -> RoomRecord:
        zone = extract_room_zone(name)
        return RoomRecord(
            room_key=f"changan:{name.replace('-', '')}",
            display_name=name,
            building="教学西楼B座",
            floor=floor,
            seats_for_lesson=seats,
            enabled=None if degraded else True,
            virtual=None if degraded else False,
            non_study=False,
            non_study_reason=None,
            tags=[],
            status="ok",
            free_units=free,
            stale=False,
            data_fetched_at="2026-11-28T12:00:00+08:00",
            metadata_degraded=degraded,
            zone=zone,
            wing_prio=wing_priority("changan", "教学西楼B座", zone),
            wing=wing_label("changan", "教学西楼B座", zone),
        )

    records = [
        _b_room("教西B2-302", {7, 8, 9, 10}, floor=3, seats=10),           # Q&A small room -> excluded by default
        _b_room("教西B2-401", {7, 8}, floor=4, seats=160),                 # B2 main
        _b_room("教西B2-201", {7, 8}, floor=2, seats=160),                 # B2 main
        _b_room("教西B2-301", {7, 8}, floor=3, seats=None, degraded=True), # B2 main, degraded unknown seats -> KEPT
        _b_room("教西B1-101", {7, 8, 9, 10, 11, 12, 13}, floor=1, seats=80),  # B1 side (free longer + floor 1!)
        _b_room("教西B3-201", {7, 8, 9}, floor=2, seats=60),               # B3 side
    ]

    # Default: excludes <=10-seat small rooms, ranks main wing ahead of side wing
    res = evaluate_free_rooms(records, ca_sched, w)
    assert res["small_rooms_excluded_count"] == 1
    assert res["unknown_excluded_count"] == 0
    assert [r["room"] for r in res["rooms"]] == [
        "教西B2-201",
        "教西B2-301",
        "教西B2-401",
        "教西B1-101",
        "教西B3-201",
    ]
    assert res["rooms"][0]["zone"] == "B2" and res["rooms"][0]["wing"] == "main"
    assert res["rooms"][3]["zone"] == "B1" and res["rooms"][3]["wing"] == "side"

    # Soft preferred_floors boosts within each wing without hiding other floors
    res_pref = evaluate_free_rooms(records, ca_sched, w, preferred_floors={3, 4}, limit=2)
    assert res_pref["total_matched"] == 5
    assert [r["room"] for r in res_pref["rooms"]] == ["教西B2-301", "教西B2-401"]
    # Untruncated floor_summary covers ALL 5 matched rooms despite limit=2, ordered main wing first then ascending floor!
    assert sum(g["count"] for g in res_pref["floor_summary"]) == 5
    assert [(g["zone"], g["floor"], g["wing"]) for g in res_pref["floor_summary"]] == [
        ("B2", 2, "main"),
        ("B2", 3, "main"),
        ("B2", 4, "main"),
        ("B1", 1, "side"),
        ("B3", 2, "side"),
    ]

    # Explicit --floor overrides preferred_floors
    res_flr = evaluate_free_rooms(records, ca_sched, w, floor_filter={2}, preferred_floors={3, 4})
    assert [r["room"] for r in res_flr["rooms"]] == ["教西B2-201", "教西B3-201"]

    # --include-small and --min-seats <= 10 both include 10-seat rooms
    res_inc = evaluate_free_rooms(records, ca_sched, w, include_small=True)
    assert res_inc["small_rooms_excluded_count"] == 0
    assert "教西B2-302" in [r["room"] for r in res_inc["rooms"]]

    res_min5 = evaluate_free_rooms(records, ca_sched, w, min_seats=5)
    assert res_min5["small_rooms_excluded_count"] == 0
    assert res_min5["unknown_excluded_count"] == 1
    assert "教西B2-302" in [r["room"] for r in res_min5["rooms"]]
    assert "教西B2-301" not in [r["room"] for r in res_min5["rooms"]]


def test_same_source_zone_floor_unzoned_wing_and_small_room_counting() -> None:
    # Symmetric identity resolution corrects unhyphenated `教西B2301` via `教西B2-301`
    assert parse_room_name("changan", "教西B2301").floor == 23
    id_a = resolve_symmetric_room_identity("changan", "教学西楼B座", ["教西B2301", "教西B2-301"])
    id_b = resolve_symmetric_room_identity("changan", "教学西楼B座", ["教西B2-301", "教西B2301"])
    assert (id_a.zone, id_a.floor, id_a.canonical_name) == ("B2", 3, "教西B2-301")
    assert (id_b.zone, id_b.floor, id_b.canonical_name) == ("B2", 3, "教西B2-301")
    # No candidate yields a zone -> preserves parsed floor cleanly
    id_501 = resolve_symmetric_room_identity("changan", "教学西楼B座", ["教西B501+503"])
    assert (id_501.zone, id_501.floor) == (None, 5)
    id_exp = resolve_symmetric_room_identity("changan", "教学西楼B座", ["教西B负一楼安全教育体验馆"])
    assert (id_exp.zone, id_exp.floor, id_exp.non_study, id_exp.non_study_reason) == (None, None, True, "体验/展馆")

    # Unzoned rooms in zone-split buildings have wing_priority=2 and wing_label=None
    assert wing_priority("changan", "教学西楼B座", None) == 2
    assert wing_label("changan", "教学西楼B座", None) is None
    assert wing_priority("changan", "教学西楼C座", None) == 2
    assert wing_label("changan", "教学西楼C座", None) is None

    # small_rooms_excluded_count counts only small rooms that would match under --include-small
    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(ca_sched, units_arg="7-8", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))

    small_free = _mk_room("教西A102", {7, 8}, building="教学西楼A座", floor=1, seats=8)
    small_occ = _mk_room("教西A105", {1, 2}, building="教学西楼A座", floor=1, seats=10)
    small_unk = _mk_room("教西A202", set(), building="教学西楼A座", floor=2, seats=10, status="unknown")

    # --min-seats excludes small rooms before small-room filter
    r_min50 = evaluate_free_rooms([small_free], ca_sched, w, min_seats=50)
    assert r_min50["total_matched"] == 0
    assert r_min50["small_rooms_excluded_count"] == 0

    # --floor excludes mismatched small room
    r_flr3 = evaluate_free_rooms([small_free], ca_sched, w, floor_filter={3})
    assert r_flr3["small_rooms_excluded_count"] == 0

    # Occupied or unknown-status small rooms do not increment small or unknown counts
    r_occ_unk = evaluate_free_rooms([small_occ, small_unk], ca_sched, w)
    assert r_occ_unk["small_rooms_excluded_count"] == 0
    assert r_occ_unk["unknown_excluded_count"] == 0

    # Unfiltered query counts only the actually-free small room
    r_free = evaluate_free_rooms([small_free, small_occ, small_unk], ca_sched, w)
    assert r_free["total_matched"] == 0
    assert r_free["small_rooms_excluded_count"] == 1
    assert r_free["unknown_excluded_count"] == 0


def test_ordered_preferred_floors_and_buildings_priority_ranking() -> None:
    from nwpu_campus.rooms_compute import evaluate_fallback_rooms

    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], date(2026, 11, 28))
    w = resolve_query_window(ca_sched, units_arg="7-8", now_dt=dt_campus(2026, 11, 28, 10, 0), target_date=date(2026, 11, 28))

    def _main_room(name: str, building: str, free: set[int], floor: int) -> RoomRecord:
        zone = extract_room_zone(name)
        return RoomRecord(
            room_key=f"changan:{name.replace('-', '')}",
            display_name=name,
            building=building,
            floor=floor,
            seats_for_lesson=160,
            enabled=True,
            virtual=False,
            non_study=False,
            non_study_reason=None,
            tags=[],
            status="ok",
            free_units=free,
            stale=False,
            data_fetched_at="2026-11-28T12:00:00+08:00",
            metadata_degraded=False,
            zone=zone,
            wing_prio=wing_priority("changan", building, zone),
            wing=wing_label("changan", building, zone),
        )

    # Equal span: building preference order overrides alphabetical order
    pref_bldgs = ["教学西楼D座", "教学西楼C座:C2", "教学西楼B座:B2"]
    tied_records = [
        _main_room("教西A301", "教学西楼A座", {7, 8, 9, 10}, floor=3),
        _main_room("教西B2-301", "教学西楼B座", {7, 8, 9, 10}, floor=3),
        _main_room("教西C2-301", "教学西楼C座", {7, 8, 9, 10}, floor=3),
        _main_room("教西D301", "教学西楼D座", {7, 8, 9, 10}, floor=3),
    ]
    res_tied = evaluate_free_rooms(
        tied_records,
        ca_sched,
        w,
        preferred_floors=[3],
        preferred_buildings=pref_bldgs,
    )
    assert [r["room"] for r in res_tied["rooms"]] == ["教西D301", "教西C2-301", "教西B2-301", "教西A301"]
    assert [(g["building"], g.get("zone")) for g in res_tied["floor_summary"]] == [
        ("教学西楼D座", None),
        ("教学西楼C座", "C2"),
        ("教学西楼B座", "B2"),
        ("教学西楼A座", None),
    ]

    # Longer continuous span beats building preference
    span_records = [
        _main_room("教西D301", "教学西楼D座", {7, 8}, floor=3),
        _main_room("教西C2-301", "教学西楼C座", {7, 8, 9, 10, 11, 12, 13}, floor=3),
        _main_room("教西B2-301", "教学西楼B座", {7, 8}, floor=3),
    ]
    res_span = evaluate_free_rooms(
        span_records,
        ca_sched,
        w,
        preferred_floors=[3],
        preferred_buildings=pref_bldgs,
    )
    assert [r["room"] for r in res_span["rooms"]] == ["教西C2-301", "教西D301", "教西B2-301"]

    # Ordered preferred_floors [3, 2] ranks 3F > 2F > 1F
    flr_records = [
        _main_room("教西D101", "教学西楼D座", {7, 8, 9, 10}, floor=1),
        _main_room("教西D201", "教学西楼D座", {7, 8, 9, 10}, floor=2),
        _main_room("教西D301", "教学西楼D座", {7, 8, 9, 10}, floor=3),
    ]
    res_flr = evaluate_free_rooms(flr_records, ca_sched, w, preferred_floors=[3, 2])
    assert [r["room"] for r in res_flr["rooms"]] == ["教西D301", "教西D201", "教西D101"]

    # Entry B fallback respects ordered preferred_floors and preferred_buildings
    fb_records = [
        _main_room("教西B2-201", "教学西楼B座", {7, 8}, floor=2),
        _main_room("教西C2-301", "教学西楼C座", {7, 8}, floor=3),
        _main_room("教西D301", "教学西楼D座", {7, 8}, floor=3),
        _main_room("教西D201", "教学西楼D座", {7, 8}, floor=2),
    ]
    res_fb = evaluate_fallback_rooms(fb_records, preferred_floors=[3, 2], preferred_buildings=pref_bldgs)
    assert [r["room"] for r in res_fb["rooms"]] == ["教西D301", "教西C2-301", "教西D201", "教西B2-201"]
    assert [(g["building"], g.get("zone"), g["floor"]) for g in res_fb["floor_summary"]] == [
        ("教学西楼D座", None, 2),
        ("教学西楼D座", None, 3),
        ("教学西楼C座", "C2", 3),
        ("教学西楼B座", "B2", 2),
    ]


def test_any_span_forces_partial_and_relay_when_five_or_more_full_matches(
    isolated_paths: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """With >= 5 full matches, partial_rooms/relay_pairs stay empty unless any_span/--any-span is enabled."""
    import json

    from nwpu_campus.cli import run_cli
    from nwpu_campus.errors import EXIT_OK
    from nwpu_campus.store import atomic_write_json
    from tests.conftest import FakeTransport, make_raw_b_room, make_sample_meta

    ca_sched = resolve_effective_schedule(BUILTIN_SCHEDULES["changan"], dt_campus(2026, 11, 28).date())
    w = resolve_query_window(
        ca_sched, units_arg="1-4", now_dt=dt_campus(2026, 11, 28, 8, 0), target_date=dt_campus(2026, 11, 28).date()
    )
    records = [
        _mk_room(f"教西D10{i}", {1, 2, 3, 4}, building="教学西楼D座", floor=1) for i in range(1, 6)
    ] + [
        _mk_room("教西D201", {1, 2}, building="教学西楼D座", floor=2),
        _mk_room("教西D202", {3, 4}, building="教学西楼D座", floor=2),
    ]
    res_default = evaluate_free_rooms(records, ca_sched, w, any_span=False)
    assert res_default["total_matched"] == 5
    assert res_default["partial_rooms"] == []
    assert res_default["relay_pairs"] == []

    res_any = evaluate_free_rooms(records, ca_sched, w, any_span=True)
    assert res_any["total_matched"] == 5
    assert {r["room"] for r in res_any["partial_rooms"]} == {"教西D201", "教西D202"}
    assert len(res_any["relay_pairs"]) == 1
    assert res_any["relay_pairs"][0]["first"]["room"] == "教西D201"
    assert res_any["relay_pairs"][0]["second"]["room"] == "教西D202"

    # CLI wiring for --any-span
    atomic_write_json(
        isolated_paths.meta_file,
        make_sample_meta(
            changan_rooms_by_building={
                "教学西楼D座": [make_raw_b_room(f"教西D-10{i}") for i in range(1, 6)]
                + [make_raw_b_room("教西D-201"), make_raw_b_room("教西D-202")]
            }
        ),
    )
    t = FakeTransport(
        entry_a_batch={
            "教学西楼D座": {
                "ok": True,
                "status": 200,
                "payload": {
                    "success": True,
                    "code": 200,
                    "data": {
                        "countMap": {
                            "6": [
                                {"classroomName": f"教西D-10{i}", "unitList": ["1", "2", "3", "4"], "isIdle": True}
                                for i in range(1, 6)
                            ]
                            + [
                                {"classroomName": "教西D-201", "unitList": ["1", "2"], "isIdle": True},
                                {"classroomName": "教西D-202", "unitList": ["3", "4"], "isIdle": True},
                            ]
                        }
                    },
                },
            }
        }
    )
    assert (
        run_cli(
            ["rooms", "free", "--campus", "长安", "--building", "教西D", "--units", "1-4", "--date", "2026-11-28", "--any-span"],
            paths=isolated_paths,
            transport_factory_override=lambda: t,
            now_dt=dt_campus(2026, 11, 28, 8, 0),
        )
        == EXIT_OK
    )
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["data"]["total_matched"] == 5
    assert len(cli_out["data"]["relay_pairs"]) == 1
