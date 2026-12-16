"""School-wide course catalog resumable sync and single-course/teacher search orchestration."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from nwpu_campus.campus import (
    CAMPUS_DISPLAY,
    CAMPUS_JWXT_IDS,
    normalize_campus,
    parse_target_date,
    resolve_building_targets,
)
from nwpu_campus.catalog_core import (
    build_catalog_semester_meta,
    build_search_cache_key,
    classify_course_query,
    compute_jwxt_week_for_date,
    extract_raw_lesson_search_page,
    find_catalog_semester_for_date,
    format_semester_summary,
    is_broad_single_cjk_search,
    parse_weekday_arg,
    search_course_rows,
    select_catalog_semester_candidate,
    semester_covers_date,
    summarize_catalog_building_rows,
)
from nwpu_campus.errors import AuthRequiredError, InvalidArgsError, UpstreamError
from nwpu_campus.paths import AppPaths, now_campus
from nwpu_campus.rooms_clean import get_meta_building_names, get_meta_jwxt_building_ids, get_meta_schedule_raw
from nwpu_campus.store import (
    SEARCH_CACHE_MAX_ENTRIES,
    SEARCH_CACHE_TTL_DAYS,
    load_courses_all_parts,
    load_courses_parts,
    load_meta,
    merge_catalog_building,
    merge_search_cache,
    parse_iso_dt,
)

CATALOG_PAGE_SIZE = 1000
CATALOG_PAGE_DELAY_SECONDS = 0.35
CATALOG_PAGE_MAX_RETRIES = 2
CATALOG_MAX_PAGES_PER_BUILDING = 200
SEARCH_MAX_FETCH_ROWS = 200
SEARCH_CACHE_MAX_ROWS = 130


class CatalogTransport(Protocol):
    """Minimal browser transport interface for jwxt school-wide lesson search."""

    warnings: list[str]

    def jwxt_fetch_lesson_search_context(self) -> dict[str, Any]: ...
    def jwxt_fetch_lesson_search_page(
        self,
        semester_id: int,
        identify: str,
        *,
        campus_id: int | None = None,
        building_id: int | None = None,
        course_name_like: str | None = None,
        course_code_like: str | None = None,
        section_code_like: str | None = None,
        teacher_name_like: str | None = None,
        page_num: int,
        page_size: int = CATALOG_PAGE_SIZE,
    ) -> dict[str, Any]: ...


def _close_transport(transport: Any) -> None:
    if transport is not None and hasattr(transport, "__exit__"):
        transport.__exit__(None, None, None)


def _load_schedule_by_campus(paths: AppPaths) -> dict[str, dict[str, Any]]:
    meta = load_meta(paths)
    return {ck: dict(get_meta_schedule_raw(meta, ck)) for ck in ("changan", "youyi")}


def _resolve_catalog_building_metadata(paths: AppPaths, campus_key: str) -> tuple[list[str], dict[str, int]]:
    """Return `(available_buildings, jwxt_building_ids)` favoring dynamic meta.json with builtin fallback."""
    meta = load_meta(paths)
    return get_meta_building_names(meta, campus_key), get_meta_jwxt_building_ids(meta, campus_key)


def _get_fallback_jwxt_semesters(cached_mc: dict[str, Any] | None) -> list[dict[str, Any]]:
    if isinstance(cached_mc, dict) and cached_mc.get("source") == "jwxt":
        sems = cached_mc.get("semesters")
        if isinstance(sems, list):
            return [s for s in sems if isinstance(s, dict)]
    return []


def _summarize_cached_building_entry(
    block: dict[str, Any],
    *,
    campus_key: str,
    status: str,
) -> tuple[dict[str, Any], int, int, int, str | None]:
    p_rows, u_rows = summarize_catalog_building_rows(block.get("rows") or [], default_campus=campus_key)
    t_rows = int(block.get("total_rows") or 0)
    s_at = block.get("synced_at") if isinstance(block.get("synced_at"), str) else None
    entry = {
        "status": status,
        "complete": True,
        "synced_at": s_at,
        "pages_fetched": 0,
        "total_rows": t_rows,
        "parsed_rows": p_rows,
        "unparsed_rows": u_rows,
    }
    return entry, t_rows, p_rows, u_rows, s_at


def _format_semester_warning_label(sem_meta: dict[str, Any] | None, semester_id: int | str) -> str:
    sid_int = int(semester_id) if str(semester_id).isdigit() else None
    summary = format_semester_summary(sem_meta, semester_id=sid_int)
    name = str(summary.get("name") or f"学期 {semester_id}").strip()
    sd = str(summary.get("start_date") or "").strip()
    ed = str(summary.get("end_date") or "").strip()
    if sd and ed:
        return f"{name}，{sd}–{ed}"
    return name


@dataclass
class _CatalogSummaryAccumulator:
    """Aggregates per-building catalog summary entries and totals across all sync paths."""

    buildings: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_rows: int = 0
    parsed_rows: int = 0
    unparsed_rows: int = 0
    latest_ts: str | None = None

    def _accumulate(self, *, total: int, parsed: int, unparsed: int, synced_at: str | None) -> None:
        if synced_at and (self.latest_ts is None or synced_at > self.latest_ts):
            self.latest_ts = synced_at
        self.total_rows += total
        self.parsed_rows += parsed
        self.unparsed_rows += unparsed

    def add_cached(self, building: str, block: dict[str, Any], *, campus_key: str, status: str) -> None:
        entry, t_rows, p_rows, u_rows, s_at = _summarize_cached_building_entry(
            block, campus_key=campus_key, status=status
        )
        self._accumulate(total=t_rows, parsed=p_rows, unparsed=u_rows, synced_at=s_at)
        self.buildings[building] = entry

    def add_synced(
        self,
        building: str,
        *,
        synced_at: str,
        pages_fetched: int,
        total_rows: int,
        rows: list[dict[str, Any]],
        campus_key: str,
    ) -> None:
        p_rows, u_rows = summarize_catalog_building_rows(rows, default_campus=campus_key)
        self._accumulate(total=total_rows, parsed=p_rows, unparsed=u_rows, synced_at=synced_at)
        self.buildings[building] = {
            "status": "synced",
            "complete": True,
            "synced_at": synced_at,
            "pages_fetched": pages_fetched,
            "total_rows": total_rows,
            "parsed_rows": p_rows,
            "unparsed_rows": u_rows,
        }


@dataclass
class _CatalogPaginationState:
    """Mutable throttling & WAF circuit-breaker state shared across buildings in one sync run."""

    made_any_page_request: bool = False
    consecutive_waf_blocks: int = 0
    circuit_broken: bool = False


@dataclass
class _BuildingSyncResult:
    """Result of fetching and validating all pages for a single building."""

    outcome: str  # "synced" | "empty" | "failed"
    rows: list[dict[str, Any]]
    expected_total_rows: int | None
    pages_fetched: int
    row_semester: dict[str, Any] | None
    failed_page_num: int | None = None
    error: UpstreamError | None = None


def _choose_catalog_semester_id(
    existing_catalog: dict[str, Any],
    *,
    today: date,
    default_semester_id: int,
    dropdown_sems: list[Any],
    fallback_sems: list[dict[str, Any]],
    target_date: date | None = None,
) -> tuple[int, str]:
    """Select `(semester_id, selection_mode)` aligned with reverse-lookup rules and constrained to dropdown IDs."""
    allowed_sem_ids = {
        str(s["id"]).strip()
        for s in dropdown_sems
        if isinstance(s, dict)
        and s.get("id") is not None
        and not isinstance(s.get("id"), bool)
        and str(s.get("id")).strip()
    }
    if not allowed_sem_ids:
        allowed_sem_ids = {str(default_semester_id)}

    if target_date is not None:
        exact_sem_id, _exact_meta, _exact_wk = find_catalog_semester_for_date(
            existing_catalog,
            target_date,
            fallback_semesters=fallback_sems,
            allowed_semester_ids=allowed_sem_ids,
        )
        if exact_sem_id is not None and exact_sem_id.isdigit():
            return int(exact_sem_id), "covers_target_date"

    chosen_sem_id, _chosen_meta, selection_mode = select_catalog_semester_candidate(
        existing_catalog,
        today,
        fallback_semesters=fallback_sems,
        allowed_semester_ids=allowed_sem_ids,
    )
    if chosen_sem_id is not None and chosen_sem_id.isdigit() and selection_mode is not None:
        return int(chosen_sem_id), selection_mode
    return default_semester_id, "dropdown_default"


def _sync_one_catalog_building(
    transport: CatalogTransport,
    *,
    semester_id: int,
    identify: str,
    campus_jwxt_id: int,
    building_id: int,
    page_size: int,
    max_page_retries: int,
    page_delay_seconds: float,
    sleep_fn: Callable[[float], None],
    throttle: _CatalogPaginationState,
    warnings: list[str],
) -> _BuildingSyncResult:
    """Fetch, validate page/count integrity, and collect all rows for one building without writing to disk."""
    bldg_rows: list[dict[str, Any]] = []
    expected_total_rows: int | None = None
    pages_fetched = 0
    bldg_row_sem: dict[str, Any] | None = None
    bldg_err: UpstreamError | None = None

    page_num = 1
    total_pages = 1
    while page_num <= total_pages and page_num <= CATALOG_MAX_PAGES_PER_BUILDING:
        if throttle.made_any_page_request and page_delay_seconds > 0:
            sleep_fn(page_delay_seconds)
        throttle.made_any_page_request = True

        payload: dict[str, Any] | None = None
        for attempt in range(max_page_retries + 1):
            try:
                payload = transport.jwxt_fetch_lesson_search_page(
                    semester_id,
                    identify,
                    campus_id=campus_jwxt_id,
                    building_id=building_id,
                    page_num=page_num,
                    page_size=page_size,
                )
                bldg_err = None
                throttle.consecutive_waf_blocks = 0
                break
            except AuthRequiredError:
                raise
            except UpstreamError as exc:
                bldg_err = exc
                if exc.http_status in (403, 412):
                    throttle.consecutive_waf_blocks += 1
                    if throttle.consecutive_waf_blocks >= 2:
                        throttle.circuit_broken = True
                        warnings.append(
                            f"教务全校开课查询连续触发 HTTP {exc.http_status}，已触发风控熔断中止剩余楼栋同步，请稍后重试。"
                        )
                    break
                if exc.stage == "schema_parse" or attempt >= max_page_retries:
                    break
                if page_delay_seconds > 0:
                    sleep_fn(page_delay_seconds * (attempt + 2))

        if payload is None:
            break

        try:
            page_rows, page_info, page_sem = extract_raw_lesson_search_page(payload)
        except UpstreamError as exc:
            bldg_err = exc
            break

        if page_info["current_page"] != page_num:
            bldg_err = UpstreamError(
                f"教务全校开课查询第 {page_num} 页返回页码为 {page_info['current_page']}，分页异常，已丢弃本次数据。",
                stage="schema_parse",
                endpoint_template="jwxt:lesson-search/search/{identify}",
                http_status=200,
            )
            break

        reported_pages = page_info["total_pages"]
        if reported_pages > CATALOG_MAX_PAGES_PER_BUILDING:
            bldg_err = UpstreamError(
                "教务全校开课查询返回分页数超出安全上限，已中止该栋同步以防截断。",
                stage="api_fetch",
                endpoint_template="jwxt:lesson-search/search/{identify}",
                http_status=200,
            )
            break

        if page_num == 1:
            expected_total_rows = page_info["total_rows"]
            if expected_total_rows == 0:
                if page_rows:
                    bldg_err = UpstreamError(
                        "教务全校开课查询声明总行数为 0 但返回了非空行，分页元数据矛盾，已丢弃本次数据。",
                        stage="schema_parse",
                        endpoint_template="jwxt:lesson-search/search/{identify}",
                        http_status=200,
                    )
                    break
                return _BuildingSyncResult(
                    outcome="empty",
                    rows=[],
                    expected_total_rows=0,
                    pages_fetched=pages_fetched + 1,
                    row_semester=None,
                    failed_page_num=None,
                )
            if not page_rows:
                bldg_err = UpstreamError(
                    "教务全校开课查询首页声明非零总行数但返回空页，结果不完整，已丢弃本次数据。",
                    stage="schema_parse",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=200,
                )
                break
            total_pages = reported_pages
        else:
            if page_info["total_rows"] != expected_total_rows:
                bldg_err = UpstreamError(
                    f"教务全校开课查询分页途中声明总行数由 {expected_total_rows} 变为 {page_info['total_rows']}，结果不一致，已丢弃半栋数据。",
                    stage="schema_parse",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=200,
                )
                break
            if not page_rows:
                bldg_err = UpstreamError(
                    "教务全校开课查询在中途返回空页，结果不完整，已丢弃半栋数据。",
                    stage="schema_parse",
                    endpoint_template="jwxt:lesson-search/search/{identify}",
                    http_status=200,
                )
                break

        pages_fetched += 1
        bldg_rows.extend(page_rows)
        if bldg_row_sem is None and page_sem is not None:
            bldg_row_sem = page_sem
        page_num += 1

    # Only record page_num when a per-page step broke out before advancing page_num.
    failed_page_num: int | None = page_num if bldg_err is not None else None
    if bldg_err is None and expected_total_rows is not None and len(bldg_rows) != expected_total_rows:
        bldg_err = UpstreamError(
            f"教务全校开课查询实收行数（{len(bldg_rows)}）与声明总行数（{expected_total_rows}）不一致，结果不完整，已丢弃本次数据。",
            stage="schema_parse",
            endpoint_template="jwxt:lesson-search/search/{identify}",
            http_status=200,
        )

    if bldg_err is not None:
        return _BuildingSyncResult(
            outcome="failed",
            rows=[],
            expected_total_rows=expected_total_rows,
            pages_fetched=pages_fetched,
            row_semester=bldg_row_sem,
            failed_page_num=failed_page_num,
            error=bldg_err,
        )

    return _BuildingSyncResult(
        outcome="synced",
        rows=bldg_rows,
        expected_total_rows=expected_total_rows,
        pages_fetched=pages_fetched,
        row_semester=bldg_row_sem,
        failed_page_num=None,
    )


def _format_building_failure_reason(error: UpstreamError, failed_page_num: int | None) -> str:
    reason = error.message.rstrip("。.")
    if failed_page_num is not None and f"第 {failed_page_num} 页" not in reason:
        return f"第 {failed_page_num} 页：{reason}"
    return reason


def _build_all_unsuccessful_error(
    *,
    target_buildings: list[str],
    agg: _CatalogSummaryAccumulator,
    unsuccessful_details: list[str],
    empty_buildings: list[str],
    last_upstream_err: UpstreamError | None,
) -> UpstreamError:
    """Summarize per-building failures/empties while preserving full sanitized upstream diagnostics."""
    msg = "目标教学楼开课索引均未同步完成：" + "；".join(unsuccessful_details) + "。"
    preserved_bldgs = [b for b in target_buildings if agg.buildings.get(b, {}).get("preserved_previous_snapshot")]
    unpreserved_bldgs = [b for b in target_buildings if not agg.buildings.get(b, {}).get("preserved_previous_snapshot")]
    if preserved_bldgs and unpreserved_bldgs:
        retry_hint = (
            f"已有快照楼栋（{'、'.join(preserved_bldgs)}）当前仍沿用同学期既有快照，刷新请带 --fresh 重试；"
            f"其余楼栋（{'、'.join(unpreserved_bldgs)}）普通重跑 nwpu-campus courses sync-catalog 即可重试/续传。"
        )
    elif preserved_bldgs:
        retry_hint = "当前仍沿用同学期既有完整快照，请稍后带 --fresh 重试刷新。"
    else:
        retry_hint = "请稍后重跑 nwpu-campus courses sync-catalog 重试/续传。"

    upstream_hint = (last_upstream_err.hint or "").strip() if last_upstream_err is not None else ""
    hint = f"{retry_hint} {upstream_hint}" if upstream_hint and upstream_hint not in retry_hint else retry_hint

    if last_upstream_err is not None:
        return UpstreamError(
            msg,
            hint=hint,
            stage=last_upstream_err.stage,
            endpoint_template=last_upstream_err.endpoint_template,
            http_status=last_upstream_err.http_status,
            exception_type=last_upstream_err.exception_type,
            final_page_category=last_upstream_err.final_page_category,
            schema_diff=last_upstream_err.schema_diff,
        )
    return UpstreamError(
        msg,
        hint=hint,
        stage="api_fetch",
        endpoint_template="jwxt:lesson-search/search/{identify}",
        http_status=200 if empty_buildings else None,
    )


def _format_catalog_sync_response(
    *,
    campus_key: str,
    sem_meta: dict[str, Any] | None,
    semester_id: int | None,
    target_buildings: list[str],
    synced_buildings: list[str],
    skipped_buildings: list[str],
    empty_buildings: list[str],
    failed_buildings: list[str],
    agg: _CatalogSummaryAccumulator,
    warnings: list[str],
) -> dict[str, Any]:
    return {
        "ok": True,
        "fetched_at": agg.latest_ts,
        "from_cache": len(synced_buildings) == 0,
        "source": "jwxt-lesson-search",
        "warnings": warnings,
        "data": {
            "campus": CAMPUS_DISPLAY[campus_key],
            "campus_key": campus_key,
            "semester": format_semester_summary(sem_meta, semester_id=semester_id),
            "requested_buildings": target_buildings,
            "synced_buildings": synced_buildings,
            "skipped_buildings": skipped_buildings,
            "empty_buildings": empty_buildings,
            "failed_buildings": failed_buildings,
            "total_rows": agg.total_rows,
            "parsed_rows": agg.parsed_rows,
            "unparsed_rows": agg.unparsed_rows,
            "buildings": agg.buildings,
        },
    }


def sync_course_catalog(
    paths: AppPaths,
    config: dict[str, Any],
    *,
    campus_arg: str | None = None,
    building_arg: str | None = None,
    fresh: bool = False,
    transport_factory: Callable[[], CatalogTransport],
    sleep_fn: Callable[[float], None] = time.sleep,
    page_delay_seconds: float = CATALOG_PAGE_DELAY_SECONDS,
    page_size: int = CATALOG_PAGE_SIZE,
    max_page_retries: int = CATALOG_PAGE_MAX_RETRIES,
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Resumably sync school-wide course catalog per `(semester_id, campus_key, building_key)`."""
    get_now: Callable[[], datetime] = (
        now_fn if now_fn is not None else (lambda: now_dt if now_dt is not None else now_campus())
    )
    today = get_now().date()
    debounce_sec = int(config.get("debounce_seconds", 15))
    campus_key = normalize_campus(campus_arg, default_campus=str(config.get("default_campus", "changan")))

    available_buildings, jwxt_building_ids = _resolve_catalog_building_metadata(paths, campus_key)
    campus_default_bldgs = (
        list(config.get("default_buildings") or []) if campus_key == config.get("default_campus") else []
    )
    default_bldgs = campus_default_bldgs if (not building_arg and campus_default_bldgs) else None
    target_buildings, _zone_filters, _canonical = resolve_building_targets(
        campus_key,
        building_arg,
        available_buildings,
        default_buildings=default_bldgs,
    )

    cached_mc, existing_catalog, _ver_ok = load_courses_parts(paths)
    fallback_sems = _get_fallback_jwxt_semesters(cached_mc)
    warnings: list[str] = []

    # Offline short-circuit aligned with sync semester selection (covers today first, else nearest upcoming).
    if not fresh:
        cached_sem_id, cached_sem_meta, cached_mode = select_catalog_semester_candidate(
            existing_catalog, today, fallback_semesters=fallback_sems
        )
        if cached_sem_id is not None and cached_sem_id in existing_catalog:
            cached_campus = (existing_catalog.get(cached_sem_id) or {}).get(campus_key)
            if isinstance(cached_campus, dict) and all(
                isinstance(cached_campus.get(b), dict) and cached_campus[b].get("complete") is True
                for b in target_buildings
            ):
                if cached_mode == "upcoming":
                    sem_label = _format_semester_warning_label(cached_sem_meta, cached_sem_id)
                    warnings.append(
                        f"今日（{today.isoformat()}）不在已知学期内，已按假期预同步策略复用最近的下一学期（{sem_label}）开课索引。"
                    )
                offline_agg = _CatalogSummaryAccumulator()
                for b in target_buildings:
                    offline_agg.add_cached(b, cached_campus[b], campus_key=campus_key, status="skipped_complete")
                return _format_catalog_sync_response(
                    campus_key=campus_key,
                    sem_meta=cached_sem_meta,
                    semester_id=int(cached_sem_id) if cached_sem_id.isdigit() else None,
                    target_buildings=target_buildings,
                    synced_buildings=[],
                    skipped_buildings=list(target_buildings),
                    empty_buildings=[],
                    failed_buildings=[],
                    agg=offline_agg,
                    warnings=warnings,
                )

    campus_jwxt_id = CAMPUS_JWXT_IDS[campus_key]
    transport: CatalogTransport | None = None
    agg = _CatalogSummaryAccumulator()
    synced_buildings: list[str] = []
    skipped_buildings: list[str] = []
    empty_buildings: list[str] = []
    failed_buildings: list[str] = []
    unsuccessful_details: list[str] = []
    last_upstream_err: UpstreamError | None = None
    semester_id: int | None = None
    final_sem_meta: dict[str, Any] | None = None

    try:
        transport = transport_factory()
        if hasattr(transport, "__enter__"):
            transport.__enter__()
        ctx = transport.jwxt_fetch_lesson_search_context()
        identify = str(ctx["identify"])
        default_semester_id = int(ctx["semester_id"])
        dropdown_sems = ctx.get("semesters") if isinstance(ctx.get("semesters"), list) else []

        _, existing_catalog, _ = load_courses_parts(paths)
        semester_id, selection_mode = _choose_catalog_semester_id(
            existing_catalog,
            today=today,
            default_semester_id=default_semester_id,
            dropdown_sems=dropdown_sems,
            fallback_sems=fallback_sems,
        )

        sem_bucket = existing_catalog.get(str(semester_id))
        if not isinstance(sem_bucket, dict):
            sem_bucket = {}
        existing_sem_meta = sem_bucket.get("semester") if isinstance(sem_bucket.get("semester"), dict) else None
        campus_bucket = sem_bucket.get(campus_key) if isinstance(sem_bucket.get(campus_key), dict) else {}

        final_sem_meta = build_catalog_semester_meta(
            semester_id,
            dropdown_semesters=dropdown_sems,
            fallback_semesters=fallback_sems,
            existing_semester=existing_sem_meta,
        )

        sem_coverage_warned = False

        def _maybe_warn_semester_coverage(meta: dict[str, Any]) -> None:
            nonlocal sem_coverage_warned
            if sem_coverage_warned or not (meta.get("startDate") and meta.get("endDate")):
                return
            if semester_covers_date(meta, today):
                return
            sem_coverage_warned = True
            sem_label = _format_semester_warning_label(meta, semester_id)
            if selection_mode == "upcoming":
                warnings.append(
                    f"今日（{today.isoformat()}）不在已知学期内，已按假期预同步策略同步最近的下一学期（{sem_label}）。"
                )
            else:
                warnings.append(
                    f"当前同步学期（{sem_label}）未覆盖今日（{today.isoformat()}），查今日教室不会命中该学期索引。"
                )

        _maybe_warn_semester_coverage(final_sem_meta)
        throttle = _CatalogPaginationState()

        for bldg in target_buildings:
            prev_blk = campus_bucket.get(bldg)
            prev_complete = isinstance(prev_blk, dict) and prev_blk.get("complete") is True

            if prev_complete and not fresh:
                assert isinstance(prev_blk, dict)
                agg.add_cached(bldg, prev_blk, campus_key=campus_key, status="skipped_complete")
                skipped_buildings.append(bldg)
                continue

            if prev_complete and fresh:
                assert isinstance(prev_blk, dict)
                prev_dt = parse_iso_dt(prev_blk.get("synced_at"))
                if prev_dt is not None and 0 <= (get_now() - prev_dt).total_seconds() < debounce_sec:
                    agg.add_cached(bldg, prev_blk, campus_key=campus_key, status="debounced")
                    skipped_buildings.append(bldg)
                    warnings.append(f"{bldg} 刚刚同步过（{debounce_sec} 秒防抖内），直接复用最新开课索引。")
                    continue

            if throttle.circuit_broken:
                failed_buildings.append(bldg)
                snap_status = "已保留同学期既有完整快照" if prev_complete else "未写入"
                unsuccessful_details.append(f"{bldg}：因前序风控熔断跳过（{snap_status}）")
                agg.buildings[bldg] = {
                    "status": "failed",
                    "complete": prev_complete,
                    "preserved_previous_snapshot": prev_complete,
                    "pages_fetched": 0,
                    "error_code": "UPSTREAM_ERROR",
                }
                continue

            bldg_id = jwxt_building_ids.get(bldg)
            if bldg_id is None:
                failed_buildings.append(bldg)
                snap_status = "已保留同学期既有完整快照" if prev_complete else "未写入"
                missing_id_msg = "缺少教务楼栋 ID，可先运行 nwpu-campus rooms sync-meta，再重跑原命令"
                unsuccessful_details.append(f"{bldg}：{missing_id_msg}（{snap_status}）")
                warnings.append(f"{bldg} {missing_id_msg}（{snap_status}）。")
                agg.buildings[bldg] = {
                    "status": "failed",
                    "complete": prev_complete,
                    "preserved_previous_snapshot": prev_complete,
                    "pages_fetched": 0,
                    "error_code": "MISSING_BUILDING_ID",
                }
                continue

            res = _sync_one_catalog_building(
                transport,
                semester_id=semester_id,
                identify=identify,
                campus_jwxt_id=campus_jwxt_id,
                building_id=bldg_id,
                page_size=page_size,
                max_page_retries=max_page_retries,
                page_delay_seconds=page_delay_seconds,
                sleep_fn=sleep_fn,
                throttle=throttle,
                warnings=warnings,
            )

            if res.outcome == "empty":
                empty_buildings.append(bldg)
                snap_status = "已保留同学期既有完整快照" if prev_complete else "未标记为已完成"
                unsuccessful_details.append(f"{bldg}：本次返回 0 条排课记录（{snap_status}）")
                snapshot_hint = (
                    "已保留同学期既有完整快照，重试请加 --fresh"
                    if prev_complete
                    else "未标记为已完成，重跑可重试"
                )
                warnings.append(f"{bldg} 在该学期本次返回 0 条排课记录（{snapshot_hint}）。")
                agg.buildings[bldg] = {
                    "status": "empty",
                    "complete": prev_complete,
                    "preserved_previous_snapshot": prev_complete,
                    "pages_fetched": res.pages_fetched,
                    "total_rows": 0,
                    "parsed_rows": 0,
                    "unparsed_rows": 0,
                }
                continue

            if res.outcome == "failed":
                assert res.error is not None
                last_upstream_err = res.error
                failed_buildings.append(bldg)
                failure_reason = _format_building_failure_reason(res.error, res.failed_page_num)
                snap_status = "已保留同学期既有完整快照" if prev_complete else "未写入"
                unsuccessful_details.append(f"{bldg}：{failure_reason}（{snap_status}）")
                snapshot_hint = (
                    "已保留同学期既有完整快照，重试请加 --fresh"
                    if prev_complete
                    else "未写入，重跑可续传该栋"
                )
                warnings.append(f"{bldg} 开课索引同步失败：{failure_reason}（{snapshot_hint}）。")
                agg.buildings[bldg] = {
                    "status": "failed",
                    "complete": prev_complete,
                    "preserved_previous_snapshot": prev_complete,
                    "pages_fetched": res.pages_fetched,
                    "error_code": res.error.error_code,
                }
                continue

            synced_at = get_now().isoformat(timespec="seconds")
            final_sem_meta = build_catalog_semester_meta(
                semester_id,
                row_semester=res.row_semester,
                dropdown_semesters=dropdown_sems,
                fallback_semesters=fallback_sems,
                existing_semester=final_sem_meta,
            )
            _maybe_warn_semester_coverage(final_sem_meta)
            assert res.expected_total_rows is not None
            bldg_block = {
                "complete": True,
                "synced_at": synced_at,
                "total_rows": res.expected_total_rows,
                "rows": res.rows,
            }
            merge_catalog_building(
                paths,
                semester_id,
                campus_key,
                bldg,
                bldg_block,
                semester_meta=final_sem_meta,
            )
            agg.add_synced(
                bldg,
                synced_at=synced_at,
                pages_fetched=res.pages_fetched,
                total_rows=res.expected_total_rows,
                rows=res.rows,
                campus_key=campus_key,
            )
            synced_buildings.append(bldg)

        if getattr(transport, "warnings", None):
            warnings.extend(transport.warnings)
    finally:
        _close_transport(transport)

    if not synced_buildings and not skipped_buildings:
        raise _build_all_unsuccessful_error(
            target_buildings=target_buildings,
            agg=agg,
            unsuccessful_details=unsuccessful_details,
            empty_buildings=empty_buildings,
            last_upstream_err=last_upstream_err,
        )

    return _format_catalog_sync_response(
        campus_key=campus_key,
        sem_meta=final_sem_meta,
        semester_id=semester_id,
        target_buildings=target_buildings,
        synced_buildings=synced_buildings,
        skipped_buildings=skipped_buildings,
        empty_buildings=empty_buildings,
        failed_buildings=failed_buildings,
        agg=agg,
        warnings=warnings,
    )


_ALL_CAMPUS_TOKENS = frozenset({"all", "全校", "全部", "两校区", "both"})


def _parse_search_campus_scope(
    campus_arg: str | None,
    *,
    default_campus: str,
) -> tuple[str | None, str, bool]:
    """Resolve `--campus` for `courses search`: omitted -> default_campus; `all`/`全校` -> None."""
    if campus_arg is None or not str(campus_arg).strip():
        ck = normalize_campus(None, default_campus=default_campus)
        return ck, ck, True
    raw = str(campus_arg).strip()
    if raw.lower() in _ALL_CAMPUS_TOKENS:
        return None, "all", False
    try:
        ck = normalize_campus(raw, default_campus=default_campus)
    except InvalidArgsError as exc:
        raise InvalidArgsError(
            exc.message,
            hint="请使用 长安 / 友谊 / 全校（或 changan / youyi / all）。",
            stage=exc.stage,
        ) from None
    return ck, ck, False


def _collect_search_cache_semesters(search_entries: dict[str, Any]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for ent in search_entries.values():
        if not isinstance(ent, dict):
            continue
        sem = ent.get("semester")
        sid = ent.get("semester_id")
        if isinstance(sem, dict) and sid is not None and not isinstance(sid, bool):
            merged = dict(sem)
            merged.setdefault("id", int(sid))
            by_id[str(int(sid))] = merged
    return list(by_id.values())


def _collect_complete_catalog_rows(
    existing_catalog: dict[str, Any],
    sem_id_str: str,
    *,
    campus_key: str | None,
    target_buildings: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]], str | None]:
    """Collect raw rows from complete catalog buildings and return the oldest valid `synced_at` across them."""
    sem_block = existing_catalog.get(sem_id_str)
    if not isinstance(sem_block, dict):
        return [], {}, None

    campuses_to_scan = [campus_key] if campus_key is not None else ["changan", "youyi"]
    rows: list[dict[str, Any]] = []
    indexed_scope: dict[str, list[str]] = {}
    oldest_ts: str | None = None
    oldest_dt: datetime | None = None
    missing_ts = False

    for ck in campuses_to_scan:
        c_map = sem_block.get(ck)
        if not isinstance(c_map, dict):
            continue
        bldg_names = target_buildings if (target_buildings is not None and ck == campus_key) else sorted(c_map.keys())
        done_bldgs: list[str] = []
        for b in bldg_names:
            blk = c_map.get(b)
            if not isinstance(blk, dict) or blk.get("complete") is not True:
                continue
            done_bldgs.append(b)
            blk_rows = blk.get("rows")
            if isinstance(blk_rows, list):
                rows.extend(blk_rows)
            st = blk.get("synced_at")
            st_dt = parse_iso_dt(st) if isinstance(st, str) else None
            if st_dt is None:
                missing_ts = True
            elif oldest_dt is None or st_dt < oldest_dt:
                oldest_dt = st_dt
                oldest_ts = st
        if done_bldgs:
            indexed_scope[ck] = done_bldgs
    return rows, indexed_scope, (None if missing_ts else oldest_ts)


def _find_cached_search_entry(
    search_entries: dict[str, Any],
    *,
    semester_id: int,
    query: str | None,
    teacher: str | None,
    campus_scope: str,
) -> tuple[dict[str, Any] | None, datetime | None]:
    """Select the freshest valid search_cache entry across exact key and `campus:all` superset."""
    keys = [build_search_cache_key(semester_id, query=query, teacher=teacher, campus_scope=campus_scope)]
    if campus_scope != "all":
        keys.append(build_search_cache_key(semester_id, query=query, teacher=teacher, campus_scope="all"))

    best_entry: dict[str, Any] | None = None
    best_dt: datetime | None = None
    for key in keys:
        ent = search_entries.get(key)
        if not isinstance(ent, dict) or ent.get("semester_id") != semester_id:
            continue
        ent_dt = parse_iso_dt(ent.get("fetched_at"))
        if ent_dt is None:
            continue
        if best_dt is None or ent_dt > best_dt:
            best_entry = ent
            best_dt = ent_dt
    return best_entry, best_dt


@dataclass
class _SearchSourceResolution:
    """Resolved raw rows and provenance from offline cache, live jwxt search, or degraded fallback."""

    rows: list[dict[str, Any]]
    fetched_at: str | None
    from_cache: bool
    scope: str
    active_sem_id: int | None
    active_sem_meta: dict[str, Any] | None
    stale: bool = False
    cached_for_reuse: bool = False
    truncated_upstream: bool = False
    upstream_total_rows: int | None = None
    indexed_scope: dict[str, list[str]] | None = None


def _is_empty_search_entry(entry: dict[str, Any]) -> bool:
    raw_tr = entry.get("total_rows")
    rows = entry.get("rows")
    if isinstance(raw_tr, int) and not isinstance(raw_tr, bool) and raw_tr == 0:
        return True
    return not isinstance(rows, list) or len(rows) == 0


def _extract_entry_total_rows(entry: dict[str, Any], fallback_len: int) -> int:
    raw_tr = entry.get("total_rows")
    return raw_tr if isinstance(raw_tr, int) and not isinstance(raw_tr, bool) else fallback_len


def _empty_entry_supersedes_catalog(
    cached_entry_fresh_empty: bool,
    cached_entry_dt: datetime | None,
    catalog_ts: str | None,
) -> bool:
    if not cached_entry_fresh_empty:
        return False
    cat_dt = parse_iso_dt(catalog_ts)
    return cat_dt is None or cached_entry_dt is None or cached_entry_dt >= cat_dt


def _format_search_fallback_warning(exc: AuthRequiredError | UpstreamError, suffix: str) -> str:
    if isinstance(exc, AuthRequiredError):
        prefix = exc.message.rstrip("。")
        hint = (exc.hint or "").strip()
        msg = f"{prefix}，{suffix}"
        return f"{msg}{hint}" if hint else msg
    return f"教务实时开课搜索失败（{exc.message.rstrip('。')}），{suffix}"


def _try_offline_search_source(
    *,
    existing_catalog: dict[str, Any],
    cached_sem_id_str: str | None,
    cached_sem_int: int | None,
    cached_sem_meta: dict[str, Any] | None,
    cached_sem_mode: str | None,
    cached_entry: dict[str, Any] | None,
    cached_entry_dt: datetime | None,
    cached_entry_is_empty: bool,
    cached_entry_fresh_empty: bool,
    campus_key: str | None,
    target_buildings: list[str],
    fresh: bool,
    current_now: datetime,
    today: date,
    ttl_days: int,
    debounce_sec: int,
    warnings: list[str],
) -> _SearchSourceResolution | None:
    """Resolve `search_cache` hit (or debounce) first, else complete `catalog_buildings` offline fast path."""
    if cached_entry is not None and cached_entry_dt is not None and not cached_entry_is_empty:
        age_sec = (current_now - cached_entry_dt).total_seconds()
        hit_debounced = fresh and 0 <= age_sec < debounce_sec
        hit_fresh = (not fresh) and (current_now - cached_entry_dt) < timedelta(days=max(1, ttl_days))
        if hit_debounced or hit_fresh:
            rows = list(cached_entry.get("rows") or [])
            sem_meta = cached_entry.get("semester") if isinstance(cached_entry.get("semester"), dict) else cached_sem_meta
            if cached_sem_mode == "upcoming":
                sem_label = _format_semester_warning_label(sem_meta, cached_sem_id_str)
                warnings.append(
                    f"今日（{today.isoformat()}）不在已知学期内，已按假期策略复用最近的下一学期（{sem_label}）本地搜索缓存。"
                )
            if hit_debounced:
                warnings.append(f"距离上次开课搜索刷新不足 {debounce_sec} 秒，已命中防抖保护直接返回缓存。")
            return _SearchSourceResolution(
                rows=rows,
                fetched_at=str(cached_entry.get("fetched_at")),
                from_cache=True,
                scope="search_cache",
                active_sem_id=cached_sem_int,
                active_sem_meta=sem_meta,
                cached_for_reuse=True,
                upstream_total_rows=_extract_entry_total_rows(cached_entry, len(rows)),
            )

    if not fresh and target_buildings and cached_sem_id_str and campus_key is not None:
        sem_blk = existing_catalog.get(cached_sem_id_str)
        c_blk = sem_blk.get(campus_key) if isinstance(sem_blk, dict) else None
        if isinstance(c_blk, dict) and all(
            isinstance(c_blk.get(b), dict) and c_blk[b].get("complete") is True for b in target_buildings
        ):
            cat_rows, cat_scope, cat_ts = _collect_complete_catalog_rows(
                existing_catalog,
                cached_sem_id_str,
                campus_key=campus_key,
                target_buildings=target_buildings,
            )
            if not _empty_entry_supersedes_catalog(cached_entry_fresh_empty, cached_entry_dt, cat_ts):
                if cached_sem_mode == "upcoming":
                    sem_label = _format_semester_warning_label(cached_sem_meta, cached_sem_id_str)
                    warnings.append(
                        f"今日（{today.isoformat()}）不在已知学期内，已按假期预同步策略检索最近的下一学期（{sem_label}）本地教学楼索引。"
                    )
                return _SearchSourceResolution(
                    rows=cat_rows,
                    fetched_at=cat_ts,
                    from_cache=True,
                    scope="catalog_buildings",
                    active_sem_id=cached_sem_int,
                    active_sem_meta=cached_sem_meta,
                    indexed_scope=cat_scope,
                )
    return None


def _fetch_live_search_source(
    paths: AppPaths,
    *,
    existing_catalog: dict[str, Any],
    fallback_sems: list[dict[str, Any]],
    query: str | None,
    teacher: str | None,
    campus_key: str | None,
    campus_scope: str,
    target_date: date | None,
    today: date,
    get_now: Callable[[], datetime],
    transport_factory: Callable[[], CatalogTransport],
    ttl_days: int,
    max_fetch_rows: int,
    max_cache_rows: int,
    max_cache_entries: int,
    warnings: list[str],
) -> _SearchSourceResolution:
    """Execute one live `jwxt lesson-search` request and commit eligible results (or empty tombstones) to `search_cache`."""
    transport: CatalogTransport | None = None
    try:
        transport = transport_factory()
        if hasattr(transport, "__enter__"):
            transport.__enter__()
        ctx = transport.jwxt_fetch_lesson_search_context()
        identify = str(ctx["identify"])
        default_sem_id = int(ctx["semester_id"])
        dropdown_sems = ctx.get("semesters") if isinstance(ctx.get("semesters"), list) else []

        semester_id, selection_mode = _choose_catalog_semester_id(
            existing_catalog,
            today=today,
            default_semester_id=default_sem_id,
            dropdown_sems=dropdown_sems,
            fallback_sems=fallback_sems,
            target_date=target_date,
        )
        sem_bucket = existing_catalog.get(str(semester_id))
        existing_sem_meta = (
            sem_bucket.get("semester")
            if isinstance(sem_bucket, dict) and isinstance(sem_bucket.get("semester"), dict)
            else None
        )

        q_kind = classify_course_query(query) if query else None
        campus_jwxt_id = CAMPUS_JWXT_IDS[campus_key] if campus_key in CAMPUS_JWXT_IDS else None
        payload = transport.jwxt_fetch_lesson_search_page(
            semester_id,
            identify,
            campus_id=campus_jwxt_id,
            building_id=None,
            course_name_like=query if q_kind == "course_name" else None,
            course_code_like=query if q_kind == "course_code" else None,
            section_code_like=query if q_kind == "section_code" else None,
            teacher_name_like=teacher,
            page_num=1,
            page_size=max_fetch_rows,
        )
        raw_rows, page_info, row_sem_meta = extract_raw_lesson_search_page(payload, include_extended_meta=True)
        if getattr(transport, "warnings", None):
            warnings.extend(transport.warnings)
    finally:
        _close_transport(transport)

    final_sem_meta = build_catalog_semester_meta(
        semester_id,
        row_semester=row_sem_meta,
        dropdown_semesters=dropdown_sems,
        fallback_semesters=fallback_sems,
        existing_semester=existing_sem_meta,
    )
    if selection_mode == "upcoming" and final_sem_meta.get("startDate") and final_sem_meta.get("endDate"):
        if not semester_covers_date(final_sem_meta, today):
            sem_label = _format_semester_warning_label(final_sem_meta, semester_id)
            warnings.append(
                f"今日（{today.isoformat()}）不在已知学期内，已按假期策略查询最近的下一学期（{sem_label}）。"
            )

    fetched_at = get_now().isoformat(timespec="seconds")
    upstream_total_rows = int(page_info["total_rows"])
    truncated_upstream = upstream_total_rows > len(raw_rows)
    broad_single = is_broad_single_cjk_search(query, teacher)
    has_sem_dates = bool(final_sem_meta.get("startDate") and final_sem_meta.get("endDate"))
    cached_for_reuse = False

    if truncated_upstream:
        warnings.append(
            f"服务端共命中 {upstream_total_rows} 个教学班，已按单页上限 {max_fetch_rows} 条截断且未写入本地缓存；请补充更具体的课程名、代码、教师姓名或校区。"
        )
    elif not broad_single and upstream_total_rows <= max_cache_rows and has_sem_dates:
        cache_key = build_search_cache_key(
            semester_id,
            query=query,
            teacher=teacher,
            campus_scope=campus_scope,
        )
        merge_search_cache(
            paths,
            cache_key,
            {
                "semester_id": semester_id,
                "semester": final_sem_meta,
                "fetched_at": fetched_at,
                "total_rows": upstream_total_rows,
                "rows": raw_rows,
            },
            now=get_now(),
            ttl_days=ttl_days,
            max_entries=max_cache_entries,
        )
        # Empty pages are stored only as tombstones to supersede older snapshots, never reused as hits.
        cached_for_reuse = upstream_total_rows > 0 and bool(raw_rows)

    return _SearchSourceResolution(
        rows=raw_rows,
        fetched_at=fetched_at,
        from_cache=False,
        scope="live_search",
        active_sem_id=semester_id,
        active_sem_meta=final_sem_meta,
        cached_for_reuse=cached_for_reuse,
        truncated_upstream=truncated_upstream,
        upstream_total_rows=upstream_total_rows,
    )


def _fallback_search_source(
    exc: AuthRequiredError | UpstreamError,
    *,
    existing_catalog: dict[str, Any],
    cached_sem_id_str: str | None,
    cached_sem_int: int | None,
    cached_sem_meta: dict[str, Any] | None,
    cached_entry: dict[str, Any] | None,
    cached_entry_dt: datetime | None,
    cached_entry_is_empty: bool,
    cached_entry_fresh_empty: bool,
    campus_key: str | None,
    target_buildings: list[str],
    warnings: list[str],
) -> _SearchSourceResolution | None:
    """Degrade to non-empty stale `search_cache` first, else synced target-semester `catalog`, preserving `record_error=False`."""
    if isinstance(exc, AuthRequiredError) and not exc.record_error:
        return None
    if cached_entry is not None and not cached_entry_is_empty:
        rows = list(cached_entry.get("rows") or [])
        fetched_at = str(cached_entry.get("fetched_at"))
        sem_meta = cached_entry.get("semester") if isinstance(cached_entry.get("semester"), dict) else cached_sem_meta
        warnings.append(_format_search_fallback_warning(exc, f"已降级返回过期本地搜索缓存（{fetched_at}）。"))
        return _SearchSourceResolution(
            rows=rows,
            fetched_at=fetched_at,
            from_cache=True,
            scope="search_cache_stale",
            active_sem_id=cached_sem_int,
            active_sem_meta=sem_meta,
            stale=True,
            upstream_total_rows=_extract_entry_total_rows(cached_entry, len(rows)),
        )
    if cached_sem_id_str:
        fb_rows, fb_scope, fb_ts = _collect_complete_catalog_rows(
            existing_catalog,
            cached_sem_id_str,
            campus_key=campus_key,
            target_buildings=target_buildings or None,
        )
        if fb_scope:
            warnings.append(
                _format_search_fallback_warning(
                    exc,
                    "已降级检索本地已同步教学楼缓存（不含未同步教学楼及实验楼、体育场等场所）。",
                )
            )
            if cached_entry is not None and _empty_entry_supersedes_catalog(
                cached_entry_fresh_empty, cached_entry_dt, fb_ts
            ):
                warnings.append(
                    f"注意：本地搜索缓存于 {cached_entry.get('fetched_at')} 曾记录该查询为空结果，以上楼栋索引快照可能已过期。"
                )
            return _SearchSourceResolution(
                rows=fb_rows,
                fetched_at=fb_ts,
                from_cache=True,
                scope="catalog_fallback",
                active_sem_id=cached_sem_int,
                active_sem_meta=cached_sem_meta,
                stale=True,
                indexed_scope=fb_scope,
            )
    return None


def search_courses(
    paths: AppPaths,
    config: dict[str, Any],
    *,
    query_arg: str | None = None,
    teacher_arg: str | None = None,
    campus_arg: str | None = None,
    building_arg: str | None = None,
    date_arg: str | None = None,
    weekday_arg: str | None = None,
    limit: int = 8,
    fresh: bool = False,
    transport_factory: Callable[[], CatalogTransport],
    now_dt: datetime | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ttl_days: int = SEARCH_CACHE_TTL_DAYS,
    max_fetch_rows: int = SEARCH_MAX_FETCH_ROWS,
    max_cache_rows: int = SEARCH_CACHE_MAX_ROWS,
    max_cache_entries: int = SEARCH_CACHE_MAX_ENTRIES,
) -> dict[str, Any]:
    """Search school-wide courses/sections with TTL search_cache, complete-building catalog reuse, and live jwxt fallback."""
    query = (query_arg or "").strip() or None
    teacher = (teacher_arg or "").strip() or None
    if query is None and teacher is None:
        raise InvalidArgsError(
            "请至少提供 --query（课程名或代码）或 --teacher（教师姓名）之一。",
            hint="例如：nwpu-campus courses search --query 机器学习 或 --teacher 张某。",
            stage="arg_parse",
        )
    if date_arg is not None and weekday_arg is not None:
        raise InvalidArgsError(
            "--date 与 --weekday 不能同时使用。",
            hint="请按具体日期（--date today|tomorrow|YYYY-MM-DD）或按星期几（--weekday 1-7|周一）二选一筛选。",
            stage="arg_parse",
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise InvalidArgsError("--limit 必须为正整数。", stage="arg_parse")

    get_now: Callable[[], datetime] = (
        now_fn if now_fn is not None else (lambda: now_dt if now_dt is not None else now_campus())
    )
    current_now = get_now()
    today = current_now.date()
    debounce_sec = int(config.get("debounce_seconds", 15))
    default_campus = str(config.get("default_campus") or "changan")

    target_date = parse_target_date(date_arg, today=today) if date_arg is not None else None
    target_weekday = parse_weekday_arg(weekday_arg) if weekday_arg is not None else None
    campus_key, campus_scope, used_default_campus = _parse_search_campus_scope(
        campus_arg,
        default_campus=default_campus,
    )

    target_buildings: list[str] = []
    zone_filters: dict[str, set[str]] = {}
    if building_arg is not None and building_arg.strip():
        if campus_key is None:
            raise InvalidArgsError(
                "指定 --building 时不能同时传 --campus 全校。",
                hint="请指定具体校区（长安 或 友谊）或省略 --campus 使用默认校区。",
                stage="arg_parse",
            )
        available_buildings, _ = _resolve_catalog_building_metadata(paths, campus_key)
        target_buildings, zone_filters, _canon = resolve_building_targets(
            campus_key,
            building_arg,
            available_buildings,
        )

    cached_mc, existing_catalog, search_entries, _ver_ok = load_courses_all_parts(paths)
    fallback_sems = _get_fallback_jwxt_semesters(cached_mc) + _collect_search_cache_semesters(search_entries)
    warnings: list[str] = []

    cached_sem_id_str: str | None = None
    cached_sem_meta: dict[str, Any] | None = None
    cached_sem_mode: str | None = None
    if target_date is not None:
        exact_sem_id, exact_sem_meta, _exact_wk = find_catalog_semester_for_date(
            existing_catalog,
            target_date,
            fallback_semesters=fallback_sems,
        )
        if exact_sem_id is not None:
            cached_sem_id_str, cached_sem_meta, cached_sem_mode = exact_sem_id, exact_sem_meta, "covers_target_date"
    if cached_sem_id_str is None:
        cached_sem_id_str, cached_sem_meta, cached_sem_mode = select_catalog_semester_candidate(
            existing_catalog,
            today,
            fallback_semesters=fallback_sems,
        )
    cached_sem_int = int(cached_sem_id_str) if (cached_sem_id_str and cached_sem_id_str.isdigit()) else None

    cached_entry: dict[str, Any] | None = None
    cached_entry_dt: datetime | None = None
    if cached_sem_int is not None:
        cached_entry, cached_entry_dt = _find_cached_search_entry(
            search_entries,
            semester_id=cached_sem_int,
            query=query,
            teacher=teacher,
            campus_scope=campus_scope,
        )
    cached_entry_is_empty = cached_entry is not None and _is_empty_search_entry(cached_entry)
    cached_entry_fresh_empty = (
        cached_entry_is_empty
        and cached_entry_dt is not None
        and (current_now - cached_entry_dt) < timedelta(days=max(1, ttl_days))
    )

    resolved = _try_offline_search_source(
        existing_catalog=existing_catalog,
        cached_sem_id_str=cached_sem_id_str,
        cached_sem_int=cached_sem_int,
        cached_sem_meta=cached_sem_meta,
        cached_sem_mode=cached_sem_mode,
        cached_entry=cached_entry,
        cached_entry_dt=cached_entry_dt,
        cached_entry_is_empty=cached_entry_is_empty,
        cached_entry_fresh_empty=cached_entry_fresh_empty,
        campus_key=campus_key,
        target_buildings=target_buildings,
        fresh=fresh,
        current_now=current_now,
        today=today,
        ttl_days=ttl_days,
        debounce_sec=debounce_sec,
        warnings=warnings,
    )
    if resolved is None:
        try:
            resolved = _fetch_live_search_source(
                paths,
                existing_catalog=existing_catalog,
                fallback_sems=fallback_sems,
                query=query,
                teacher=teacher,
                campus_key=campus_key,
                campus_scope=campus_scope,
                target_date=target_date,
                today=today,
                get_now=get_now,
                transport_factory=transport_factory,
                ttl_days=ttl_days,
                max_fetch_rows=max_fetch_rows,
                max_cache_rows=max_cache_rows,
                max_cache_entries=max_cache_entries,
                warnings=warnings,
            )
        except (AuthRequiredError, UpstreamError) as exc:
            resolved = _fallback_search_source(
                exc,
                existing_catalog=existing_catalog,
                cached_sem_id_str=cached_sem_id_str,
                cached_sem_int=cached_sem_int,
                cached_sem_meta=cached_sem_meta,
                cached_entry=cached_entry,
                cached_entry_dt=cached_entry_dt,
                cached_entry_is_empty=cached_entry_is_empty,
                cached_entry_fresh_empty=cached_entry_fresh_empty,
                campus_key=campus_key,
                target_buildings=target_buildings,
                warnings=warnings,
            )
            if resolved is None:
                raise

    jwxt_week = compute_jwxt_week_for_date(resolved.active_sem_meta, target_date) if target_date is not None else None
    date_out_of_semester = target_date is not None and jwxt_week is None
    if date_out_of_semester:
        sem_m = resolved.active_sem_meta
        if isinstance(sem_m, dict) and sem_m.get("startDate") and sem_m.get("endDate"):
            warnings.append(
                f"目标日期 {target_date.isoformat()} 不在当前学期教学周范围（{sem_m['startDate']}–{sem_m['endDate']}）内。"
            )
        else:
            warnings.append(f"缺少当前学期起止日期元数据，无法将 {target_date.isoformat()} 换算为教学周次。")

    result = search_course_rows(
        resolved.rows,
        query=query,
        teacher=teacher,
        campus_key=campus_key,
        target_buildings=target_buildings or None,
        zone_filters=zone_filters or None,
        target_date=target_date,
        target_weekday=target_weekday,
        jwxt_week=jwxt_week,
        schedule_by_campus=_load_schedule_by_campus(paths),
        ref_date=today,
        limit=limit,
    )

    if result["total_matched"] == 0 and used_default_campus and campus_key in CAMPUS_DISPLAY and not date_out_of_semester:
        other_key = "youyi" if campus_key == "changan" else "changan"
        other_short = "友谊" if other_key == "youyi" else "长安"
        warnings.append(
            f"当前按默认校区（{CAMPUS_DISPLAY[campus_key]}）查询无结果，若课程开设在{CAMPUS_DISPLAY[other_key]}，请传 --campus {other_short} 或 --campus 全校。"
        )

    return {
        "ok": True,
        "fetched_at": resolved.fetched_at,
        "from_cache": resolved.from_cache,
        "source": "jwxt-lesson-search",
        "warnings": warnings,
        "data": {
            "semester": format_semester_summary(resolved.active_sem_meta, semester_id=resolved.active_sem_id),
            "query": {
                "query": query,
                "teacher": teacher,
                "campus_key": campus_key,
                "campus": CAMPUS_DISPLAY[campus_key] if campus_key in CAMPUS_DISPLAY else "全校",
                "buildings": target_buildings,
                "date": target_date.isoformat() if target_date is not None else None,
                "weekday": target_weekday,
                "week": jwxt_week,
                "limit": limit,
            },
            "coverage": {
                "scope": resolved.scope,
                "cached_for_reuse": resolved.cached_for_reuse,
                "truncated_upstream": resolved.truncated_upstream,
                "upstream_total_rows": resolved.upstream_total_rows,
                "indexed_scope": resolved.indexed_scope,
                "stale": resolved.stale,
            },
            "total_courses": result["total_courses"],
            "total_matched": result["total_matched"],
            "truncated": result["truncated"],
            "course_summary": result["course_summary"],
            "sections": result["sections"],
        },
    }
