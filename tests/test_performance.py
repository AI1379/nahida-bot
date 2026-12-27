"""M3.5: isolated histories, real API auth and actual numeric event paths."""

import asyncio
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from nahida_bot.core.config import PerformanceConfig, Settings, WebAPIConfigModel
from nahida_bot.core.outbound import DeliveryError, send_channel_message
from nahida_bot.core.performance import monitor, store
from nahida_bot.core.performance.events import capture, observe, trace_scope
from nahida_bot.core.performance.models import Instance, Sample, iso
from nahida_bot.core.performance.monitor import PerformanceMonitor
from nahida_bot.core.performance.store import History
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.gateway.app import WebAPIApp
from nahida_bot.gateway.services.status_service import _collect_resources
from nahida_bot.plugins.base import OutboundMessage
from tests.test_webapi import _make_mock_app


def _monitor(path: Path | str, **options) -> PerformanceMonitor:
    return PerformanceMonitor(
        Settings(
            db_path=str(path),
            webapi=WebAPIConfigModel(enabled=True),
            performance=PerformanceConfig(**options),
        ),
        lambda: {"running": 2, "queued": 1, "quarantined": 3},
    )


def test_revision_avoids_worktree_scan_and_falls_back(monkeypatch):
    monkeypatch.delenv("NAHIDA_BOT_VERSION", raising=False)

    def git(args, **kwargs):
        assert args == ["git", "rev-parse", "--short=8", "HEAD"]
        assert kwargs["timeout"] <= 1
        return "7cc7c8eb\n"

    monkeypatch.setattr(monitor.subprocess, "check_output", git)
    assert monitor._revision() == "7cc7c8eb"
    monkeypatch.setenv("NAHIDA_BOT_VERSION", "test-r1")
    assert monitor._revision() == "test-r1"
    monkeypatch.delenv("NAHIDA_BOT_VERSION")

    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(monitor.subprocess, "check_output", missing)
    assert monitor._revision() == monitor.BASE_VERSION


async def _first_tick(probe: PerformanceMonitor) -> None:
    await probe.start()
    async with asyncio.timeout(10):
        while probe.latest is None:
            await asyncio.sleep(0.01)


async def test_restart_history_and_private_fields_never_persist(tmp_path):
    path = tmp_path / "bot.db"
    old = _monitor(path)
    try:
        await _first_tick(old)
        assert old.latest and old.latest.cpu_percent is None
        with capture(old.sink), trace_scope("private-session-123"):
            observe("unknown-key-DONT-STORE", 1)
            observe("provider_ms", 120)
            observe("provider_ms", 80, failed=True)
            await old.sample(0.045)
            observe("agent_ms", 255)
            observe("tool_ms", float("nan"))
            observe("tool_ms", -1)
        # The unfinished interval is flushed by stop(), not by a dashboard read.
    finally:
        await old.stop()
    assert not path.exists()
    raw = (tmp_path / "bot.db.performance.sqlite3").read_bytes()
    assert b"private-session-123" not in raw and b"DONT-STORE" not in raw

    live = _monitor(path)
    try:
        await _first_tick(live)
        view = await live.dashboard(60, None)
        assert view.persistent and len(view.available) == 1
        assert view.baseline and view.baseline.instance.id == old.instance.id
        assert view.current.instance.id != old.instance.id
        assert view.current.metrics == {}
        assert view.baseline.metrics["agent_non_provider_ms"].p50_ms == 55
        assert view.baseline.metrics["provider_ms"].model_dump() == {
            "count": 2,
            "failed": 1,
            "p50_ms": 100,
            "p95_ms": 120,
            "max_ms": 120,
        }
        assert "tool_ms" not in view.baseline.metrics
        assert view.baseline.samples[-1].cpu_percent is not None
        assert view.baseline.samples[-1].exec_quarantined == 3
        assert (await live.dashboard(60, old.instance.id)).baseline == view.baseline
        assert (await live.dashboard(60, "none")).baseline is None
        assert (await live.dashboard(60, "f" * 16)).baseline is None
    finally:
        await live.stop()


def _instance(key: str, t: float) -> Instance:
    return Instance(
        id=key,
        revision="123abcd",
        host="rust",
        runner="rust",
        supervisor="rust",
        started_at=iso(t),
        last_seen=iso(t),
    )


def test_window_alignment_expiry_downsampling_and_exact_quantiles(tmp_path):
    start = 1700000000.0
    first, second = _instance("1" * 16, start), _instance("2" * 16, start + 3000)
    history = History(None, max_mib=8, retention_hours=2)
    try:
        for i in range(201):
            at = start + i * 5
            history.append(
                first,
                at,
                Sample(at=iso(at), threads=i),
                [(at, "tool_ms", float(i), i == 20)],
                1 if i == 20 else 0,
            )
        now = start + 3000
        history.append(second, now, Sample(at=iso(now)), [], 0)
        out = history.dashboard(second, now, 15, None, 5)
        assert out.baseline and out.baseline.dropped == 1
        assert len(out.baseline.samples) <= 180
        assert out.baseline.samples[-1].threads == 200
        # [100..1000] seconds of the previous boot, not 15m before 'now'.
        metric = out.baseline.metrics["tool_ms"]
        assert (metric.count, metric.failed, metric.p50_ms, metric.p95_ms) == (
            181,
            1,
            110,
            191,
        )
        later = start + 9000
        history.append(second, later, Sample(at=iso(later)), [], 0)
        assert history.dashboard(second, later, 60, None, 5).available == []
    finally:
        history.close()


def test_storage_rolling_limit_is_visible_and_bounded(tmp_path):
    db = tmp_path / "perf.db"
    history = History(db, max_mib=8, retention_hours=24)
    boot = _instance("1" * 16, 1000)
    try:
        for stamp in range(1000, 1020):
            history.append(
                boot,
                stamp,
                Sample(at=iso(stamp)),
                [(stamp, "provider_ms", 1.2, False)] * 2048,
                0,
            )
        result = history.dashboard(boot, 1020, 60, None, 10)
        assert result.persistent and result.current.truncated
        assert 0 < result.current.metrics["provider_ms"].count < 40960
        assert db.stat().st_size <= 8 * 1024**2
    finally:
        history.close()


@pytest.mark.parametrize("case", ["disabled", "memory", "low_disk", "broken"])
async def test_storage_modes_do_not_touch_primary(tmp_path, monkeypatch, case):
    path = tmp_path / "main.db"
    path.write_bytes(b"not a telemetry database")
    sidecar = tmp_path / "main.db.performance.sqlite3"
    if case == "low_disk":
        monkeypatch.setattr(
            store.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0)
        )
    if case == "broken":
        sidecar.write_bytes(b"invalid")
    probe = _monitor(path, enabled=case != "disabled", persistent=case != "memory")
    try:
        if case == "disabled":
            await probe.start()
            assert probe.sink is None
        else:
            await _first_tick(probe)
        view = await probe.dashboard(15, None)
        assert not view.persistent
        assert view.enabled == (case != "disabled")
        assert bool(view.current.samples) == view.enabled
        assert path.read_bytes() == b"not a telemetry database"
        assert sidecar.exists() == (case == "broken")
    finally:
        await probe.stop()


async def test_dashboard_uses_existing_auth_and_ignores_own_polling(tmp_path):
    secret = "fixture-token-not-telemetry"
    app = _make_mock_app(auth_token=secret)
    probe = _monitor(tmp_path / "main.db")
    app.performance = probe
    gateway = WebAPIApp(application=app, host="127.0.0.1", port=6185, auth_token=secret)
    transport = httpx.ASGITransport(app=gateway.fastapi_app)
    try:
        await _first_tick(probe)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            assert (await client.get("/api/performance")).status_code == 401
            client.headers["Authorization"] = f"Bearer {secret}"
            for args in (
                {"window_minutes": 1},
                {"baseline_id": "../private"},
                {"window_minutes": 1441},
            ):
                assert (
                    await client.get("/api/performance", params=args)
                ).status_code == 422
            assert (await client.get("/api/health")).status_code == 200
            await probe.sample(0.25)
            res = await client.get(
                "/api/performance?window_minutes=15&baseline_id=none"
            )
            assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
            assert (
                secret not in res.text
                and str(tmp_path) not in res.text
                and "trace_id" not in res.text
            )
            assert res.json()["current"]["metrics"]["http_ms"]["count"] == 1
            await probe.sample()
            second = await client.get("/api/performance")
            assert second.json()["current"]["metrics"]["http_ms"]["count"] == 1
    finally:
        await probe.stop()


async def test_cpu_reuses_process_and_tokio_is_optional(tmp_path, monkeypatch):
    proc = SimpleNamespace(
        cpu_percent=lambda _: next(reads),
        memory_info=lambda: SimpleNamespace(rss=42),
        num_threads=lambda: 5,
    )
    reads = iter((0.0, 14.5))
    monkeypatch.setattr(monitor.psutil, "Process", lambda: proc)
    monkeypatch.setitem(
        sys.modules,
        "nahida_exec_native",
        SimpleNamespace(BUILTIN_EMBEDDED=True, runtime_metrics=lambda: (5, 3, 2)),
    )
    probe = _monitor(tmp_path / "active.db")
    try:
        await _first_tick(probe)
        assert probe.latest and probe.latest.cpu_percent is None
        assert probe.instance.host == "rust" and probe.latest.tokio_tasks == 5
        monkeypatch.delitem(sys.modules, "nahida_exec_native")
        await probe.sample()
        assert probe.latest.tokio_tasks is None and probe.latest.cpu_percent == 14.5
    finally:
        await probe.stop()
    monkeypatch.undo()
    app = _make_mock_app()
    app.performance = probe
    assert _collect_resources(app).cpu_percent == 14.5


async def test_real_write_and_delivery_failure_boundaries(tmp_path):
    probe = _monitor(tmp_path / "bot.db")
    engine = DatabaseEngine(":memory:")
    reg = SimpleNamespace(
        get=lambda name: SimpleNamespace(send_message=AsyncMock(return_value=""))
    )
    await engine.initialize()
    try:
        await _first_tick(probe)
        with capture(probe.sink):
            with pytest.raises(RuntimeError, match="rollback"):
                async with engine.write_transaction():
                    raise RuntimeError("rollback")
            with pytest.raises(DeliveryError):
                await send_channel_message(
                    reg, "demo", "target", OutboundMessage(text="not stored")
                )
        await probe.sample()
        metrics = (await probe.dashboard(60, None)).current.metrics
        assert metrics["db_wait_ms"].count == 1
        assert metrics["db_write_ms"].failed == metrics["delivery_ms"].failed == 1
    finally:
        await engine.close()
        await probe.stop()


async def test_overload_and_faulty_observer_do_not_escape(tmp_path, monkeypatch):
    probe = _monitor(tmp_path / "bot.db")
    monkeypatch.setattr(monitor, "_MAX_PENDING", 2)
    try:
        await _first_tick(probe)
        with capture(probe.sink):
            for i in range(7):
                observe("exec_ms", i)
            with capture(lambda *_: 1 / 0):
                observe("exec_ms", 99)
        await probe.sample()
        report = (await probe.dashboard(60, None)).current
        assert report.dropped == 5 and report.metrics["exec_ms"].count == 2
    finally:
        await probe.stop()
    with closing(sqlite3.connect(tmp_path / "bot.db.performance.sqlite3")) as db:
        assert db.execute("pragma quick_check").fetchone() == ("ok",)
        assert db.execute("select count(*) from timings").fetchone() == (2,)


async def test_interleaved_turns_and_retries_are_not_counted_as_simple(tmp_path):
    probe = _monitor(tmp_path / "isolated.db")
    try:
        await _first_tick(probe)
        with capture(probe.sink):
            with trace_scope("a"):
                observe("provider_ms", 15)
                with trace_scope("b"):
                    observe("provider_ms", 100, failed=True)
                    observe("provider_ms", 50)
                    observe("agent_ms", 210)
                observe("agent_ms", 28)
            with trace_scope("c"):
                observe("provider_ms", 10)
                observe("tool_ms", 30)
                observe("agent_ms", 45)
            with trace_scope("d"):
                observe("provider_ms", 10, failed=True)
                observe("agent_ms", 17, failed=True)
        await probe.sample()
        m = (await probe.dashboard(60, None)).current.metrics
        assert m["agent_ms"].count == 4 and m["agent_ms"].failed == 1
        assert m["single_turn_ms"].count == 1 and m["single_turn_ms"].p50_ms == 28
        assert m["multi_turn_ms"].count == 2
        assert m["agent_non_provider_ms"].max_ms == 60
    finally:
        await probe.stop()


@pytest.mark.parametrize("output,expected", [("hello", 1), ("NO_REPLY", 0)])
async def test_first_text_ack_once_for_direct_input_only(output, expected):
    from nahida_bot.core.events import MessagePayload, MessageReceived
    from tests.test_message_router import _inbound, _make_router, _MockAgentLoop

    router, bus, _, _ = _make_router(agent=_MockAgentLoop(output))
    rows = []
    with capture(lambda *row: rows.append(row)):
        await router.start()
        try:
            await bus.publish(
                MessageReceived(
                    payload=MessagePayload(
                        message=_inbound(), session_id="test:private:c1"
                    ),
                    source="test",
                )
            )
        finally:
            await router.stop()
    assert sum(key == "first_reply_ms" for key, *_ in rows) == expected
    assert sum(key == "delivery_ms" for key, *_ in rows) == expected


async def test_low_disk_after_start_is_bounded_and_queryable(tmp_path, monkeypatch):
    primary = tmp_path / "bot.db"
    probe = _monitor(primary)
    try:
        await _first_tick(probe)
        assert (await probe.dashboard(15, None)).persistent
        monkeypatch.setattr(
            store.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0)
        )
        with capture(probe.sink):
            observe("delivery_ms", 5)
        await probe.sample(1)
        report = await probe.dashboard(15, None)
        assert not report.persistent
        assert report.current.metrics["delivery_ms"].count == 1
        assert not primary.exists()
    finally:
        await probe.stop()


async def test_monitor_drains_heartbeat_and_does_not_leak_to_other_apps(tmp_path):
    first, second = _monitor(tmp_path / "a.db"), _monitor(tmp_path / "b.db")

    async def emit(sink, delay):
        with capture(sink):
            await asyncio.sleep(0)
            observe("delivery_ms", delay)

    try:
        await asyncio.gather(_first_tick(first), _first_tick(second))
        await asyncio.gather(emit(first.sink, 3), emit(second.sink, 8))
        await asyncio.gather(first.sample(), second.sample())
        for probe, expected in [(first, 3), (second, 8)]:
            metric = (await probe.dashboard(60, None)).current.metrics["delivery_ms"]
            assert metric.count == 1 and metric.max_ms == expected
    finally:
        await asyncio.gather(first.stop(), second.stop())
    assert first._heartbeat is second._heartbeat is None
    assert not any(
        task.get_name() == "nahida:performance" for task in asyncio.all_tasks()
    )
