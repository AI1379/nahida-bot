"""Regression tests for the shared provider HTTP transport contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from nahida_bot.agent.providers._http_transport import HttpProviderTransportMixin
from nahida_bot.agent.providers.errors import (
    ProviderInputRejectedError,
    ProviderAuthError,
    ProviderBadResponseError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderTransportError,
)


class _Transport(HttpProviderTransportMixin):
    name = "test-provider"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client


@pytest.mark.parametrize(
    ("status_code", "error_type"),
    [
        (401, ProviderAuthError),
        (403, ProviderAuthError),
        (429, ProviderRateLimitError),
        (500, ProviderTransportError),
        (400, ProviderBadResponseError),
    ],
)
def test_buffered_status_mapping_includes_response_context(
    status_code: int,
    error_type: type[Exception],
) -> None:
    transport = _Transport()
    response = httpx.Response(status_code, text="upstream detail")

    expected_detail = "upstream detail"
    with pytest.raises(error_type, match=expected_detail):
        transport._raise_for_status(response)


def test_rate_limit_preserves_body_and_retry_after_header() -> None:
    transport = _Transport()
    response = httpx.Response(
        429,
        text='{"error":{"message":"Token Plan limit (2056)"}}',
        headers={"Retry-After": "45"},
    )
    with pytest.raises(ProviderRateLimitError, match="2056") as exc_info:
        transport._raise_for_status(response)
    assert exc_info.value.retry_after_seconds == 45.0


def test_bad_response_exposes_http_status_code() -> None:
    transport = _Transport()
    response = httpx.Response(402, text="insufficient balance")
    with pytest.raises(
        ProviderBadResponseError, match="insufficient balance"
    ) as exc_info:
        transport._raise_for_status(response)
    assert exc_info.value.status_code == 402


@pytest.mark.asyncio
async def test_stream_status_mapping_reads_response_body() -> None:
    transport = _Transport()
    response = httpx.Response(401, content=b"stream auth detail")

    with pytest.raises(ProviderAuthError, match="stream auth detail"):
        await transport._raise_for_stream_status(response)


@pytest.mark.asyncio
async def test_input_policy_error_is_specific_to_the_upstream_rejection():
    transport = _Transport()
    response = httpx.Response(
        500,
        json={"error": {"type": "api_error", "message": "input new_sensitive (1026)"}},
    )
    with pytest.raises(ProviderInputRejectedError):
        transport._raise_for_status(response)
    with pytest.raises(ProviderInputRejectedError):
        await transport._raise_for_stream_status(response)
    with pytest.raises(ProviderTransportError):
        transport._raise_for_status(
            httpx.Response(500, json={"error": {"message": "request 1026 timed out"}})
        )


@pytest.mark.asyncio
async def test_post_json_normalizes_timeout() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow upstream", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = _Transport(client)
    try:
        with pytest.raises(ProviderTimeoutError):
            await transport._post_json(
                endpoint="https://provider.test/chat",
                payload={},
                headers={},
                timeout=1,
            )
    finally:
        await transport.close()
    assert transport._client is None


@pytest.mark.parametrize("raw", ["invalid", "nan", ""])
def test_malformed_retry_after_falls_back(raw):
    with pytest.raises(ProviderRateLimitError) as caught:
        _Transport()._raise_for_status(
            httpx.Response(429, headers={"Retry-After": raw})
        )
    assert caught.value.retry_after_seconds is None


async def test_stream_rate_limit_http_date_and_upper_bound():
    deadline = format_datetime(datetime.now(UTC) + timedelta(minutes=2), usegmt=True)
    for raw, expected in [(deadline, 120), ("9000", 3600)]:
        response = httpx.Response(
            429, headers={"Retry-After": raw}, stream=httpx.ByteStream(b"limit")
        )
        with pytest.raises(ProviderRateLimitError) as caught:
            await _Transport()._raise_for_stream_status(response)
        assert expected - 3 <= caught.value.retry_after_seconds <= expected
