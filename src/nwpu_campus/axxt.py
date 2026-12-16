"""Zero-browser pure HTTP client for axxt.nwpu.edu.cn (Android Mobile UA + x-cas-token)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from nwpu_campus.errors import (
    AppError,
    AuthRequiredError,
    DebugLogger,
    UpstreamError,
    build_schema_diff,
)

AXXT_HOST = "axxt.nwpu.edu.cn"
AXXT_ORIGIN = f"https://{AXXT_HOST}"
ANDROID_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

__all__ = [
    "ANDROID_MOBILE_UA",
    "AXXT_HOST",
    "AXXT_ORIGIN",
    "AxxtClient",
    "SameOriginHttpsRedirectHandler",
    "open_same_origin_request",
    "validate_same_origin_https_url",
]


def validate_same_origin_https_url(
    url: str,
    allowed_host: str,
    *,
    endpoint_template: str = "axxt:semester-list",
    stage: str = "api_fetch",
    http_status: int | None = None,
) -> None:
    """Enforce HTTPS, no userinfo, exact host, and standard port 443 before sending x-cas-token."""
    parsed = urllib.parse.urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or (parsed.hostname or "").lower() != allowed_host.lower()
        or port not in (None, 443)
    ):
        raise UpstreamError(
            "校方接口目标地址不符合同源 HTTPS 约束，已中止请求以保护长效令牌。",
            hint="请稍后重试，原有登录会话保持不变。",
            stage=stage,
            endpoint_template=endpoint_template,
            http_status=http_status,
            exception_type="CrossOriginRedirectError",
        )


class SameOriginHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block cross-origin, HTTP-downgrade, or non-443 redirects before forwarding x-cas-token."""

    def __init__(self, allowed_host: str, *, endpoint_template: str = "axxt:semester-list", stage: str = "api_fetch") -> None:
        self._allowed_host = allowed_host.lower()
        self._endpoint_template = endpoint_template
        self._stage = stage

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_same_origin_https_url(
            target,
            self._allowed_host,
            endpoint_template=self._endpoint_template,
            stage=self._stage,
            http_status=int(code),
        )
        return super().redirect_request(req, fp, code, msg, headers, target)


def open_same_origin_request(
    req: urllib.request.Request,
    *,
    timeout: float = 10.0,
    allowed_host: str = AXXT_HOST,
    endpoint_template: str = "axxt:semester-list",
    stage: str = "api_fetch",
) -> Any:
    """Open an HTTPS request with strict same-origin redirect enforcement."""
    opener = urllib.request.build_opener(
        SameOriginHttpsRedirectHandler(allowed_host, endpoint_template=endpoint_template, stage=stage)
    )
    return opener.open(req, timeout=timeout)


def _check_axxt_envelope(
    parsed: Any,
    *,
    status: int,
    endpoint_template: str,
    stage: str,
    expected_data_type: type | tuple[type, ...] = dict,
    auth_hint: str = "请确认登录会话或 NWPU_CAMPUS_IDTOKEN 有效，或运行 nwpu-campus auth login 重新登录。",
) -> dict[str, Any]:
    """Validate axxt JSON envelope with explicit auth-rejection precedence over malformed bodies."""
    if not isinstance(parsed, dict):
        raise UpstreamError(
            "翱翔学堂接口返回结构异常，无法解析。",
            hint="请稍后重试。",
            stage="schema_parse",
            endpoint_template=endpoint_template,
            http_status=status,
            schema_diff=build_schema_diff(endpoint_template, ["success", "data"], parsed),
        )

    top_code = parsed.get("code")
    err_obj = parsed.get("error")
    nested_code = (
        str(err_obj.get("code") or "").strip().upper()
        if isinstance(err_obj, dict) and err_obj.get("code") is not None
        else ""
    )
    if top_code in (401, 403, "401", "403") or nested_code in {"00101P401", "401", "403"}:
        raise AuthRequiredError(
            "校方认证服务拒绝了提供的令牌。",
            hint=auth_hint,
            stage=stage,
            endpoint_template=endpoint_template,
            http_status=status,
        )

    if (
        status == 200
        and parsed.get("success") is True
        and isinstance(parsed.get("data"), expected_data_type)
        and err_obj is None
        and not isinstance(top_code, bool)
        and top_code in (None, 0, 200, "0", "200")
    ):
        return parsed

    raise UpstreamError(
        "翱翔学堂接口未返回预期的成功结构，无法解析。",
        hint="请稍后重试。",
        stage="schema_parse",
        endpoint_template=endpoint_template,
        http_status=status,
        schema_diff=build_schema_diff(endpoint_template, ["success", "data"], parsed),
    )


class AxxtClient:
    """Stateless pure-HTTP client for `axxt.nwpu.edu.cn` (requires only a 30-day idToken)."""

    def __init__(
        self,
        token: str,
        *,
        timeout: float = 12.0,
        debug: DebugLogger | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.token = token.strip()
        self.timeout = timeout
        self.debug = debug
        self._opener = opener

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        endpoint_template: str,
        stage: str = "api_fetch",
        expected_data_type: type | tuple[type, ...] = dict,
        auth_hint: str | None = None,
    ) -> dict[str, Any]:
        """Issue a same-origin HTTPS GET to axxt with Android UA and x-cas-token."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or any(ch.isspace() for ch in path):
            raise UpstreamError(
                "翱翔学堂接口路径格式非法，已中止发送长效令牌。",
                hint="请检查接口路径（须以单个 `/` 开头）。",
                stage=stage,
                endpoint_template=endpoint_template,
                exception_type="CrossOriginRedirectError",
            )
        url = f"{AXXT_ORIGIN}{path}"
        if params:
            filtered = {k: str(v) for k, v in params.items() if v is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"
        validate_same_origin_https_url(
            url,
            AXXT_HOST,
            endpoint_template=endpoint_template,
            stage=stage,
        )

        req = urllib.request.Request(
            url,
            headers={
                "x-cas-token": self.token,
                "User-Agent": ANDROID_MOBILE_UA,
                "Accept": "application/json",
            },
            method="GET",
        )
        eff_hint = auth_hint or "请确认登录会话有效，或运行 nwpu-campus auth login 重新登录。"

        try:
            if self._opener is not None:
                resp_cm = self._opener(req, timeout=self.timeout)
            else:
                resp_cm = open_same_origin_request(
                    req,
                    timeout=self.timeout,
                    allowed_host=AXXT_HOST,
                    endpoint_template=endpoint_template,
                    stage=stage,
                )
            with resp_cm as resp:
                status = int(getattr(resp, "status", 200))
                body = resp.read().decode("utf-8", errors="replace")
        except AppError as exc:
            if self.debug:
                self.debug.emit(
                    stage,
                    endpoint_template=exc.endpoint_template or endpoint_template,
                    http_status=exc.http_status,
                    error_code=exc.error_code,
                    exception_type=exc.exception_type,
                )
            raise
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            if self.debug:
                self.debug.emit(
                    stage,
                    endpoint_template=endpoint_template,
                    http_status=status,
                    error_code="AUTH_REQUIRED" if status in (401, 403) else "UPSTREAM_ERROR",
                    exception_type="HTTPError",
                )
            if status in (401, 403):
                raise AuthRequiredError(
                    "校方认证服务拒绝了提供的令牌。",
                    hint=eff_hint,
                    stage=stage,
                    endpoint_template=endpoint_template,
                    http_status=status,
                    exception_type="HTTPError",
                ) from None
            raise UpstreamError(
                "翱翔学堂接口暂时不可用。",
                hint="请稍后重试，无需重新登录。",
                stage=stage,
                endpoint_template=endpoint_template,
                http_status=status,
                exception_type="HTTPError",
            ) from None
        except Exception as exc:
            exc_type = type(exc).__name__
            if self.debug:
                self.debug.emit(
                    stage,
                    endpoint_template=endpoint_template,
                    error_code="UPSTREAM_ERROR",
                    exception_type=exc_type,
                )
            raise UpstreamError(
                "连接翱翔学堂接口超时或网络异常。",
                hint="请检查网络后重试，无需重新登录。",
                stage=stage,
                endpoint_template=endpoint_template,
                exception_type=exc_type,
            ) from None

        if self.debug:
            self.debug.emit(stage, endpoint_template=endpoint_template, http_status=status)

        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            raise UpstreamError(
                "翱翔学堂接口返回了非 JSON 响应。",
                hint="请稍后重试。",
                stage="schema_parse",
                endpoint_template=endpoint_template,
                http_status=status,
                exception_type="JSONDecodeError",
                schema_diff=build_schema_diff(endpoint_template, ["success", "data"], body),
            ) from None

        return _check_axxt_envelope(
            parsed,
            status=status,
            endpoint_template=endpoint_template,
            stage=stage,
            expected_data_type=expected_data_type,
            auth_hint=eff_hint,
        )

    def get_semesters(self, *, stage: str = "api_fetch", auth_hint: str | None = None) -> dict[str, Any]:
        """Fetch current semester and semester list (`current_semester`, `semester_list`)."""
        resp = self.get_json(
            "/third-api/v1/learn-space/semester/list",
            endpoint_template="axxt:semester-list",
            stage=stage,
            expected_data_type=dict,
            auth_hint=auth_hint,
        )
        return dict(resp["data"])

    def get_semester_weeks(self, semester: str) -> list[dict[str, Any]]:
        """Fetch teaching weeks list (`[{week, start_time, end_time}, ...]`) for a semester."""
        resp = self.get_json(
            "/third-api/v1/learn-space/semester/week/list",
            params={"semester": semester},
            endpoint_template="axxt:semester-week-list",
            expected_data_type=dict,
        )
        data = resp["data"]
        raw_list = data.get("week_list")
        if not isinstance(raw_list, list):
            raise UpstreamError(
                "翱翔学堂学期周表缺少 week_list 字段。",
                hint="请稍后重试。",
                stage="schema_parse",
                endpoint_template="axxt:semester-week-list",
                http_status=200,
                schema_diff=build_schema_diff("axxt:semester-week-list", ["week_list"], data),
            )
        return [item for item in raw_list if isinstance(item, dict)]

    def get_week_schedule(self, semester: str, week: int) -> list[dict[str, Any]]:
        """Fetch personal course schedule items for one semester and week number."""
        resp = self.get_json(
            "/third-api/v1/learn-space/my/course-schedule",
            params={"semester": semester, "week": int(week)},
            endpoint_template="axxt:my-course-schedule",
            expected_data_type=list,
        )
        return [item for item in resp["data"] if isinstance(item, dict)]

    def fetch_weeks_schedule(
        self,
        semester: str,
        weeks: list[int],
        *,
        max_workers: int = 4,
    ) -> dict[int, list[dict[str, Any]]]:
        """Fetch personal course schedule across multiple weeks with bounded concurrency (<= 4)."""
        unique_weeks = sorted({int(w) for w in weeks if int(w) > 0})
        if not unique_weeks:
            return {}
        workers = min(max(1, max_workers), len(unique_weeks), 4)
        if workers == 1:
            return {w: self.get_week_schedule(semester, w) for w in unique_weeks}
        results: dict[int, list[dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {w: pool.submit(self.get_week_schedule, semester, w) for w in unique_weeks}
            for w in unique_weeks:
                results[w] = futures[w].result()
        return results
