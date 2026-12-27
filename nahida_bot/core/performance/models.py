"""The read-only dashboard contract. No free-form event or request payloads."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from statistics import median
from typing import Literal

from pydantic import BaseModel, Field


def iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds")


class Instance(BaseModel):
    id: str
    revision: str
    host: Literal["python", "rust"]
    runner: str
    supervisor: str
    started_at: str
    last_seen: str


class Sample(BaseModel):
    at: str
    cpu_percent: float | None = None
    rss_bytes: int | None = None
    uss_bytes: int | None = None
    threads: int | None = None
    handles: int | None = None
    async_tasks: int | None = None
    loop_lag_ms: float | None = None
    wal_bytes: int | None = None
    exec_running: int | None = None
    exec_queued: int | None = None
    exec_quarantined: int | None = None
    tokio_tasks: int | None = None
    tokio_queue: int | None = None
    tokio_workers: int | None = None


class Metric(BaseModel):
    count: int
    failed: int
    p50_ms: float
    p95_ms: float
    max_ms: float

    @classmethod
    def summarize(cls, values: list[float], failed: int) -> Metric:
        """Exact percentiles of the retained observations, not averages of P95s."""
        values.sort()
        n = len(values)
        return cls(
            count=n,
            failed=failed,
            p50_ms=round(median(values), 3),
            p95_ms=values[math.ceil(n * 0.95) - 1],
            max_ms=values[-1],
        )


class Report(BaseModel):
    instance: Instance
    samples: list[Sample] = Field(default_factory=list)
    metrics: dict[str, Metric] = Field(default_factory=dict)
    dropped: int = 0
    truncated: bool = False


class Dashboard(BaseModel):
    enabled: bool
    persistent: bool
    interval_seconds: int
    window_minutes: int
    generated_at: str
    available: list[Instance] = Field(default_factory=list)
    current: Report
    baseline: Report | None = None
