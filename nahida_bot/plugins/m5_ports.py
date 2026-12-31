"""Narrow host operations for the bundled command, KB and pomodoro packages.

These are internal adapters to the existing plugin API. All public methods
revalidate the generation when invoked, including methods retained across a
reload and operations resuming after I/O. The host retains service ownership.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from nahida_bot.core.chat_address import typed_address_from_session_context
from nahida_bot.core.context import current_session
from nahida_bot.plugins.plugin_calls import bound_operation

if TYPE_CHECKING:
    from nahida_bot.plugins.api_bridge import RealBotAPI

PORTS = frozenset(
    {
        "scheduler_service",
        "authorize_cron_script",
        "get_document_store_manager",
        "exec_runner",
        "message_router",
        "get_workspace_binding",
        "get_model_router",
        "orchestration_service",
        "desktop_control_service",
        "desktop_announcement_service",
    }
)

type Check = Callable[[], None]


def _immediate(check: Check, operation: Callable[..., Any]) -> Callable[..., Any]:
    def invoke(*args: Any, **kwargs: Any) -> Any:
        check()
        return operation(*args, **kwargs)

    return invoke


def _async(check: Check, operation: Callable[..., Any]) -> Callable[..., Any]:
    @bound_operation
    async def invoke(*args: Any, **kwargs: Any) -> Any:
        check()
        result = await operation(*args, **kwargs)
        check()
        return result

    return invoke


class _Port:
    """Only value snapshots and already-guarded functions are visible."""

    __slots__ = ("__check", "__members")

    def __init__(self, check: Check, **members: Any) -> None:
        self.__check = check
        self.__members = members

    def __getattr__(self, name: str) -> Any:
        if name not in self.__members:
            raise AttributeError(name)
        self.__check()
        return self.__members[name]


def _methods(target: Any, check: Check, names: str) -> dict[str, Any]:
    return {
        name: _async(check, method)
        for name in names.split()
        if callable(method := getattr(target, name, None))
    }


class ExecPort(_Port):
    """Command limits plus two operations, never the execution pool itself."""

    __slots__ = ()

    def __init__(self, runner: Any, check: Check, active: Check) -> None:
        from nahida_bot.core.config import ExecutionConfig

        policy = runner if runner is not None else ExecutionConfig()

        async def run(
            command: str, *, timeout: float, cwd: str | None, env: dict[str, str] | None
        ) -> Any:
            if runner is None:
                raise RuntimeError("Host command execution is unavailable")
            return await runner.run(command, timeout=timeout, cwd=cwd, env=env)

        def resolve(requested: float | None = None) -> float:
            if runner is None:
                raise RuntimeError("Host command execution is unavailable")
            return runner.resolve_tool_timeout(requested)

        super().__init__(
            check,
            default_timeout_seconds=policy.default_timeout_seconds,
            max_timeout_seconds=policy.max_timeout_seconds,
            memory_limit_mb=policy.memory_limit_mb,
            resolve_tool_timeout=_immediate(check, resolve),
            run=_async(active, run),
        )


def stop_status(router: Any, session_id: str) -> str:
    """Read legacy tracker state in the host, without passing the tracker out."""
    runner = router._runner
    if runner is None:
        return "unavailable"
    tracker = runner.run_tracker
    run = tracker.get(session_id)
    if run is None:
        return "idle"
    if run.task.done():
        tracker.finish(session_id, run.stop_event)
        return "finished"
    return "active"


async def review_script(
    bridge: Any, *, command: str, working_dir: str, prompt: str
) -> None:
    """Review the exact script under the trusted session, shared with v2."""
    context = current_session.get()
    if context is None:
        return
    bus = getattr(bridge, "_event_bus", None)
    app = getattr(getattr(bus, "context", None), "app", None)
    gate = getattr(app, "_authorization_gate", None)
    if gate is None or not getattr(gate, "enabled", False):
        return
    address = typed_address_from_session_context(context)
    await gate.authorize_call(
        "exec",
        context.actor_account_key,
        {"command": command, "working_dir": working_dir},
        chat_address=address.chat_key if address else "",
        user_request=prompt,
        tool_description="Persist a recurring host shell script; it will be reviewed again at execution.",
    )


def _message_router(router: Any, active: Check) -> _Port:
    return _Port(
        active,
        stop_status=_immediate(
            active, lambda session_id: stop_status(router, session_id)
        ),
        control_group_work=_immediate(active, router.control_group_work),
        invalidate_session=_immediate(active, router.invalidate_session),
        **_methods(router, active, "execute_mute_command steer_message"),
    )


def _models(bridge: RealBotAPI, check: Check, active: Check) -> Any:
    router = bridge.get_model_router()
    if router is None:
        return None
    knowledge = bridge._plugin_id == "knowledge_base"
    allowed = "embedding" if knowledge else "desktop_screen_observe"

    def resolve(
        task: str,
        *,
        explicit: str = "",
        default_spec: str = "",
        fallback: str = "disabled",
    ) -> Any:
        if task != allowed:
            raise PermissionError("Model task not granted")
        from nahida_bot.agent.providers.router import (
            ModelRouter,
            resolve_task_candidates,
            run_routed_chat,
        )

        candidates = resolve_task_candidates(
            router,
            task,
            explicit=explicit,
            default_spec=default_spec,
            fallback=fallback,  # type: ignore[arg-type]
        )
        selected = candidates[0] if candidates else None
        if selected is None:
            return None
        slot = selected.slot
        model_name = selected.model or slot.default_model
        method = "embed_texts" if knowledge else "chat"
        operation = getattr(slot.provider, method, None)

        async def invoke(*args: Any, model: str, **kwargs: Any) -> Any:
            if operation is None or model != model_name:
                raise PermissionError("Routed model changed")
            if not knowledge and candidates and isinstance(router, ModelRouter):
                response, _used = await run_routed_chat(
                    router,
                    candidates,
                    lambda candidate: candidate.slot.provider.chat(
                        *args, model=candidate.effective_model, **kwargs
                    ),
                    task=task,
                )
                return response
            return await operation(*args, model=model, **kwargs)

        provider = _Port(
            check, **({method: _async(active, invoke)} if callable(operation) else {})
        )
        slot_view = _Port(
            check, id=slot.id, default_model=slot.default_model, provider=provider
        )
        return _Port(
            check, model=selected.model, reason=selected.reason, slot=slot_view
        )

    return _Port(check, resolve_for_task=_immediate(check, resolve))


def _collections(bridge: RealBotAPI, check: Check, active: Check) -> Any:
    from nahida_bot.agent.storage.repository import _safe_collection_name

    manager = bridge.get_document_store_manager()
    if manager is None:
        return None

    def bound(name: str, store: Any, *, write: bool = False) -> Check:
        def validate() -> None:
            (active if write else check)()
            if manager.get(name) is not store:
                raise PermissionError("Collection identity expired")

        return validate

    def collection(name: str, store: Any) -> _Port | None:
        if store is None:
            return None
        read = bound(name, store)
        write = bound(name, store, write=True)
        return _Port(
            read,
            **_methods(
                store,
                read,
                "count get list_documents search search_vector search_hybrid get_neighbors get_children get_parents get_descendants",
            ),
            **_methods(store, write, "put embed_documents"),
        )

    def get(name: str) -> Any:
        return collection(name, manager.get(_safe_collection_name(name)))

    async def create(name: str) -> Any:
        return collection(name, await manager.create(_safe_collection_name(name)))

    async def get_or_create(name: str) -> Any:
        # Preparation may reopen persisted stores, never create an arbitrary
        # collection. Validate the key before the split DB path is resolved.
        _safe_collection_name(name)
        if not bridge._registrations_active:
            known = await bridge.plugin_data_get("kb_collections")
            check()
            if not isinstance(known, dict) or name not in known:
                raise PermissionError("New collection requires an active plugin")
        return collection(name, await manager.get_or_create(name))

    async def delete(name: str) -> bool:
        return await manager.delete_collection(_safe_collection_name(name))

    def vector_index(name: str, *, dimensions: int) -> _Port:
        store = manager.get(_safe_collection_name(name))
        if store is None:
            raise LookupError("Collection unavailable")
        validate = bound(name, store, write=True)
        index = manager.vector_index(name, dimensions=dimensions)
        return _Port(
            validate,
            **_methods(
                index, validate, "setup search count embedding_ids upsert delete drop"
            ),
        )

    return _Port(
        check,
        list_collections=_immediate(check, manager.list_collections),
        get=_immediate(check, get),
        create=_async(active, create),
        get_or_create=_async(check, get_or_create),
        delete_collection=_async(active, delete),
        vector_index=_immediate(active, vector_index),
    )


_ASYNC_PORTS = {
    "scheduler_service": "create_job list_jobs get_job update_job cancel_job delete_job",
    "orchestration_service": "spawn_subagent list_tasks wait_for_task stop_task",
    "desktop_control_service": "exec file_read screenshot input pomodoro",
    "desktop_announcement_service": "announce",
}


def resolve_port(bridge: RealBotAPI, name: str, check: Check) -> Any:
    """Resolve one trusted SDK member. All child ports share this check."""
    if name not in PORTS:
        raise AttributeError(name)
    check()

    def active() -> None:
        check()
        if not bridge._registrations_active:
            raise PermissionError("Plugin is not active")

    if name == "exec_runner":
        return ExecPort(bridge.exec_runner, check, active)
    if name == "get_workspace_binding":
        return _immediate(check, bridge.get_workspace_binding)
    if name == "get_model_router":
        return _immediate(check, lambda: _models(bridge, check, active))
    if name == "get_document_store_manager":
        return _immediate(check, lambda: _collections(bridge, check, active))
    if name == "authorize_cron_script":
        return _async(active, lambda **kw: review_script(bridge, **kw))

    target = getattr(bridge, name)
    if target is None:
        return None
    if name == "message_router":
        return _message_router(target, active)
    methods = _ASYNC_PORTS[name]
    if bridge._plugin_id == "nahida.pomodoro":
        methods = "pomodoro"
    return _Port(active, **_methods(target, active, methods))
