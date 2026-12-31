"""Shared HTTP transport behavior for network-backed providers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TypeVar

import httpx
import structlog

from nahida_bot.agent.providers.base import current_provider_request_context
from nahida_bot.agent.providers.errors import (
    ProviderAuthError,
    ProviderBadResponseError,
    ProviderInputRejectedError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderTransportError,
)

_T = TypeVar("_T")
logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class StreamProgress:
    """Keep only per-request counters for interrupted streams."""

    last_delta_at: float | None = None
    reasoning_chars: int = 0
    content_chars: int = 0
    saw_tool_call: bool = False
    saw_finish: bool = False


class HttpProviderTransportMixin:
    """Own the shared HTTP client lifecycle and status-code mapping."""

    __slots__ = ()

    _client: httpx.AsyncClient | None
    name: str

    def _ensure_client(self) -> httpx.AsyncClient:
        """Return the shared HTTP client, creating it if needed."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient()
        return self._client

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _await_transport(self, request: Awaitable[_T]) -> _T:
        """Await one HTTP operation and normalize transport failures."""
        try:
            return await request
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError() from exc
        except httpx.HTTPError as exc:
            raise ProviderTransportError(
                f"HTTP transport error communicating with {self.name}"
            ) from exc

    async def _post_chat_stream(
        self,
        *,
        endpoint: str,
        payload: dict[str, object],
        headers: dict[str, str],
        timeout: float,
        parse: Callable[[httpx.Response, StreamProgress], Awaitable[_T]],
    ) -> _T:
        started = time.monotonic()
        headers_seconds = None
        progress = StreamProgress()
        try:
            async with self._ensure_client().stream(
                "POST", endpoint, json=payload, headers=headers, timeout=timeout
            ) as response:
                headers_seconds = round(time.monotonic() - started, 3)
                await self._raise_for_stream_status(response)
                return await parse(response, progress)
        except (asyncio.CancelledError, httpx.TimeoutException) as exc:
            now = time.monotonic()
            logger.info(
                "provider.stream_cancelled"
                if isinstance(exc, asyncio.CancelledError)
                else "provider.stream_timeout",
                request_id=current_provider_request_context.get().request_id,
                provider_name=self.name,
                model=payload["model"],
                elapsed_seconds=round(now - started, 3),
                headers_seconds=headers_seconds,
                last_delta_age_seconds=(
                    round(now - progress.last_delta_at, 3)
                    if progress.last_delta_at is not None
                    else None
                ),
                reasoning_chars=progress.reasoning_chars,
                content_chars=progress.content_chars,
                saw_tool_call=progress.saw_tool_call,
                saw_finish=progress.saw_finish,
            )
            raise

    async def _post_json(
        self,
        *,
        endpoint: str,
        payload: dict[str, object],
        headers: dict[str, str],
        timeout: float,
        invalid_json_message: str = "Provider returned non-JSON body",
    ) -> tuple[dict[str, object], int]:
        """POST a JSON payload and return a normalized JSON object plus status."""
        response = await self._await_transport(
            self._ensure_client().post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        )
        self._observe_response_headers(response.headers, request_headers=headers)
        self._raise_for_status(response)
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderBadResponseError(invalid_json_message) from exc
        if not isinstance(body, dict):
            raise ProviderBadResponseError(invalid_json_message)
        return body, response.status_code

    def _observe_response_headers(
        self,
        response_headers: Mapping[str, str],
        *,
        request_headers: Mapping[str, str],
    ) -> None:
        """Allow providers to retain transport-specific response state."""
        del response_headers
        del request_headers

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a buffered HTTP error response to the provider error contract."""
        if response.status_code < 400:
            return
        if response.status_code in (401, 403):
            body_hint = response.text[:200] if response.text else ""
            raise ProviderAuthError(
                "Provider auth rejected request with status "
                f"{response.status_code} — {body_hint}",
                status_code=response.status_code,
            )
        if response.status_code == 429:
            body_hint = response.text[:200] if response.text else ""
            retry_after = _parse_retry_after(response.headers)
            message = (
                f"Provider rate limit reached — {body_hint}"
                if body_hint
                else "Provider rate limit reached"
            )
            raise ProviderRateLimitError(message, retry_after_seconds=retry_after)
        if _input_policy_rejection(response):
            raise ProviderInputRejectedError()
        if response.status_code >= 500:
            body_hint = response.text[:200] if response.text else ""
            raise ProviderTransportError(
                f"Provider server error: status {response.status_code} — {body_hint}"
            )
        if response.status_code >= 400:
            body_hint = response.text[:300] if response.text else ""
            raise ProviderBadResponseError(
                f"Provider rejected request: status {response.status_code} — {body_hint}",
                status_code=response.status_code,
            )

    async def _raise_for_stream_status(self, response: httpx.Response) -> None:
        """Map an unbuffered streaming response to the provider error contract."""
        if response.status_code < 400:
            return
        await response.aread()
        self._raise_for_status(response)


def _input_policy_rejection(response: httpx.Response) -> bool:
    """MiniMax may return HTTP 500 for a permanent input rejection."""
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    if isinstance(error, dict) and error.get("message") == "input new_sensitive (1026)":
        return True
    base = payload.get("base_resp")
    return isinstance(base, dict) and base.get("status_code") == 1026


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    """Parse HTTP Retry-After header (delta-seconds or HTTP-date), clamped to [0, 3600]."""
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        seconds = (dt - datetime.now(UTC)).total_seconds()
    if seconds != seconds:  # NaN guard
        return None
    return max(0.0, min(seconds, 3600.0))
