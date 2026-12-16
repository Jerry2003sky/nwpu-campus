"""Deterministic error codes, sanitized diagnostics, and --debug JSONL stream."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TextIO

CAMPUS_TZ = timezone(timedelta(hours=8))

EXIT_OK = 0
EXIT_INTERNAL_ERROR = 1
EXIT_INVALID_ARGS = 2
EXIT_AUTH = 10
EXIT_OUT_OF_SEMESTER = 11
EXIT_AMBIGUOUS_TARGET = 12
EXIT_UPSTREAM_ERROR = 20

VALID_STAGES = frozenset(
    {
        "arg_parse",
        "config_load",
        "auth_load",
        "browser_launch",
        "cas_sso",
        "ruishu_challenge",
        "api_fetch",
        "schema_parse",
        "compute",
        "store_write",
    }
)

VALID_PAGE_CATEGORIES = frozenset(
    {
        "known_target",
        "cas_login",
        "jwxt_local_login",
        "multi_student_select",
        "access_denied",
        "unknown_page",
    }
)

COMMON_ENVELOPE_KEYS = frozenset({"code", "msg", "message", "success", "status", "data"})

# Response keys outside these whitelists are never echoed verbatim (only counted).
ENDPOINT_KNOWN_KEYS: dict[str, frozenset[str]] = {
    "idle-classroom:cas-login": COMMON_ENVELOPE_KEYS,
    "idle-classroom:campus": COMMON_ENVELOPE_KEYS,
    "idle-classroom:building/{campus}": COMMON_ENVELOPE_KEYS,
    "idle-classroom:week/{campus}": COMMON_ENVELOPE_KEYS
    | frozenset({"semesterName", "weekOfSemester", "startDay", "endDay", "startDate", "endDate", "startDateOfWeek", "endDateOfWeek", "week", "current"}),
    "idle-classroom:classroom": COMMON_ENVELOPE_KEYS
    | frozenset({"countMap", "classroomName", "unitList", "isIdle"}),
    "jwxt:sso-login": COMMON_ENVELOPE_KEYS,
    "jwxt:room-free": COMMON_ENVELOPE_KEYS,
    "jwxt:get-table-layout-campus": COMMON_ENVELOPE_KEYS
    | frozenset({"startDate", "changeMonth", "changeDayOfMonth", "courseUnits", "time", "changeTime", "name", "value", "dayPart"}),
    "jwxt:get-buildings": COMMON_ENVELOPE_KEYS | frozenset({"id", "nameZh", "code", "campus"}),
    "jwxt:get-rooms": COMMON_ENVELOPE_KEYS
    | frozenset({"id", "nameZh", "code", "floor", "virtual", "seatsForLesson", "enabled", "experiment"}),
    "jwxt:free-list": COMMON_ENVELOPE_KEYS
    | frozenset({"roomList", "id", "nameZh", "code", "building", "roomType", "floor", "virtual", "seatsForLesson", "seats"}),
    "jwxt:course-table": COMMON_ENVELOPE_KEYS | frozenset({"semesters", "dataId", "studentId", "semesterId"}),
    "jwxt:course-table/print-data/{studentId}": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "studentTableVm",
            "activities",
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
        }
    ),
    "jwxt:lesson-search": COMMON_ENVELOPE_KEYS | frozenset({"identify", "semester_id", "semesterId", "semesters"}),
    "jwxt:lesson-search/search/{identify}": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "_page_",
            "_sorts_",
            "currentPage",
            "rowsInPage",
            "rowsPerPage",
            "totalRows",
            "totalPages",
            "code",
            "nameZh",
            "course",
            "semester",
            "campus",
            "scheduleText",
            "dateTimePlaceText",
            "dateTimePlacePersonText",
            "textZh",
            "teacherAssignmentList",
            "teacherAssignmentString",
        }
    ),
    "hq-bus:h5-login": COMMON_ENVELOPE_KEYS | frozenset({"isSuccess", "IsOpenDialog"}),
    "hq-bus:get-route-by-type": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "isSuccess",
            "IsOpenDialog",
            "filteredBusRoutes",
            "reservationDays",
            "isNeedServerTime",
            "Objid",
            "Type",
            "Name",
            "StartStation",
            "EndStation",
            "StudentCharge",
            "TeacherStaffCharge",
            "TQYYXZTS",
            "YYWYXZTS",
            "JCTQYYXZTS",
        }
    ),
    "hq-bus:get-reserve-info-list": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "isSuccess",
            "IsOpenDialog",
            "objId",
            "rq",
            "fcsj",
            "yyrs",
            "kyyrs",
            "sfkyy",
            "tsxx",
            "yyjzxx",
            "xshyrs",
            "jshyrs",
            "zhyrs",
            "bcms",
        }
    ),
    "hq-bus:get-my-appointment": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "isSuccess",
            "IsOpenDialog",
            "list",
            "List",
            "isNeedServerTime",
            "yydh",
            "YYDH",
            "yyzt",
            "YYZT",
            "xlmc",
            "XLMC",
            "ccrq",
            "CCRQ",
            "yyrq",
            "YYRQ",
            "fcsj",
            "FCSJ",
            "sjd",
            "SJD",
            "fy",
            "FY",
            "shr",
            "SHR",
            "yktyfddh",
            "YKTYFDDH",
            "yyxz",
            "YYXZ",
        }
    ),
    "uis:cas-login": COMMON_ENVELOPE_KEYS,
    "token:mfa-detect": COMMON_ENVELOPE_KEYS | frozenset({"state", "need", "mfaEnabled"}),
    "token:mfa-init": COMMON_ENVELOPE_KEYS | frozenset({"gid", "state", "securePhone"}),
    "uis:securephone-send": COMMON_ENVELOPE_KEYS | frozenset({"result", "status"}),
    "uis:securephone-valid": COMMON_ENVELOPE_KEYS | frozenset({"state", "result", "status"}),
    "token:password-login": COMMON_ENVELOPE_KEYS | frozenset({"idToken", "userToken", "token"}),
    "axxt:semester-list": COMMON_ENVELOPE_KEYS
    | frozenset({"requestId", "error", "list", "id", "name", "current_semester", "semester_list"}),
    "axxt:semester-week-list": COMMON_ENVELOPE_KEYS
    | frozenset({"requestId", "error", "week_list", "week", "start_time", "end_time", "startTime", "endTime", "start_date", "end_date"}),
    "axxt:my-course-schedule": COMMON_ENVELOPE_KEYS
    | frozenset(
        {
            "requestId",
            "error",
            "course_name",
            "courseName",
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
        }
    ),
}

ENDPOINT_TEMPLATES = frozenset(ENDPOINT_KNOWN_KEYS.keys())


def now_campus_iso() -> str:
    return datetime.now(CAMPUS_TZ).isoformat(timespec="seconds")


def sanitize_stage(stage: str | None) -> str:
    if stage in VALID_STAGES:
        return stage
    return "compute"


def sanitize_endpoint(endpoint_template: str | None) -> str | None:
    if endpoint_template in ENDPOINT_TEMPLATES:
        return endpoint_template
    return None


def sanitize_page_category(category: str | None) -> str | None:
    if category in VALID_PAGE_CATEGORIES:
        return category
    return None


def build_schema_diff(
    endpoint_template: str | None,
    expected_keys: list[str],
    payload: Any,
) -> dict[str, Any]:
    """Build a zero-dynamic-string schema_diff strictly from static whitelists."""
    ep = sanitize_endpoint(endpoint_template)
    allowed = set(ENDPOINT_KNOWN_KEYS.get(ep, COMMON_ENVELOPE_KEYS)) | set(expected_keys)

    if isinstance(payload, dict):
        actual_type = "dict"
        present = {k for k in payload.keys() if isinstance(k, str)}
        matched = sorted(k for k in present if k in allowed)
        missing = [k for k in expected_keys if k not in present]
        unexpected_count = sum(1 for k in payload.keys() if not isinstance(k, str) or k not in allowed)
    elif isinstance(payload, list):
        actual_type = "list"
        matched = []
        missing = list(expected_keys)
        unexpected_count = 0
    elif isinstance(payload, str):
        low = payload.lstrip()[:256].lower()
        if any(tok in low for tok in ("<!doctype", "<html", "<meta", "<script", "<body")):
            actual_type = "html"
        else:
            actual_type = "other"
        matched = []
        missing = list(expected_keys)
        unexpected_count = 0
    else:
        actual_type = "other"
        matched = []
        missing = list(expected_keys)
        unexpected_count = 0

    return {
        "expected_keys": list(expected_keys),
        "matched_known_keys": matched,
        "missing_keys": missing,
        "actual_type": actual_type,
        "unexpected_key_count": unexpected_count,
    }


@dataclass(slots=True)
class Diagnostic:
    """Strictly whitelisted, zero-PII diagnostic payload."""

    timestamp: str
    command: str
    stage: str
    endpoint_template: str | None
    http_status: int | None
    error_code: str
    elapsed_ms: int
    exception_type: str | None
    final_page_category: str | None
    schema_diff: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "command": self.command,
            "stage": sanitize_stage(self.stage),
            "endpoint_template": sanitize_endpoint(self.endpoint_template),
            "http_status": self.http_status if isinstance(self.http_status, int) else None,
            "error_code": self.error_code,
            "elapsed_ms": max(0, int(self.elapsed_ms)),
            "exception_type": self.exception_type,
            "final_page_category": sanitize_page_category(self.final_page_category),
            "schema_diff": self.schema_diff,
        }


class DebugLogger:
    """Whitelisted JSONL debug event stream written solely to stderr."""

    def __init__(
        self,
        enabled: bool = False,
        command: str = "",
        stream: TextIO | None = None,
    ) -> None:
        self.enabled = enabled
        self.command = command
        self.stream = stream if stream is not None else sys.stderr
        self.started_at = time.monotonic()

    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self.started_at) * 1000))

    def emit(
        self,
        stage: str,
        *,
        endpoint_template: str | None = None,
        http_status: int | None = None,
        error_code: str | None = None,
        exception_type: str | None = None,
        final_page_category: str | None = None,
        schema_diff: dict[str, Any] | None = None,
    ) -> None:
        if not self.enabled:
            return
        record = {
            "timestamp": now_campus_iso(),
            "command": self.command,
            "stage": sanitize_stage(stage),
            "endpoint_template": sanitize_endpoint(endpoint_template),
            "http_status": http_status if isinstance(http_status, int) else None,
            "error_code": error_code,
            "elapsed_ms": self.elapsed_ms(),
            "exception_type": exception_type,
            "final_page_category": sanitize_page_category(final_page_category),
            "schema_diff": schema_diff,
        }
        try:
            self.stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.stream.flush()
        except Exception:
            pass


class AppError(Exception):
    """Base deterministic application error carrying sanitized fields only."""

    exit_code: int = EXIT_INTERNAL_ERROR
    error_code: str = "INTERNAL_ERROR"
    default_record_error: bool = True

    def __init__(
        self,
        message: str,
        *,
        hint: str = "",
        stage: str = "compute",
        endpoint_template: str | None = None,
        http_status: int | None = None,
        exception_type: str | None = None,
        final_page_category: str | None = None,
        schema_diff: dict[str, Any] | None = None,
        candidates: list[str] | None = None,
        reason: str | None = None,
        record_error: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.stage = sanitize_stage(stage)
        self.endpoint_template = sanitize_endpoint(endpoint_template)
        self.http_status = http_status
        self.exception_type = exception_type
        self.final_page_category = sanitize_page_category(final_page_category)
        self.schema_diff = schema_diff
        self.candidates = list(candidates) if candidates else []
        self.reason = reason
        self.record_error = self.default_record_error if record_error is None else record_error

    def build_diagnostic(self, command: str, elapsed_ms: int) -> Diagnostic:
        return Diagnostic(
            timestamp=now_campus_iso(),
            command=command,
            stage=self.stage,
            endpoint_template=self.endpoint_template,
            http_status=self.http_status,
            error_code=self.error_code,
            elapsed_ms=elapsed_ms,
            exception_type=self.exception_type,
            final_page_category=self.final_page_category,
            schema_diff=self.schema_diff,
        )

    def to_response(self, command: str, elapsed_ms: int) -> tuple[dict[str, Any], Diagnostic]:
        diag = self.build_diagnostic(command=command, elapsed_ms=elapsed_ms)
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.error_code,
            "message": self.message,
            "hint": self.hint,
            "candidates": self.candidates,
            "diagnostic": diag.to_dict(),
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload, diag


class InvalidArgsError(AppError):
    exit_code = EXIT_INVALID_ARGS
    error_code = "INVALID_ARGS"
    default_record_error = False


class AuthRequiredError(AppError):
    exit_code = EXIT_AUTH
    error_code = "AUTH_REQUIRED"
    default_record_error = True


class AccountChangedError(AppError):
    exit_code = EXIT_AUTH
    error_code = "ACCOUNT_CHANGED"
    default_record_error = False


class OutOfSemesterError(AppError):
    exit_code = EXIT_OUT_OF_SEMESTER
    error_code = "OUT_OF_SEMESTER"
    default_record_error = False


class AmbiguousTargetError(AppError):
    exit_code = EXIT_AMBIGUOUS_TARGET
    error_code = "AMBIGUOUS_TARGET"
    default_record_error = False


class UpstreamError(AppError):
    exit_code = EXIT_UPSTREAM_ERROR
    error_code = "UPSTREAM_ERROR"
    default_record_error = True


class InternalError(AppError):
    exit_code = EXIT_INTERNAL_ERROR
    error_code = "INTERNAL_ERROR"
    default_record_error = True


def format_command_label(subcommand_parts: list[str], flag_names: list[str]) -> str:
    """Format strictly whitelisted command string containing ONLY subcommand & flag names."""
    parts = [p for p in subcommand_parts if p] + sorted(set(f for f in flag_names if f.startswith("-")))
    return " ".join(parts) if parts else "nwpu-campus"
