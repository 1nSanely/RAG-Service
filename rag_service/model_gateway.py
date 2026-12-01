"""Bounded retries and safe diagnostics for external model requests."""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .config import Settings


logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
LABELS = {"embedding": "嵌入模型", "generation": "回答生成模型", "verification": "回答核验模型", "rerank": "重排模型",
          "vision": "视觉理解模型"}
VISION_ERROR_CODES = {
    "timeout": "VISION_TIMEOUT", "rate_limited": "VISION_RATE_LIMITED", "upstream_error": "VISION_UPSTREAM_ERROR",
    "connection_error": "VISION_CONNECTION_ERROR", "invalid_response": "VISION_INVALID_RESPONSE",
    "authentication_failed": "VISION_AUTH_FAILED", "quota_exhausted": "VISION_QUOTA_EXHAUSTED",
    "model_not_found": "VISION_MODEL_NOT_FOUND",
}


def http_pool_limits(settings: Settings, *, connection_cap: int | None = None) -> httpx.Limits:
    maximum = settings.http_max_connections
    if connection_cap is not None:
        maximum = min(connection_cap, maximum)
    return httpx.Limits(max_connections=maximum,
                        max_keepalive_connections=min(settings.http_keepalive_connections, maximum),
                        keepalive_expiry=30)


class ModelServiceError(Exception):
    def __init__(self, stage: str, code: str, message: str, retryable: bool, upstream_status: int | None = None):
        super().__init__(message)
        self.stage = stage
        self.code = VISION_ERROR_CODES.get(code, code) if stage == "vision" else code
        self.retryable = retryable
        self.upstream_status = upstream_status

    def public_details(self) -> dict:
        return {"stage": self.stage, "code": self.code, "message": str(self),
                "retryable": self.retryable, "upstream_status": self.upstream_status}


def invalid_response(stage: str, reason: str) -> ModelServiceError:
    # Log a fixed reason, never the upstream body, prompt, image or API key.
    logger.warning("Invalid model response stage=%s reason=%s", stage, reason)
    return ModelServiceError(stage, "invalid_response", LABELS[stage] + "返回的内容不完整或格式异常，请重试。", True)


def _failure(stage: str, exc: httpx.HTTPError) -> ModelServiceError:
    label = LABELS[stage]
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in {401, 403}:
            return ModelServiceError(stage, "authentication_failed", f"{label}认证失败（HTTP {status}），请检查服务器上的模型 API Key 与访问权限。", False, status)
        if status == 402:
            return ModelServiceError(stage, "quota_exhausted", f"{label}额度或余额不足（HTTP 402），请在模型服务商控制台检查。", False, status)
        if status == 404:
            return ModelServiceError(stage, "model_not_found", f"{label}接口或模型不存在（HTTP 404），请检查模型名称和服务地址。", False, status)
        if status == 429:
            return ModelServiceError(stage, "rate_limited", f"{label}请求受限（HTTP 429），请稍后重试或检查服务商配额。", True, status)
        return ModelServiceError(stage, "upstream_error", f"{label}服务返回 HTTP {status}，" + ("请稍后重试。" if status in RETRY_STATUSES else "请检查模型与输入格式配置。"), status in RETRY_STATUSES, status)
    if isinstance(exc, httpx.TimeoutException):
        return ModelServiceError(stage, "timeout", label + "请求超时，请稍后重试。", True)
    return ModelServiceError(stage, "connection_error", label + "网络连接失败，请检查服务器网络后重试。", True)


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    delay = .4 * 2 ** (attempt - 1)
    value = response.headers.get("Retry-After", "") if response is not None else ""
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = 0
    return max(delay, seconds)


def _report_failure(stage: str, model: str, attempt: int, started: float, exc: httpx.HTTPError
                    ) -> tuple[ModelServiceError, httpx.Response | None]:
    failure = _failure(stage, exc)
    response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
    request_id = (response.headers.get("x-request-id") or response.headers.get("x-siliconcloud-trace-id", "")) if response is not None else ""
    request_id = re.sub(r"[^a-zA-Z0-9_-]", "", request_id)[:100]
    logger.warning("Model request failed stage=%s model=%s attempt=%d status=%s error=%s request_id=%s elapsed_ms=%d",
                   stage, model, attempt, failure.upstream_status, type(exc).__name__, request_id,
                   round((time.monotonic() - started) * 1000))
    return failure, response


def _retry_allowed(failure: ModelServiceError, attempt: int, deadline: float, delay: float, minimum: float) -> bool:
    return failure.retryable and attempt < MAX_ATTEMPTS and deadline - time.monotonic() - delay > minimum


def request_model(send: Callable[[httpx.Timeout], httpx.Response], *, stage: str, model: str,
                  budget_seconds: float = 60, attempt_timeout: float = 30,
                  min_retry_seconds: float = 0) -> httpx.Response:
    """At most three attempts, with one time budget including retry delays."""
    deadline = time.monotonic() + budget_seconds
    failure = _failure(stage, httpx.ReadTimeout("Model deadline expired"))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        remaining = deadline - started
        if remaining <= 0:
            break
        try:
            timeout = httpx.Timeout(min(remaining, attempt_timeout), connect=min(remaining, 5))
            response = send(timeout)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            failure, response = _report_failure(stage, model, attempt, started, exc)
            delay = _retry_delay(response, attempt)
            if response is not None:
                response.close()
            if not _retry_allowed(failure, attempt, deadline, delay, min_retry_seconds):
                break
            time.sleep(delay)
    raise failure from None


async def arequest_model(send: Callable[[httpx.Timeout], Awaitable[httpx.Response]], *, stage: str, model: str,
                         budget_seconds: float = 60, attempt_timeout: float = 30,
                         min_retry_seconds: float = 0) -> httpx.Response:
    deadline = time.monotonic() + budget_seconds
    failure = _failure(stage, httpx.ReadTimeout("Model deadline expired"))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        remaining = deadline - started
        if remaining <= 0:
            break
        try:
            timeout = httpx.Timeout(min(remaining, attempt_timeout), connect=min(remaining, 5))
            async with asyncio.timeout(remaining):
                response = await send(timeout)
            response.raise_for_status()
            return response
        except (httpx.HTTPError, TimeoutError) as exc:
            error = exc if isinstance(exc, httpx.HTTPError) else httpx.ReadTimeout("Model deadline expired")
            failure, response = _report_failure(stage, model, attempt, started, error)
            delay = _retry_delay(response, attempt)
            if response is not None:
                await response.aclose()
            if not _retry_allowed(failure, attempt, deadline, delay, min_retry_seconds):
                break
            await asyncio.sleep(delay)
    raise failure from None
