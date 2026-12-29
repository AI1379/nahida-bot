"""M5 must retain caller authority across service tasks and scheduler ticks."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from nahida_bot_sdk.services import PluginServiceContext

from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.task_runtime.permits import dispatch_context
from nahida_bot.plugins.daily_brief.models import BriefPreferences
from nahida_bot.plugins.services import ServiceEntry
from tests import test_m5_catalog
from tests.test_m5_catalog import make_plugin
from tests.test_m5_edges import ALICE, BOB, CHAT, acting, identity, load

host = test_m5_catalog.host


async def _chain(host, tmp_path):
    make_plugin(
        tmp_path,
        "origin",
        """
    class Example(Plugin):
        async def on_load(self):
            self.started=asyncio.Event()
            self.api.register_tool("write", "delegate", {}, self.write)
        async def write(self):
            self.started.set()
            await self.api.call_plugin_service("proxy:v1","write",{})
            return "done"
    """,
    )
    make_plugin(
        tmp_path,
        "proxy",
        """
    class Example(Plugin):
        async def on_load(self):
            self.entered=False
            self.api.register_plugin_service("v1",self.invoke)
        async def invoke(self, op, args, context):
            self.entered=True
            return await self.api.call_plugin_service("worker:v1",op,args)
    """,
    )
    make_plugin(
        tmp_path,
        "worker",
        """
    class Example(Plugin):
        async def on_load(self):
            self.entered=asyncio.Event()
            self.go=asyncio.Event()
            self.api.register_plugin_service("v1",self.invoke)
        async def invoke(self, op, args, context):
            self.entered.set()
            await self.go.wait()
            await self.api.plugin_data_set("result",self.api.actor_account_key)
            return {"done":True}
    """,
    )
    await host.discover([tmp_path])
    owners = ["origin", "proxy", "worker"]
    for owner in owners:
        await host.enable(owner)
    return [host.get_record(owner).instance for owner in owners]


@pytest.mark.parametrize("event", ["unregister", "disable", "stop"])
async def test_withdrawn_caller_cannot_enter_queued_service(host, tmp_path, event):
    origin, proxy, worker = await _chain(host, tmp_path)
    worker.go.set()
    stop = asyncio.Event()
    with acting(identity(ALICE)), dispatch_context(None, 1, ALICE, CHAT, stop, []):
        async with asyncio.timeout(3):
            pending = asyncio.create_task(host.tool_registry.get("write").handler())
            await origin.started.wait()
            assert not proxy.entered
            if event == "unregister":
                origin.api.unregister_tool("write")
            elif event == "disable":
                await host.disable("origin")
            else:
                stop.set()
            with pytest.raises(PermissionError):
                await pending
    assert not proxy.entered and not worker.entered.is_set()
    assert await worker.api.plugin_data_get("result") is None
    assert host.catalog_status["calls"] == 0


@pytest.mark.parametrize("revoke", [True, False])
async def test_grandchild_sdk_rechecks_entire_service_chain(host, tmp_path, revoke):
    origin, _, worker = await _chain(host, tmp_path)
    with acting(identity(ALICE)):
        async with asyncio.timeout(3):
            pending = asyncio.create_task(host.tool_registry.get("write").handler())
            await worker.entered.wait()
            if revoke:
                origin.api.unregister_tool("write")
            worker.go.set()
            if revoke:
                with pytest.raises(PermissionError):
                    await pending
            else:
                assert await pending == "done"
    assert await worker.api.plugin_data_get("result") == (None if revoke else ALICE)
    assert host.catalog_status["calls"] == 0


async def test_service_called_outside_a_handler_retains_originating_lease(
    host, tmp_path
):
    origin, _, worker = await _chain(host, tmp_path)
    with acting(identity(ALICE)):
        async with asyncio.timeout(3):
            pending = asyncio.create_task(
                origin.api.call_plugin_service("worker:v1", "write", {})
            )
            await worker.entered.wait()
            await host.disable("origin")
            worker.go.set()
            with pytest.raises(PermissionError):
                await pending
    assert await worker.api.plugin_data_get("result") is None


@pytest.mark.parametrize("method", ["get_active_session_id", "get_session_run_status"])
async def test_sync_session_reads_require_the_bound_chat(host, tmp_path, method):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass", permissions={})
    lookup = Mock(return_value="own")
    setattr(host._event_bus.context.app.message_router, method, lookup)
    address = method == "get_active_session_id"
    own = ChatAddress.parse(CHAT) if address else CHAT
    other = ChatAddress.parse("test:private:other") if address else "test:private:other"
    with acting(identity(ALICE)):
        assert getattr(plugin.api, method)(own) == "own"
        with pytest.raises(PermissionError):
            getattr(plugin.api, method)(other)
    with pytest.raises(PermissionError):
        getattr(plugin.api, method)(own)
    lookup.assert_called_once_with(own)


async def _personal(host):
    await host.discover([Path("nahida_bot/plugins")])
    for owner in ("todo", "notification-router", "daily-brief", "calendar"):
        await host.enable(owner)
    return [host.get_record(k).instance for k in ("daily-brief", "notification-router")]


async def _configure(host, enabled):
    return await host.service_registry.call(
        "daily-brief:briefs.v1",
        "configure",
        {"enabled": enabled},
        PluginServiceContext(ALICE, node_id="pc"),
        desktop=True,
    )


async def test_background_owner_requires_consent_and_an_approved_operation(host):
    brief, router = await _personal(host)

    async def call(api, target="todo:tasks.v1", op="today", actor=ALICE):
        return await api.create_background_task(
            api.call_plugin_service(target, op, {}, actor_account_key=actor)
        )

    for owner in ("todo", "calendar", "daily-brief", "notification-router"):
        with pytest.raises(PermissionError):
            await call(host.get_record(owner).instance.api)
    await _configure(host, True)
    assert await call(brief.api) == {"items": []}
    with pytest.raises(PermissionError):
        await call(brief.api, op="list")
    with pytest.raises(PermissionError):
        await call(brief.api, actor=BOB)
    with pytest.raises(PermissionError):
        await call(brief.api, target="daily-brief:briefs.v1")
    with pytest.raises(PermissionError):
        await call(router.api, target="host.desktop:v1", op="endpoints")
    await _configure(host, False)
    with pytest.raises(PermissionError):
        await call(brief.api)


async def test_scheduled_delivery_is_bound_to_the_pending_notification(
    host, monkeypatch
):
    brief, router = await _personal(host)
    deliveries = []

    async def desktop(operation, args, context):
        assert context.actor_account_key == ALICE
        if operation == "endpoints":
            return {
                "endpoints": [
                    {
                        "node_id": "pc",
                        "fresh": True,
                        "state": {"locked": False, "activity": "active"},
                    }
                ]
            }
        assert operation == "deliver"
        deliveries.append(args)
        return {"ok": True, "receipt": {"status": "accepted"}}

    host.service_registry.register(ServiceEntry("host.desktop", "v1", desktop))
    await _configure(host, True)
    now = (datetime.now(UTC) + timedelta(days=1)).replace(hour=0, minute=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("nahida_bot.plugins.scheduled_services.datetime", Clock)
    await brief.run_due(ALICE, BriefPreferences(enabled=True), now)
    (record,) = (await router.api.plugin_data_list("notification:")).values()
    assert record["owner"] == ALICE
    args = {
        "notification_id": record["id"],
        "body": "altered",
        "title": "wrong",
        "node_id": "other",
    }
    for actor in (ALICE, BOB):
        with pytest.raises(PermissionError):
            await router.api.call_plugin_service(
                "host.desktop:v1", "deliver", args, actor_account_key=actor
            )
    await router.tick()
    await router.tick()
    assert len(deliveries) == 1 and deliveries[0]["body"] == record["request"]["body"]
    with pytest.raises(PermissionError):
        await router.api.call_plugin_service(
            "host.desktop:v1", "deliver", deliveries[0], actor_account_key=ALICE
        )
    assert len(deliveries) == 1


async def test_service_transaction_rolls_back_when_ancestor_is_withdrawn(
    host, tmp_path, monkeypatch
):
    origin, _, worker = await _chain(host, tmp_path)
    worker.go.set()
    db = host._plugin_data_repo._engine
    execute = db.execute

    async def revoke_after_sql(sql, *params):
        cursor = await execute(sql, *params)
        if sql.lstrip().startswith("INSERT INTO plugin_data"):
            assert db.db.in_transaction
            assert origin.api.unregister_tool("write")
        return cursor

    monkeypatch.setattr(db, "execute", revoke_after_sql)
    with acting(identity(ALICE)), pytest.raises(PermissionError):
        await host.tool_registry.get("write").handler()
    assert worker.entered.is_set()
    assert not db.db.in_transaction
    assert await worker.api.plugin_data_get("result") is None
    assert host.catalog_status["calls"] == 0


@pytest.mark.parametrize(
    "date", ["2026-10-29", "2026-10-31", "not-a-date", None, "", {}]
)
async def test_scheduled_today_rejects_other_dates_before_query(
    host, monkeypatch, date
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # UTC is still the previous day in this scenario.
            return datetime(2026, 10, 29, 16, 15, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("nahida_bot.plugins.scheduled_services.datetime", Clock)
    brief, _ = await _personal(host)
    await _configure(host, True)
    invoked = []

    async def call(*args, **kwargs):
        invoked.append(args[2])
        return {"items": []}

    monkeypatch.setattr(host.service_registry, "call", call)

    async def today(args):
        return await brief.api.call_plugin_service(
            "todo:tasks.v1", "today", args, actor_account_key=ALICE
        )

    with pytest.raises(PermissionError):
        await today({"date": date})
    assert not invoked
    assert await today({"date": "2026-10-30"}) == {"items": []}
    original = {}
    assert await today(original) == {"items": []} and not original
    assert invoked == [{"date": "2026-10-30"}] * 2
