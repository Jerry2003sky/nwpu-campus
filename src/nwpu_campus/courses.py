"""Personal course schedule orchestration: jwxt primary + axxt pure-HTTP fallback."""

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
from nwpu_campus.axxt import AxxtClient
from nwpu_campus.campus import parse_target_date
from nwpu_campus.courses_core import (
    build_jwxt_semester_summary,
    choose_jwxt_semester,
    clean_axxt_weeks,
    extract_raw_axxt_items,
    extract_raw_axxt_weeks,
    extract_raw_jwxt_activities,
    extract_raw_jwxt_semesters,
    find_axxt_week_for_date,
    get_axxt_week_entry,
    jwxt_cache_covers_ref_date,
    parse_week_arg,
    project_my_courses,
    resolve_semester_week_bounds,
    resolve_week_date_range,
)
from nwpu_campus.errors import DebugLogger, InvalidArgsError, UpstreamError
from nwpu_campus.paths import AppPaths, now_campus
from nwpu_campus.rooms_clean import get_meta_schedule_raw
from nwpu_campus.store import (
    load_courses_parts,
    load_meta,
    merge_my_courses_unlocked,
    parse_iso_dt,
    summarize_meta_flags,
)

COURSES_TTL_DAYS = 7


class CourseTransport(Protocol):
    """Minimal browser transport interface for jwxt personal course table."""

    warnings: list[str]

    def jwxt_fetch_course_table_context(self) -> dict[str, Any]: ...
    def jwxt_fetch_course_table_print_data(self, semester_id: int, student_id: str) -> dict[str, Any]: ...


def _close_transport(transport: Any) -> None:
    if transport is not None and hasattr(transport, "__exit__"):
        transport.__exit__(None, None, None)


def _load_schedule_by_campus(paths: AppPaths) -> dict[str, dict[str, Any]]:
    meta = load_meta(paths)
    return {ck: dict(get_meta_schedule_raw(meta, ck)) for ck in ("changan", "youyi")}


def _meta_says_jwxt_denied(paths: AppPaths) -> bool:
    meta = load_meta(paths)
    if meta is None:
        return False
    _avail, perm_denied, _degraded = summarize_meta_flags(meta)
    return perm_denied


def _cache_covers_request(
    mc: dict[str, Any],
    *,
    mode: str,
    target_date: date | None,
    week_req: str | int | None,
    today: date,
) -> tuple[bool, int | None, str | None]:
    """Check whether cached `my_courses` covers the requested date/week; return `(covered, week_num, fetched_at)`."""
    source = mc.get("source")
    if source == "jwxt":
        ref_date = target_date if mode == "date" else today
        assert ref_date is not None
        if not jwxt_cache_covers_ref_date(mc, ref_date):
            return False, None, None
        fetched_at = mc.get("fetched_at") if isinstance(mc.get("fetched_at"), str) else None
        if mode == "date":
            wk, _, _ = resolve_semester_week_bounds(mc, ref_date)
            return True, wk, fetched_at
        if week_req == "current":
            wk, _, _ = resolve_semester_week_bounds(mc, today)
            return True, wk, fetched_at
        assert isinstance(week_req, int)
        return True, week_req, fetched_at

    # axxt: strictly require target date/week inside cached semester AND target week explicitly cached.
    if mode == "date":
        assert target_date is not None
        wk, _, _ = resolve_semester_week_bounds(mc, target_date)
        if wk is None:
            return False, None, None
        raw_items, wk_fetched_at = get_axxt_week_entry(mc, wk)
        if raw_items is None or not wk_fetched_at:
            return False, wk, None
        return True, wk, wk_fetched_at

    # mode == "week": ensure cached axxt semester still covers today before serving current or numbered week.
    today_wk, _, _ = resolve_semester_week_bounds(mc, today)
    if today_wk is None:
        return False, None, None
    target_wk = today_wk if week_req == "current" else int(week_req)  # type: ignore[arg-type]
    w_start, _ = resolve_week_date_range(mc, target_wk)
    if w_start is None:
        return False, target_wk, None
    raw_items, wk_fetched_at = get_axxt_week_entry(mc, target_wk)
    if raw_items is None or not wk_fetched_at:
        return False, target_wk, None
    return True, target_wk, wk_fetched_at


def _fetch_via_jwxt(
    transport_factory: Callable[[], CourseTransport],
    *,
    account_hash: str,
    ref_date: date,
    now_dt: datetime,
) -> tuple[dict[str, Any], list[str]]:
    """Fetch full semester course schedule from jwxt primary channel."""
    warnings: list[str] = []
    transport: CourseTransport | None = None
    try:
        transport = transport_factory()
        if hasattr(transport, "__enter__"):
            transport.__enter__()
        ctx = transport.jwxt_fetch_course_table_context()
        raw_sems = extract_raw_jwxt_semesters(ctx.get("semesters"))
        chosen = choose_jwxt_semester(raw_sems, ref_date)
        if chosen is None:
            raise UpstreamError(
                "教务课表页面未返回任何可用学期。",
                stage="schema_parse",
                endpoint_template="jwxt:course-table",
                http_status=200,
            )
        sem_id = int(chosen["id"])
        student_id = str(ctx["student_id"])
        print_data = transport.jwxt_fetch_course_table_print_data(sem_id, student_id)
        activities = extract_raw_jwxt_activities(print_data)
        if getattr(transport, "warnings", None):
            warnings.extend(transport.warnings)
    finally:
        _close_transport(transport)

    sem_summary = build_jwxt_semester_summary(chosen)
    mc: dict[str, Any] = {
        "account_hash": account_hash,
        "fetched_at": now_dt.isoformat(timespec="seconds"),
        "source": "jwxt",
        "semester": sem_summary,
        "semesters": raw_sems,
        "jwxt_activities": activities,
        "axxt_weeks": None,
        "axxt_items_by_week": None,
    }
    return mc, warnings


def _fetch_via_axxt(
    axxt_client: AxxtClient,
    *,
    account_hash: str,
    mode: str,
    target_date: date | None,
    week_req: str | int | None,
    today: date,
    now_dt: datetime,
) -> dict[str, Any]:
    """Fetch target week's personal course schedule from pure-HTTP axxt channel (merged under store.lock on commit)."""
    sem_data = axxt_client.get_semesters()
    cur_sem_name = str(sem_data.get("current_semester") or "").strip()
    sem_list = sem_data.get("semester_list") if isinstance(sem_data.get("semester_list"), list) else []
    if not cur_sem_name:
        raise UpstreamError(
            "翱翔学堂未返回当前学期名称。",
            stage="schema_parse",
            endpoint_template="axxt:semester-list",
            http_status=200,
        )

    raw_weeks = extract_raw_axxt_weeks(axxt_client.get_semester_weeks(cur_sem_name))
    clean_wks = clean_axxt_weeks(raw_weeks)
    sem_start = clean_wks[0]["start_date"].isoformat() if clean_wks else ""
    sem_end = clean_wks[-1]["end_date"].isoformat() if clean_wks else ""
    valid_week_nums = {int(w["week"]) for w in clean_wks}

    target_wk_num: int | None = None
    if mode == "date":
        assert target_date is not None
        found = find_axxt_week_for_date(clean_wks, target_date)
        if found is not None:
            target_wk_num = int(found["week"])
    elif week_req == "current":
        found = find_axxt_week_for_date(clean_wks, today)
        if found is not None:
            target_wk_num = int(found["week"])
    elif isinstance(week_req, int) and week_req in valid_week_nums:
        target_wk_num = week_req

    ts = now_dt.isoformat(timespec="seconds")
    by_week: dict[str, dict[str, Any]] = {}
    if target_wk_num is not None and target_wk_num > 0:
        raw_items = extract_raw_axxt_items(axxt_client.get_week_schedule(cur_sem_name, target_wk_num))
        by_week[str(target_wk_num)] = {"fetched_at": ts, "items": raw_items}

    return {
        "account_hash": account_hash,
        "fetched_at": ts,
        "source": "axxt",
        "semester": {
            "id": None,
            "name": cur_sem_name,
            "code": None,
            "startDate": sem_start,
            "endDate": sem_end,
        },
        "semesters": [str(s) for s in sem_list if isinstance(s, str)],
        "jwxt_activities": None,
        "axxt_weeks": raw_weeks,
        "axxt_items_by_week": by_week,
    }


def query_my_courses(
    paths: AppPaths,
    config: dict[str, Any],
    auth_ctx: AuthContext,
    *,
    date_arg: str | None = None,
    week_arg: str | None = None,
    fresh: bool = False,
    transport_factory: Callable[[], CourseTransport],
    axxt_client_factory: Callable[[str], AxxtClient] | None = None,
    debug: DebugLogger | None = None,
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ttl_days: int = COURSES_TTL_DAYS,
) -> dict[str, Any]:
    """Query personal course schedule (`--date` or `--week`) with jwxt primary + axxt pure-HTTP fallback."""
    if date_arg is not None and week_arg is not None:
        raise InvalidArgsError(
            "--date 与 --week 不能同时使用。",
            hint="请仅按单日（--date today|tomorrow|YYYY-MM-DD）或按整周（--week current|14）查询。",
            stage="arg_parse",
        )

    get_now: Callable[[], datetime] = now_fn if now_fn is not None else (lambda: now_dt if now_dt is not None else now_campus())
    current_now = get_now()
    today = current_now.date()
    debounce_sec = int(config.get("debounce_seconds", 15))
    default_campus = str(config.get("default_campus") or "changan")

    week_req = parse_week_arg(week_arg)
    if week_req is not None:
        mode = "week"
        target_date: date | None = None
        ref_date = today
    else:
        mode = "date"
        target_date = parse_target_date(date_arg, today=today)
        ref_date = target_date

    verify_active_session(paths, auth_ctx)
    warnings: list[str] = []
    cached_mc, _catalog, _ver_ok = load_courses_parts(paths)
    if not isinstance(cached_mc, dict) or cached_mc.get("account_hash") != auth_ctx.account_hash:
        cached_mc = None

    use_cache = False
    debounced = False
    covered = False
    cached_fetched_at: str | None = None
    if cached_mc is not None:
        covered, _resolved_wk, cached_fetched_at = _cache_covers_request(
            cached_mc,
            mode=mode,
            target_date=target_date,
            week_req=week_req,
            today=today,
        )
        c_fetched_dt = parse_iso_dt(cached_fetched_at)
        if covered and c_fetched_dt is not None:
            age_sec = (current_now - c_fetched_dt).total_seconds()
            if fresh:
                if 0 <= age_sec < debounce_sec:
                    use_cache = True
                    debounced = True
            elif (current_now - c_fetched_dt) < timedelta(days=max(1, ttl_days)):
                use_cache = True

    active_mc: dict[str, Any]
    from_cache = False
    stale = False

    if use_cache and cached_mc is not None:
        verify_active_session(paths, auth_ctx)
        active_mc = cached_mc
        from_cache = True
        if debounced:
            warnings.append(f"距离上次课表刷新不足 {debounce_sec} 秒，已命中防抖保护直接返回缓存。")
    else:
        with guard_private_upstream_error(paths, auth_ctx):
            make_axxt = axxt_client_factory if axxt_client_factory is not None else (lambda tok: AxxtClient(tok, debug=debug))
            prefer_axxt_only = _meta_says_jwxt_denied(paths) and bool(auth_ctx.token)

            fetched_mc: dict[str, Any] | None = None
            last_err: UpstreamError | None = None

            if prefer_axxt_only and auth_ctx.token:
                try:
                    fetched_mc = _fetch_via_axxt(
                        make_axxt(auth_ctx.token),
                        account_hash=auth_ctx.account_hash,
                        mode=mode,
                        target_date=target_date,
                        week_req=week_req,
                        today=today,
                        now_dt=get_now(),
                    )
                except UpstreamError as exc:
                    last_err = exc
            else:
                try:
                    fetched_mc, jwxt_warns = _fetch_via_jwxt(
                        transport_factory,
                        account_hash=auth_ctx.account_hash,
                        ref_date=ref_date,
                        now_dt=get_now(),
                    )
                    warnings.extend(jwxt_warns)
                except UpstreamError as jwxt_err:
                    last_err = jwxt_err
                    if auth_ctx.token:
                        try:
                            fetched_mc = _fetch_via_axxt(
                                make_axxt(auth_ctx.token),
                                account_hash=auth_ctx.account_hash,
                                mode=mode,
                                target_date=target_date,
                                week_req=week_req,
                                today=today,
                                now_dt=get_now(),
                            )
                            warnings.append("本科教务课表通道不可用，已自动通过翱翔学堂（axxt）纯 HTTP 通道获取个人课表。")
                        except UpstreamError as axxt_err:
                            last_err = axxt_err

            if fetched_mc is not None:
                committed_doc: dict[str, Any] = {}

                def _write_courses() -> None:
                    committed_doc.update(merge_my_courses_unlocked(paths, fetched_mc))

                commit_private_cache(paths, auth_ctx, _write_courses)
                active_mc = committed_doc["my_courses"]
                from_cache = False
            elif covered and cached_mc is not None:
                verify_active_session(paths, auth_ctx)
                active_mc = cached_mc
                from_cache = True
                stale = True
                fallback_ts = cached_fetched_at or cached_mc.get("fetched_at")
                warnings.append(f"个人课表刷新失败，已回退至 {fallback_ts} 旧缓存。")
            else:
                assert last_err is not None
                raise last_err

    proj_week: int | None = None
    ref_covered = True
    if mode == "week":
        if week_req == "current":
            proj_week, _, _ = resolve_semester_week_bounds(active_mc, today)
            if proj_week is None:
                # Explicitly outside semester; let project_my_courses report in_semester=False gracefully
                proj_week = 0
        else:
            assert isinstance(week_req, int)
            proj_week = week_req
            if active_mc.get("source") == "jwxt" and not jwxt_cache_covers_ref_date(active_mc, today):
                ref_covered = False

    schedule_by_campus = _load_schedule_by_campus(paths)
    projected = project_my_courses(
        active_mc,
        mode=mode,
        target_date=target_date,
        target_week=proj_week,
        now_dt=get_now(),
        schedule_by_campus=schedule_by_campus,
        default_campus=default_campus,
        ref_covered=ref_covered,
    )
    warnings.extend(projected.pop("warnings", []))

    output_fetched_at = active_mc.get("fetched_at")
    eff_week = projected["query"]["week"]
    if active_mc.get("source") == "axxt" and isinstance(eff_week, int) and eff_week > 0:
        _, wk_ts = get_axxt_week_entry(active_mc, eff_week)
        if wk_ts:
            output_fetched_at = wk_ts

    return {
        "ok": True,
        "fetched_at": output_fetched_at,
        "from_cache": from_cache,
        "source": str(active_mc.get("source") or "jwxt"),
        "warnings": warnings,
        "data": {
            "stale": stale,
            **projected,
        },
    }
