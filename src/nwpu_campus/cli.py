"""Agent-First CLI entry point: UTF-8 compact JSON on stdout, whitelisted --debug JSONL on stderr."""

from __future__ import annotations

import argparse
import json
import os
import platform as py_platform
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nwpu_campus import __version__
from nwpu_campus.auth import (
    CredentialBackend,
    inspect_auth_status_offline,
    perform_login,
    perform_logout,
    resolve_auth,
)
from nwpu_campus.browser import BrowserSession, find_browser_executable, interactive_qr_login_unlocked, reset_browser_profile
from nwpu_campus.bus import query_bus_reservations, query_bus_trips
from nwpu_campus.campus import (
    normalize_campus,
    parse_ordered_floors,
    resolve_building_targets,
)
from nwpu_campus.catalog import search_courses, sync_course_catalog
from nwpu_campus.courses import query_my_courses
from nwpu_campus.errors import (
    EXIT_INVALID_ARGS,
    EXIT_OK,
    AmbiguousTargetError,
    AppError,
    DebugLogger,
    InternalError,
    InvalidArgsError,
    format_command_label,
    now_campus_iso,
)
from nwpu_campus.paths import AppPaths, directory_size_bytes, resolve_paths
from nwpu_campus.rooms import (
    query_free_rooms,
    query_room_detail,
    sync_metadata,
)
from nwpu_campus.rooms_clean import clean_meta_campus, get_meta_building_names
from nwpu_campus.store import (
    cache_freshness_summary,
    load_config,
    load_meta,
    load_sync_state,
    record_recent_error,
    save_config,
    summarize_meta_flags,
    update_config,
)


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


class _AgentArgumentParser(argparse.ArgumentParser):
    """Raise InvalidArgsError instead of printing raw usage text and calling sys.exit(2)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise InvalidArgsError(
            "命令行参数无效或缺少必填参数。",
            hint="请运行 nwpu-campus --help 或对应子命令 --help 查看参数说明。",
            stage="arg_parse",
        )


def _build_parser() -> _AgentArgumentParser:
    # Shared parent so --debug works before OR after any subcommand
    debug_parent = argparse.ArgumentParser(add_help=False)
    debug_parent.add_argument("--debug", action="store_true", default=argparse.SUPPRESS, help="向 stderr 输出脱敏白名单步骤 JSONL")

    parser = _AgentArgumentParser(
        prog="nwpu-campus",
        description="西工大校园日常 Agent-First CLI（空教室、校车、课表、配置、认证与诊断）",
        parents=[debug_parent],
    )
    parser.add_argument("--version", action="version", version=f"nwpu-campus {__version__}")

    sub = parser.add_subparsers(dest="group")

    sub.add_parser("status", parents=[debug_parent], help="纯离线只读自省与脱敏排障信息")

    rooms_p = sub.add_parser("rooms", parents=[debug_parent], help="空闲教室查询与元数据维护")
    rooms_sub = rooms_p.add_subparsers(dest="action")

    rf = rooms_sub.add_parser("free", parents=[debug_parent], help="查询空闲教室")
    rf.add_argument("--campus", default=None, help="校区：长安 | 友谊")
    rf.add_argument(
        "--building",
        action="append",
        default=None,
        help="教学楼或分区（可逗号分隔或重复传入，支持别名如 教西,教东、教西D、教西大楼、教西B2、教东B1、诚字楼）",
    )
    rf.add_argument("--date", default=None, help="日期：today | tomorrow | after_tomorrow | YYYY-MM-DD（也支持 今天/明天/后天）")
    rf.add_argument("--now", action="store_true", default=False, help="按当前校园时刻查询")
    rf.add_argument("--start-time", default=None, help="开始时间 HH:MM")
    rf.add_argument("--end-time", default=None, help="结束时间 HH:MM")
    rf.add_argument("--units", default=None, help="节次（如 7-13 或 5-6）")
    rf.add_argument("--min-continuous-units", type=int, default=None, help="分段与接力最短有效节数（默认 2）")
    rf.add_argument("--any-span", action="store_true", default=False, help="始终附带分段空教室与一跳接力推荐")
    rf.add_argument("--floor", default=None, help="楼层筛选（如 1-3 或 2）")
    rf.add_argument("--min-seats", type=int, default=None, help="最低上课座位数")
    rf.add_argument("--include-small", action="store_true", default=False, help="包含小型答疑间（默认排除上课座位数 ≤ 10 的房间）")
    rf.add_argument("--limit", type=int, default=20, help="最多返回条数（默认 20）")
    rf.add_argument("--fresh", action="store_true", default=False, help="跳过 TTL 强制实时刷新")

    rd = rooms_sub.add_parser("detail", parents=[debug_parent], help="单间教室全天逐节详情")
    rd.add_argument("--room", required=True, help="教室名称（如 教西D101）")
    rd.add_argument("--campus", default=None, help="校区：长安 | 友谊")
    rd.add_argument("--date", default=None, help="日期：today | tomorrow | after_tomorrow | YYYY-MM-DD（也支持 今天/明天/后天）")
    rd.add_argument("--fresh", action="store_true", default=False, help="跳过 TTL 强制实时刷新")

    rooms_sub.add_parser("sync-meta", parents=[debug_parent], help="同步官方作息表、教学楼与教室元数据字典")

    bus_p = sub.add_parser("bus", parents=[debug_parent], help="通勤校车班次余位与个人预约查询（只读）")
    bus_sub = bus_p.add_subparsers(dest="action")
    bt = bus_sub.add_parser("trips", parents=[debug_parent], help="查询指定日期通勤车班次与实时余位")
    bt.add_argument("--origin", default=None, help="起点校区或站点（如 长安、友谊）")
    bt.add_argument("--dest", default=None, help="终点校区或站点（如 友谊、长安）")
    bt.add_argument("--date", default=None, help="日期：today | tomorrow | after_tomorrow | YYYY-MM-DD（也支持 今天/明天/后天）")
    bt.add_argument("--after", default=None, help="仅看该时刻及之后发车（HH:MM）")
    bt.add_argument("--before", default=None, help="仅看该时刻及之前发车（HH:MM）")
    bt.add_argument("--available-only", action="store_true", default=False, help="仅保留当前可约（booking_status=open）班次")
    bt.add_argument("--include-departed", action="store_true", default=False, help="包含当日已发车班次（默认过滤）")
    bt.add_argument("--fresh", action="store_true", default=False, help="跳过短 TTL 强制实时刷新")

    br = bus_sub.add_parser("reservations", parents=[debug_parent], help="查询个人当前已预约校车记录（只读）")
    br.add_argument("--fresh", action="store_true", default=False, help="跳过短 TTL 强制实时刷新")

    courses_p = sub.add_parser("courses", parents=[debug_parent], help="个人课表查询、全校开课索引同步与全校搜课")
    courses_sub = courses_p.add_subparsers(dest="action")
    cm = courses_sub.add_parser("mine", parents=[debug_parent], help="查询个人课表（jwxt 主通道 + axxt 纯 HTTP 兜底）")
    cm.add_argument("--date", default=None, help="日期：today | tomorrow | after_tomorrow | YYYY-MM-DD（也支持 今天/明天/后天）")
    cm.add_argument("--week", default=None, help="按周查询：current（本周）或正整数周次（如 14）")
    cm.add_argument("--fresh", action="store_true", default=False, help="跳过缓存 TTL 强制刷新课表")

    cs = courses_sub.add_parser(
        "sync-catalog",
        parents=[debug_parent],
        help="按楼栋慢速同步当前学期全校开课索引（供 rooms detail 反查占用课程，支持断点续传）",
    )
    cs.add_argument("--campus", default=None, help="校区：长安 | 友谊（缺省读默认校区）")
    cs.add_argument(
        "--building",
        action="append",
        default=None,
        help="教学楼（可逗号分隔或重复传入，如 教西,教东、教西D、诚字楼；默认校区缺省时优先同步常用楼栋，否则全校区）",
    )
    cs.add_argument("--fresh", action="store_true", default=False, help="强制重拉当前学期已完成楼栋的开课索引")

    csearch = courses_sub.add_parser(
        "search",
        parents=[debug_parent],
        help="按课程名/代码或教师搜索全校开课详情（覆盖教学楼、实验楼、体育场与线上课，带 7 天搜索缓存）",
    )
    csearch.add_argument(
        "--query",
        default=None,
        help="课程名称关键字、课程代码或教学班号（如 机器学习、微积分、M01M11117、UMSG11001.01）",
    )
    csearch.add_argument("--teacher", default=None, help="授课教师姓名关键字")
    csearch.add_argument("--campus", default=None, help="校区：长安 | 友谊 | 全校（缺省读默认校区）")
    csearch.add_argument(
        "--building",
        action="append",
        default=None,
        help="教学楼或分区（可逗号分隔或重复传入，如 教西D、教西B2,教西C2、诚字楼）",
    )
    csearch.add_argument(
        "--date",
        default=None,
        help="按具体日期筛出当日有课的班次（已知起止日的跨学期日期会自动匹配对应学期）：today | tomorrow | after_tomorrow | YYYY-MM-DD",
    )
    csearch.add_argument("--weekday", default=None, help="按星期几筛选：1–7 或 周一–周日（与 --date 互斥）")
    csearch.add_argument("--limit", type=int, default=8, help="最多返回的明细教学班数量（默认 8；course_summary 始终全量汇总）")
    csearch.add_argument("--fresh", action="store_true", default=False, help="跳过 7 天搜索缓存强制联网查询最新开课信息")

    cfg_p = sub.add_parser("config", parents=[debug_parent], help="个人默认配置查看与修改")
    cfg_sub = cfg_p.add_subparsers(dest="action")
    cfg_sub.add_parser("show", parents=[debug_parent], help="查看当前配置")
    cfg_set = cfg_sub.add_parser("set", parents=[debug_parent], help="修改默认配置")
    cfg_set.add_argument("--campus", default=None, help="默认校区：长安 | 友谊")
    cfg_set.add_argument(
        "--buildings",
        action="append",
        default=None,
        help="常去教学楼或分区（可逗号分隔或重复传入，如 教西大楼、教西B2,教西D、教东B1、诚字楼；传空字符串清空）",
    )
    cfg_set.add_argument("--preferred-floors", default=None, help="偏好楼层（软排序优先不过滤，如 2-3 或 2,3；传空字符串清空）")
    cfg_set.add_argument("--ttl-frequent", type=int, default=None, help="常去楼栋缓存 TTL（分钟）")
    cfg_set.add_argument("--ttl-all", type=int, default=None, help="全校区缓存 TTL（分钟）")

    auth_p = sub.add_parser("auth", parents=[debug_parent], help="登录与退出")
    auth_sub = auth_p.add_subparsers(dest="action")
    auth_login = auth_sub.add_parser("login", parents=[debug_parent], help="交互式登录获取 30 天 idToken 或扫码登录")
    auth_login.add_argument("--qr", action="store_true", default=False, help="使用浏览器扫码降级登录")
    auth_logout = auth_sub.add_parser("logout", parents=[debug_parent], help="安全退出登录并清理私有缓存与会话")
    auth_logout.add_argument("--all", dest="remove_all", action="store_true", default=False, help="连同公共缓存一并清理")

    sys_p = sub.add_parser("system", parents=[debug_parent], help="运行环境维护")
    sys_sub = sys_p.add_subparsers(dest="action")
    sys_sub.add_parser("reset-browser", parents=[debug_parent], help="安全清空并重建专用浏览器运行目录")

    return parser


def _collect_declared_cli_tokens(parser: argparse.ArgumentParser) -> tuple[frozenset[str], frozenset[str]]:
    declared_flags: set[str] = set()
    declared_subcommands: set[str] = set()
    stack: list[argparse.ArgumentParser] = [parser]
    while stack:
        cur = stack.pop()
        for action in cur._actions:
            for opt in action.option_strings:
                declared_flags.add(opt)
            if isinstance(action, argparse._SubParsersAction):
                declared_subcommands.update(action.choices.keys())
                stack.extend(action.choices.values())
    return frozenset(declared_flags), frozenset(declared_subcommands)


_DECLARED_FLAGS, _KNOWN_SUBCOMMANDS = _collect_declared_cli_tokens(_build_parser())


def _extract_command_label(argv: list[str]) -> str:
    """Extract only parser-declared subcommands and flag names (never unknown flags or values)."""
    subcommands: list[str] = []
    flags: list[str] = []
    for tok in argv:
        if tok.startswith("-"):
            flag_name = tok.split("=", 1)[0]
            if flag_name in _DECLARED_FLAGS:
                flags.append(flag_name)
        elif tok in _KNOWN_SUBCOMMANDS and len(subcommands) < 2:
            subcommands.append(tok)
    return format_command_label(subcommands, flags)


def _handle_status(
    paths: AppPaths,
    *,
    credential_backend: CredentialBackend | None = None,
) -> dict[str, Any]:
    """Offline, read-only self-check safe to paste directly into bug reports."""
    cfg, cfg_warnings = load_config(paths, create_if_missing=False, allow_write=False)
    state, state_warnings = load_sync_state(paths, allow_write=False)
    auth_info = inspect_auth_status_offline(paths, credential_backend=credential_backend)
    browser_exe = find_browser_executable()
    profile_mb = round(directory_size_bytes(paths.chrome_profile_dir) / (1024 * 1024), 2)
    in_git = paths.in_git_worktree()

    warnings = list(cfg_warnings) + list(state_warnings)
    if in_git:
        warnings.append("检测到当前数据或缓存目录位于 Git 工作树中，请勿将个人数据或 chrome-profile 提交到 Git。")

    return {
        "ok": True,
        "fetched_at": None,
        "from_cache": True,
        "source": "local-status",
        "warnings": warnings,
        "data": {
            "version": __version__,
            "os": py_platform.system(),
            "python": py_platform.python_version(),
            "paths": {
                "data_dir": paths.data_dir_display,
                "data_dir_custom": paths.data_dir_custom,
                "cache_dir": paths.cache_dir_display,
                "cache_dir_custom": paths.cache_dir_custom,
                "in_git_worktree": in_git,
            },
            "browser": {
                "found": browser_exe is not None,
                "executable_name": browser_exe.name if browser_exe is not None else None,
                "profile_exists": paths.chrome_profile_dir.exists(),
                "profile_size_mb": profile_mb,
                "profile_note": "chrome-profile contains active browser cookies; never share in Issues",
            },
            "auth": auth_info,
            "config": cfg,
            "caches": cache_freshness_summary(paths),
            "recent_errors": list(state.get("recent_errors") or []),
        },
    }


def _join_repeated_flag(values: list[str] | None) -> str | None:
    """Merge repeated flag occurrences (e.g. `--building 教西D --building 教西A`) while preserving empty-string clear."""
    if values is None:
        return None
    non_empty = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    return ",".join(non_empty)


def _emit_json(payload: dict[str, Any]) -> bool:
    """Emit compact UTF-8 JSON on stdout; return False cleanly on BrokenPipeError."""
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        return True
    except BrokenPipeError:
        return False


@dataclass(frozen=True)
class _CliContext:
    paths: AppPaths
    credential_backend: CredentialBackend | None
    transport_factory_override: Any
    axxt_client_factory_override: Any
    auth_verifier: Any
    debug: DebugLogger
    now_dt: Any
    now_fn: Any

    def effective_now(self) -> Any:
        return self.now_fn() if self.now_fn is not None else self.now_dt


def _prepend_warnings(resp: dict[str, Any], prefix_warns: list[str]) -> dict[str, Any]:
    if prefix_warns:
        resp["warnings"] = prefix_warns + list(resp.get("warnings") or [])
    return resp


def _make_bound_transport_factory(ctx: _CliContext, cfg: dict[str, Any], auth_ctx: Any) -> Any:
    if ctx.transport_factory_override is not None:
        return ctx.transport_factory_override

    def _factory() -> BrowserSession:
        return BrowserSession(
            ctx.paths,
            auth_ctx,
            headless=True,
            max_profile_mb=int(cfg.get("max_profile_mb", 200)),
            debug=ctx.debug,
        )

    return _factory


def _make_lazy_transport_factory(
    ctx: _CliContext,
    cfg: dict[str, Any],
    auth_warns_out: list[str],
    *,
    now_getter: Callable[[], Any],
) -> Any:
    if ctx.transport_factory_override is not None:
        return ctx.transport_factory_override

    def _factory() -> BrowserSession:
        auth_ctx, auth_warns = resolve_auth(
            ctx.paths,
            credential_backend=ctx.credential_backend,
            verifier=ctx.auth_verifier,
            debug=ctx.debug,
            now=now_getter(),
        )
        auth_warns_out.extend(auth_warns)
        return BrowserSession(
            ctx.paths,
            auth_ctx,
            headless=True,
            max_profile_mb=int(cfg.get("max_profile_mb", 200)),
            debug=ctx.debug,
        )

    return _factory


def _cmd_config(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    action = getattr(args, "action", None)
    if action == "show":
        cfg, warns = load_config(ctx.paths, create_if_missing=False, allow_write=False)
        return {
            "ok": True,
            "fetched_at": None,
            "from_cache": True,
            "source": "local-config",
            "warnings": warns,
            "data": cfg,
        }
    if action == "set":
        if (
            args.campus is None
            and args.buildings is None
            and args.preferred_floors is None
            and args.ttl_frequent is None
            and args.ttl_all is None
        ):
            raise InvalidArgsError(
                "未指定任何待修改的配置项。",
                hint="示例：nwpu-campus config set --campus 长安 --buildings 教西大楼 --preferred-floors 2-3",
                stage="arg_parse",
            )
        if args.ttl_frequent is not None and not (5 <= args.ttl_frequent <= 1440):
            raise InvalidArgsError("--ttl-frequent 须在 5–1440 分钟之间。", stage="arg_parse")
        if args.ttl_all is not None and not (5 <= args.ttl_all <= 1440):
            raise InvalidArgsError("--ttl-all 须在 5–1440 分钟之间。", stage="arg_parse")
        parsed_campus = normalize_campus(args.campus) if args.campus is not None else None
        parsed_pref_floors: list[int] | None = None
        if args.preferred_floors is not None:
            parsed_pref_floors = [] if args.preferred_floors.strip() == "" else parse_ordered_floors(args.preferred_floors)
        buildings_arg = _join_repeated_flag(args.buildings)

        def _mutate_config(cur_cfg: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
            updates: dict[str, Any] = {}
            extra_warns: list[str] = []
            old_campus = str(cur_cfg["default_campus"])
            campus_key = parsed_campus if parsed_campus is not None else old_campus
            if parsed_campus is not None:
                updates["default_campus"] = campus_key
            if buildings_arg is not None:
                if buildings_arg == "":
                    updates["default_buildings"] = []
                else:
                    meta = load_meta(ctx.paths)
                    _, _, canonical_targets = resolve_building_targets(
                        campus_key, buildings_arg, get_meta_building_names(meta, campus_key)
                    )
                    updates["default_buildings"] = canonical_targets
            elif parsed_campus is not None and campus_key != old_campus and cur_cfg.get("default_buildings"):
                updates["default_buildings"] = []
                extra_warns.append("切换默认校区已清空原校区的常用楼栋配置。")
            if parsed_pref_floors is not None:
                updates["preferred_floors"] = parsed_pref_floors
            if args.ttl_frequent is not None:
                updates["ttl_frequent_minutes"] = args.ttl_frequent
            if args.ttl_all is not None:
                updates["ttl_all_minutes"] = args.ttl_all
            return updates, extra_warns

        new_cfg, warns = update_config(ctx.paths, _mutate_config)
        return {
            "ok": True,
            "fetched_at": None,
            "from_cache": False,
            "source": "local-config",
            "warnings": warns,
            "data": new_cfg,
        }
    raise InvalidArgsError("缺少 config 子命令（show 或 set）。", stage="arg_parse")


def _cmd_system(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    if getattr(args, "action", None) == "reset-browser":
        warns = reset_browser_profile(ctx.paths)
        return {
            "ok": True,
            "fetched_at": None,
            "from_cache": False,
            "source": "local-system",
            "warnings": warns,
            "data": {"browser_profile_reset": True},
        }
    raise InvalidArgsError("缺少 system 子命令（reset-browser）。", stage="arg_parse")


def _run_first_login_onboarding(paths: AppPaths) -> tuple[dict[str, Any], list[str]]:
    """Initialize config.json on first CLI login, prompting campus/buildings when stdin is a TTY."""
    warnings: list[str] = []
    default_campus = "changan"
    default_buildings: list[str] = []
    if sys.stdin.isatty():
        try:
            sys.stderr.write("首次登录，请选择默认校区 [1=长安校区(默认), 2=友谊校区]: ")
            sys.stderr.flush()
            choice = input("").strip()
            if choice in ("2", "友谊", "友谊校区", "youyi"):
                default_campus = "youyi"

            existing_meta = load_meta(paths)
            known_bldgs = get_meta_building_names(existing_meta, default_campus)
            bldg_list_hint = "、".join(known_bldgs)
            sys.stderr.write(
                f"可选：请输入常去教学楼或分区（逗号分隔，支持简称如 教西大楼/教西B2；当前可选：{bldg_list_hint}；直接回车默认查全校区）: "
            )
            sys.stderr.flush()
            raw_bldgs = input("").strip()
            if raw_bldgs:
                try:
                    _, _, default_buildings = resolve_building_targets(
                        default_campus, raw_bldgs, available_buildings=known_bldgs
                    )
                except (InvalidArgsError, AmbiguousTargetError):
                    warnings.append(
                        "首次登录输入的常去教学楼未能唯一识别，已暂留空（默认查全校区）；若有新建楼栋请先运行 nwpu-campus rooms sync-meta，再运行 nwpu-campus config set --buildings 修改。"
                    )
        except (EOFError, OSError):
            pass
    cfg, cfg_warn = save_config(
        paths,
        {"default_campus": default_campus, "default_buildings": default_buildings},
    )
    warnings.extend(cfg_warn)
    return cfg, warnings


def _cmd_auth(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    action = getattr(args, "action", None)
    if action == "login":
        qr_mode = bool(args.qr)
        data, warns = perform_login(
            ctx.paths,
            qr=qr_mode,
            credential_backend=ctx.credential_backend,
            debug=ctx.debug,
            qr_login_fn=interactive_qr_login_unlocked if qr_mode else None,
        )
        if not ctx.paths.config_file.exists():
            cfg, onboard_warns = _run_first_login_onboarding(ctx.paths)
            warns.extend(onboard_warns)
            data["default_campus"] = cfg["default_campus"]
            data["default_buildings"] = cfg["default_buildings"]
        return {
            "ok": True,
            "fetched_at": now_campus_iso(),
            "from_cache": False,
            "source": "auth",
            "warnings": warns,
            "data": data,
        }
    if action == "logout":
        data, warns = perform_logout(
            ctx.paths,
            remove_all=bool(args.remove_all),
            credential_backend=ctx.credential_backend,
        )
        return {
            "ok": True,
            "fetched_at": None,
            "from_cache": False,
            "source": "auth",
            "warnings": warns,
            "data": data,
        }
    raise InvalidArgsError("缺少 auth 子命令（login 或 logout）。", stage="arg_parse")


def _cmd_rooms(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    action = getattr(args, "action", None)
    cfg, cfg_warns = load_config(ctx.paths, create_if_missing=False, allow_write=True)
    auth_warns: list[str] = []
    tf = _make_lazy_transport_factory(ctx, cfg, auth_warns, now_getter=ctx.effective_now)

    if action == "sync-meta":
        transport = tf()
        with transport:
            meta_doc, sync_warns = sync_metadata(ctx.paths, transport, now_dt=ctx.effective_now())
        jwxt_avail, _perm_denied, meta_degraded = summarize_meta_flags(meta_doc)
        campuses_summary: dict[str, dict[str, int]] = {}
        for campus_key in meta_doc.get("campuses") or {}:
            cc = clean_meta_campus(meta_doc, campus_key)
            campuses_summary[campus_key] = {
                "building_count": len(cc.buildings),
                "week_count": len(cc.weeks),
                "room_count": sum(len(rlist) for rlist in cc.archive_by_building.values()),
            }
        return {
            "ok": True,
            "fetched_at": meta_doc.get("synced_at"),
            "from_cache": False,
            "source": "idle-classroom+jwxt" if jwxt_avail else "idle-classroom",
            "warnings": cfg_warns + auth_warns + sync_warns,
            "data": {
                "synced_at": meta_doc.get("synced_at"),
                "jwxt_available": jwxt_avail,
                "metadata_degraded": meta_degraded,
                "campuses": campuses_summary,
            },
        }

    if action == "free":
        explicit_min = args.min_continuous_units is not None
        resp = query_free_rooms(
            ctx.paths,
            cfg,
            campus_arg=args.campus,
            building_arg=_join_repeated_flag(args.building),
            date_arg=args.date,
            use_now=bool(args.now),
            start_time_arg=args.start_time,
            end_time_arg=args.end_time,
            units_arg=args.units,
            min_continuous_units=args.min_continuous_units if explicit_min else 2,
            min_continuous_units_explicit=explicit_min,
            any_span=bool(args.any_span),
            floor_arg=args.floor,
            min_seats=args.min_seats,
            include_small=bool(args.include_small),
            limit=args.limit,
            fresh=bool(args.fresh),
            transport_factory=tf,
            now_dt=ctx.now_dt,
            now_fn=ctx.now_fn,
        )
        return _prepend_warnings(resp, cfg_warns + auth_warns)

    if action == "detail":
        resp = query_room_detail(
            ctx.paths,
            cfg,
            room_arg=args.room,
            campus_arg=args.campus,
            date_arg=args.date,
            fresh=bool(args.fresh),
            transport_factory=tf,
            now_dt=ctx.now_dt,
            now_fn=ctx.now_fn,
        )
        return _prepend_warnings(resp, cfg_warns + auth_warns)

    raise InvalidArgsError("缺少 rooms 子命令（free、detail 或 sync-meta）。", stage="arg_parse")


def _cmd_bus(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    action = getattr(args, "action", None)
    if action not in ("trips", "reservations"):
        raise InvalidArgsError("缺少 bus 子命令（trips 或 reservations）。", stage="arg_parse")

    cfg, cfg_warns = load_config(ctx.paths, create_if_missing=False, allow_write=True)
    auth_ctx, auth_warns = resolve_auth(
        ctx.paths,
        credential_backend=ctx.credential_backend,
        verifier=ctx.auth_verifier,
        debug=ctx.debug,
        now=ctx.effective_now(),
    )
    tf = _make_bound_transport_factory(ctx, cfg, auth_ctx)

    if action == "trips":
        resp = query_bus_trips(
            ctx.paths,
            cfg,
            auth_ctx,
            origin_arg=args.origin,
            dest_arg=args.dest,
            date_arg=args.date,
            after_arg=args.after,
            before_arg=args.before,
            available_only=bool(args.available_only),
            include_departed=bool(args.include_departed),
            fresh=bool(args.fresh),
            transport_factory=tf,
            now_dt=ctx.now_dt,
            now_fn=ctx.now_fn,
        )
    else:
        resp = query_bus_reservations(
            ctx.paths,
            cfg,
            auth_ctx,
            fresh=bool(args.fresh),
            transport_factory=tf,
            now_dt=ctx.now_dt,
            now_fn=ctx.now_fn,
        )
    return _prepend_warnings(resp, cfg_warns + auth_warns)


def _cmd_courses(args: argparse.Namespace, ctx: _CliContext) -> dict[str, Any]:
    action = getattr(args, "action", None)
    if action not in ("mine", "sync-catalog", "search"):
        raise InvalidArgsError("缺少 courses 子命令（mine、sync-catalog 或 search）。", stage="arg_parse")

    cfg, cfg_warns = load_config(ctx.paths, create_if_missing=False, allow_write=True)
    effective_now = ctx.effective_now()

    if action in ("sync-catalog", "search"):
        auth_warns_cat: list[str] = []
        tf_cat = _make_lazy_transport_factory(ctx, cfg, auth_warns_cat, now_getter=lambda: effective_now)
        if action == "sync-catalog":
            resp = sync_course_catalog(
                ctx.paths,
                cfg,
                campus_arg=args.campus,
                building_arg=_join_repeated_flag(args.building),
                fresh=bool(args.fresh),
                transport_factory=tf_cat,
                now_dt=ctx.now_dt,
                now_fn=ctx.now_fn,
            )
        else:
            resp = search_courses(
                ctx.paths,
                cfg,
                query_arg=args.query,
                teacher_arg=args.teacher,
                campus_arg=args.campus,
                building_arg=_join_repeated_flag(args.building),
                date_arg=args.date,
                weekday_arg=args.weekday,
                limit=args.limit,
                fresh=bool(args.fresh),
                transport_factory=tf_cat,
                now_dt=ctx.now_dt,
                now_fn=ctx.now_fn,
            )
        return _prepend_warnings(resp, cfg_warns + auth_warns_cat)

    auth_ctx, auth_warns = resolve_auth(
        ctx.paths,
        credential_backend=ctx.credential_backend,
        verifier=ctx.auth_verifier,
        debug=ctx.debug,
        now=effective_now,
    )
    tf = _make_bound_transport_factory(ctx, cfg, auth_ctx)
    resp = query_my_courses(
        ctx.paths,
        cfg,
        auth_ctx,
        date_arg=args.date,
        week_arg=args.week,
        fresh=bool(args.fresh),
        transport_factory=tf,
        axxt_client_factory=ctx.axxt_client_factory_override,
        debug=ctx.debug,
        now_dt=ctx.now_dt,
        now_fn=ctx.now_fn,
    )
    return _prepend_warnings(resp, cfg_warns + auth_warns)


_COMMAND_GROUP_HANDLERS = {
    "status": lambda _args, ctx: _handle_status(ctx.paths, credential_backend=ctx.credential_backend),
    "config": _cmd_config,
    "system": _cmd_system,
    "auth": _cmd_auth,
    "rooms": _cmd_rooms,
    "bus": _cmd_bus,
    "courses": _cmd_courses,
}


def run_cli(
    argv: list[str] | None = None,
    *,
    paths: AppPaths | None = None,
    credential_backend: CredentialBackend | None = None,
    transport_factory_override: Any = None,
    axxt_client_factory_override: Any = None,
    auth_verifier: Any = None,
    now_dt: Any = None,
    now_fn: Any = None,
) -> int:
    """Execute CLI and return deterministic exit code (injectable for unit tests)."""
    _configure_utf8_streams()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cmd_label = _extract_command_label(raw_argv)
    debug_enabled = "--debug" in raw_argv
    debug = DebugLogger(enabled=debug_enabled, command=cmd_label)
    started = time.monotonic()
    resolved_paths = paths if paths is not None else resolve_paths()
    group: str | None = None

    def _is_read_only_status() -> bool:
        return group == "status" or cmd_label == "status" or cmd_label.startswith("status ")

    try:
        parser = _build_parser()
        args = parser.parse_args(raw_argv)
        group = getattr(args, "group", None)
        if not group:
            raise InvalidArgsError(
                "缺少子命令。",
                hint="可用子命令：status、rooms、bus、courses、config、auth、system（加 --help 查看详情）。",
                stage="arg_parse",
            )
        handler = _COMMAND_GROUP_HANDLERS.get(group)
        if handler is None:
            raise InvalidArgsError("未识别的子命令。", stage="arg_parse")
        ctx = _CliContext(
            paths=resolved_paths,
            credential_backend=credential_backend,
            transport_factory_override=transport_factory_override,
            axxt_client_factory_override=axxt_client_factory_override,
            auth_verifier=auth_verifier,
            debug=debug,
            now_dt=now_dt,
            now_fn=now_fn,
        )
        _emit_json(handler(args, ctx))
        return EXIT_OK

    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_INVALID_ARGS
        return code
    except BrokenPipeError:
        # Early pipe close (e.g. `| head`): exit cleanly without recording an error.
        return EXIT_OK
    except AppError as exc:
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        payload, diag = exc.to_response(command=cmd_label, elapsed_ms=elapsed_ms)
        if debug_enabled:
            debug.emit(
                diag.stage,
                endpoint_template=diag.endpoint_template,
                http_status=diag.http_status,
                error_code=diag.error_code,
                exception_type=diag.exception_type,
                final_page_category=diag.final_page_category,
                schema_diff=diag.schema_diff,
            )
        if exc.record_error and not _is_read_only_status():
            record_recent_error(resolved_paths, diag.to_dict())
        _emit_json(payload)
        return exc.exit_code
    except Exception as exc:
        # Never leak raw tracebacks or str(exc) to stdout/stderr.
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        internal = InternalError(
            "发生未预期的内部错误。",
            hint="请运行 nwpu-campus status 并将脱敏诊断信息连同复现命令提交 Issue。",
            stage="compute",
            exception_type=type(exc).__name__,
        )
        payload, diag = internal.to_response(command=cmd_label, elapsed_ms=elapsed_ms)
        if debug_enabled:
            debug.emit(diag.stage, error_code=diag.error_code, exception_type=diag.exception_type)
        if not _is_read_only_status():
            record_recent_error(resolved_paths, diag.to_dict())
        _emit_json(payload)
        return internal.exit_code


def _install_signal_handlers() -> list[tuple[int, Any]]:
    """Translate SIGTERM (and POSIX SIGHUP) into SystemExit in CLI entrypoint so `with` cleanup runs."""
    previous: list[tuple[int, Any]] = []

    def _handle_termination_signal(signum: int, _frame: Any) -> None:
        signal.signal(signum, signal.SIG_DFL)
        raise SystemExit(128 + signum)

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                old = signal.signal(sig, _handle_termination_signal)
                previous.append((sig, old))
            except (OSError, ValueError):
                pass
    return previous


def main() -> int:
    previous_handlers = _install_signal_handlers()
    try:
        code = run_cli()
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull, sys.stdout.fileno())
                finally:
                    os.close(devnull)
            except OSError:
                pass
        return code
    finally:
        for sig, old in previous_handlers:
            try:
                signal.signal(sig, old)
            except (OSError, ValueError):
                pass


if __name__ == "__main__":
    sys.exit(main())
