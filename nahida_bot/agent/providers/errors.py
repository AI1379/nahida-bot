"""Provider error hierarchy and normalized error codes."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ProviderError(Exception):
    """Base provider exception with normalized error code."""

    code: str
    message: str
    retryable: bool = False

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class ProviderTimeoutError(ProviderError):
    """Raised when provider call exceeds timeout limit."""

    def __init__(self, message: str = "Provider request timed out") -> None:
        super().__init__(code="provider_timeout", message=message, retryable=True)


class ProviderRateLimitError(ProviderError):
    """Raised when provider rejects request due to throttling or quota limits."""

    __slots__ = ("retry_after_seconds",)

    def __init__(
        self,
        message: str = "Provider rate limit reached",
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(code="provider_rate_limited", message=message, retryable=True)
        self.retry_after_seconds = retry_after_seconds


class ProviderAuthError(ProviderError):
    """Raised when provider authentication fails."""

    __slots__ = ("status_code",)

    def __init__(
        self,
        message: str = "Provider authentication failed",
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(code="provider_auth_failed", message=message, retryable=False)
        self.status_code = status_code


class ProviderBadResponseError(ProviderError):
    """Raised when provider response does not follow expected schema."""

    __slots__ = ("status_code",)

    def __init__(
        self,
        message: str = "Provider response format is invalid",
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(code="provider_bad_response", message=message, retryable=False)
        self.status_code = status_code


class ProviderInputRejectedError(ProviderError):
    """The upstream explicitly declined this input under its content policy."""

    def __init__(self) -> None:
        super().__init__(
            "provider_input_rejected",
            "Provider rejected the input under its content policy",
        )


class ProviderTransportError(ProviderError):
    """Raised for upstream transport-level errors."""

    def __init__(self, message: str = "Provider transport request failed") -> None:
        super().__init__(
            code="provider_transport_error", message=message, retryable=True
        )


def is_failover_eligible_error(exc: BaseException) -> bool:
    """Return True when *exc* should fail over to another model/provider candidate.

    Deterministic input/policy rejections (e.g. content filter 1026 or HTTP 400
    malformed payloads) and cancellations must never fail over silently.
    """
    if isinstance(
        exc,
        (
            ProviderRateLimitError,
            ProviderTimeoutError,
            ProviderTransportError,
            ProviderAuthError,
            TimeoutError,
        ),
    ):
        return True
    if isinstance(exc, ProviderBadResponseError) and exc.status_code == 402:
        return True
    return False


def is_provider_wide_error(exc: BaseException) -> bool:
    """Return True when *exc* affects all models on the same provider account."""
    if isinstance(exc, ProviderAuthError):
        return True
    if isinstance(exc, ProviderBadResponseError) and exc.status_code == 402:
        return True
    return False


def failover_cooldown_seconds(exc: BaseException) -> float:
    """Compute bounded cooldown duration for a failed provider/model candidate."""
    if not is_failover_eligible_error(exc):
        return 0.0
    if isinstance(exc, ProviderRateLimitError):
        retry_after = exc.retry_after_seconds
        if retry_after is not None and retry_after > 0:
            return min(max(retry_after, 10.0), 3600.0)
        return 60.0
    if isinstance(exc, ProviderAuthError):
        return 300.0
    if isinstance(exc, ProviderBadResponseError) and exc.status_code == 402:
        return 300.0
    # Timeouts and 5xx transport errors recover quickly; keep cooldown brief.
    return 30.0
