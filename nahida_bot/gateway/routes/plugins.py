"""Plugin management endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, runtime_checkable

import structlog
from fastapi import APIRouter, Depends, HTTPException, status

from nahida_bot.core.exceptions import PluginLoadError, PluginStateError
from nahida_bot.gateway.deps import get_application
from nahida_bot.gateway.schemas import (
    PluginActionResponse,
    PluginListResponse,
    PluginPageResponse,
    PluginPageActionRequest,
    PluginSummaryResponse,
)
from nahida_bot.plugins.manager import PluginRecord, PluginState

logger = structlog.get_logger(__name__)

router = APIRouter()
_MAX_PLUGIN_PAGE_BYTES = 1024 * 1024


@runtime_checkable
class _ModelDumpable(Protocol):
    def model_dump(self) -> Mapping[str, Any]: ...


def _require_plugin_manager(app):
    if app.plugin_manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Plugin manager not initialized",
        )
    return app.plugin_manager


@router.get("/api/plugins", response_model=PluginListResponse)
async def list_plugins(app=Depends(get_application)) -> PluginListResponse:
    manager = _require_plugin_manager(app)
    records = sorted(
        manager.list_plugins(),
        key=lambda record: (record.manifest.load_phase, record.manifest.id),
    )
    return PluginListResponse(
        plugins=[_record_to_response(record) for record in records]
    )


@router.get("/api/plugins/{plugin_id}", response_model=PluginSummaryResponse)
async def get_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginSummaryResponse:
    manager = _require_plugin_manager(app)
    record = manager.get_record(plugin_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plugin not found",
        )
    return _record_to_response(record)


@router.get(
    "/api/plugins/{plugin_id}/pages/{page_id}",
    response_model=PluginPageResponse,
)
async def get_plugin_page(
    plugin_id: str,
    page_id: str,
    app=Depends(get_application),
) -> PluginPageResponse:
    manager = _require_plugin_manager(app)
    record = manager.get_record(plugin_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Plugin not found")
    if record.state != PluginState.ENABLED:
        raise HTTPException(status_code=409, detail="Plugin is not enabled")

    page = next(
        (item for item in record.manifest.contributes.pages if item.id == page_id),
        None,
    )
    if page is None:
        raise HTTPException(status_code=404, detail="Plugin page not found")
    entry = record.plugin_dir / page.entry
    plugin_root = record.plugin_dir.resolve()
    candidate = entry.resolve()
    try:
        candidate.relative_to(plugin_root)
    except ValueError:
        raise HTTPException(
            status_code=400, detail="Plugin page escapes plugin root"
        ) from None
    if candidate.suffix.lower() != ".html" or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Plugin page entry not found")
    if candidate.stat().st_size > _MAX_PLUGIN_PAGE_BYTES:
        raise HTTPException(status_code=413, detail="Plugin page exceeds 1 MiB")
    try:
        html = candidate.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400, detail="Plugin page must be UTF-8"
        ) from exc
    return PluginPageResponse(
        plugin_id=record.manifest.id,
        plugin_name=record.manifest.name,
        page_id=page.id,
        target=page.target,
        title=page.title or page.id,
        html=html,
    )


@router.post("/api/plugins/{plugin_id}/pages/{page_id}/actions")
async def plugin_page_action(
    plugin_id: str,
    page_id: str,
    body: PluginPageActionRequest,
    app=Depends(get_application),
) -> dict[str, Any]:
    """Authenticated page RPC, confined to a declared page of an enabled plugin."""
    manager = _require_plugin_manager(app)
    record = manager.get_record(plugin_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Plugin not found")
    if record.state != PluginState.ENABLED:
        raise HTTPException(status_code=409, detail="Plugin is not enabled")
    if not any(
        page.id == page_id and page.target == "webui.admin"
        for page in record.manifest.contributes.pages
    ):
        raise HTTPException(status_code=404, detail="Plugin admin page not found")
    if record.api_bridge is None:
        raise HTTPException(status_code=409, detail="Plugin backend is unavailable")
    try:
        return await record.api_bridge.dispatch_page_action(
            page_id, body.action, body.payload
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/plugins/{plugin_id}/load", response_model=PluginActionResponse)
async def load_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginActionResponse:
    manager = _require_plugin_manager(app)
    return await _run_plugin_action(
        plugin_id,
        "load",
        manager.get_record,
        manager.load,
    )


@router.post("/api/plugins/{plugin_id}/enable", response_model=PluginActionResponse)
async def enable_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginActionResponse:
    manager = _require_plugin_manager(app)
    return await _run_plugin_action(
        plugin_id,
        "enable",
        manager.get_record,
        manager.enable,
    )


@router.post("/api/plugins/{plugin_id}/disable", response_model=PluginActionResponse)
async def disable_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginActionResponse:
    manager = _require_plugin_manager(app)
    return await _run_plugin_action(
        plugin_id,
        "disable",
        manager.get_record,
        manager.disable,
    )


@router.post("/api/plugins/{plugin_id}/reload", response_model=PluginActionResponse)
async def reload_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginActionResponse:
    manager = _require_plugin_manager(app)
    return await _run_plugin_action(
        plugin_id,
        "reload",
        manager.get_record,
        manager.reload,
    )


@router.post("/api/plugins/{plugin_id}/unload", response_model=PluginActionResponse)
async def unload_plugin(
    plugin_id: str,
    app=Depends(get_application),
) -> PluginActionResponse:
    manager = _require_plugin_manager(app)
    return await _run_plugin_action(
        plugin_id,
        "unload",
        manager.get_record,
        manager.unload,
    )


async def _run_plugin_action(
    plugin_id: str,
    action: str,
    get_record: Callable[[str], PluginRecord | None],
    operation: Callable[[str], Awaitable[None]],
) -> PluginActionResponse:
    if get_record(plugin_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plugin not found",
        )

    try:
        await operation(plugin_id)
    except PluginStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except PluginLoadError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    record = get_record(plugin_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Plugin not found",
        )

    logger.info("webapi.plugin_action", plugin_id=plugin_id, action=action)
    return PluginActionResponse(
        plugin_id=plugin_id,
        action=action,
        state=record.state.value,
        status="ok",
    )


def _record_to_response(record: PluginRecord) -> PluginSummaryResponse:
    manifest = record.manifest
    config = manifest.config or {}
    return PluginSummaryResponse(
        id=manifest.id,
        generation=record.generation,
        restart_required=record.restart_required,
        name=manifest.name,
        version=manifest.version,
        description=manifest.description,
        state=record.state.value,
        configured_enabled=record.configured_enabled,
        path=str(record.plugin_dir),
        entrypoint=manifest.entrypoint,
        load_phase=manifest.load_phase,
        nahida_bot_version=manifest.nahida_bot_version,
        sdk_version=manifest.sdk_version,
        error_message=record.error_message,
        permissions=_dump_model(manifest.permissions),
        capabilities=_dump_model(manifest.capabilities),
        contributes=_dump_model(manifest.contributes),
        runtimes=manifest.runtimes.model_dump(exclude_none=True),
        depends_on=[_dump_model(item) for item in manifest.depends_on],
        config_keys=sorted(str(key) for key in config.keys()),
        config_schema=dict(manifest.config_schema or {}),
        has_config=bool(config),
        has_instance=record.instance is not None,
        has_runtime_api=record.api_bridge is not None,
    )


def _dump_model(value: object) -> dict[str, Any]:
    if isinstance(value, _ModelDumpable):
        return _dump_mapping(value.model_dump())
    if isinstance(value, Mapping):
        return _dump_mapping(value)
    return {}


def _dump_mapping(value: Mapping[Any, Any]) -> dict[str, Any]:
    return {str(key): item for key, item in value.items()}
