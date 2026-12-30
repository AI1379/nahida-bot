"""System status endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from nahida_bot.core.performance.models import Dashboard
from nahida_bot.gateway.deps import get_application
from nahida_bot.gateway.schemas import StatusResponse
from nahida_bot.gateway.services.status_service import collect_status

router = APIRouter()


@router.get("/api/coordination")
async def get_coordination(
    response: Response, app=Depends(get_application)
) -> dict[str, int | str | bool]:
    """Bounded diagnostics only. No task IDs, arguments or replay controls."""
    response.headers["Cache-Control"] = "no-store"
    if app.session_runner is None:
        raise HTTPException(503, "Session runner not initialized")
    store = app.coordination_store
    return {
        **app.session_runner.run_tracker.coordination_status,
        "loop_backend": app.agent_loop.loop_backend
        if app.agent_loop is not None
        else "disabled",
        "durable_effects": store is not None,
        **(await store.pending_counts() if store else {"dispatching": 0, "unknown": 0}),
    }


@router.get("/api/plugin-catalog")
async def get_plugin_catalog(
    response: Response, app=Depends(get_application)
) -> dict[str, int | str]:
    """Expose the selected backend and bounded counts only."""
    response.headers["Cache-Control"] = "no-store"
    if app.plugin_manager is None:
        raise HTTPException(503, "Plugin manager not initialized")
    return app.plugin_manager.catalog_status


@router.get("/api/performance", response_model=Dashboard)
async def get_performance(
    response: Response,
    window_minutes: int = Query(60),
    baseline_id: str | None = Query(None, pattern=r"^(none|[a-f0-9]{16})$"),
    app=Depends(get_application),
) -> Dashboard:
    """Compare this boot's recent window with the end of a previous boot."""
    if window_minutes not in (15, 60, 360, 1440):
        raise HTTPException(422, "window_minutes must be 15, 60, 360 or 1440")
    response.headers["Cache-Control"] = "no-store"
    return await app.performance.dashboard(window_minutes, baseline_id)


@router.get("/api/status", response_model=StatusResponse)
async def get_status(app=Depends(get_application)) -> StatusResponse:
    status = collect_status(app)
    usage = app._usage_ledger.get_totals() if app._usage_ledger else None

    return StatusResponse(
        app={
            "name": status.name,
            "version": status.version,
            "debug": status.debug,
            "started": status.started,
            "started_at": status.started_at,
            "uptime_seconds": status.uptime_seconds,
            "pid": status.pid,
        },
        resources={
            "cpu_percent": status.resources.cpu_percent,
            "memory_rss_bytes": status.resources.memory_rss_bytes,
            "memory_percent": status.resources.memory_percent,
            "disk_free_bytes": status.resources.disk_free_bytes,
            "db_size_bytes": status.resources.db_size_bytes,
            "workspace_size_bytes": status.resources.workspace_size_bytes,
        },
        services={
            "router": status.services.router,
            "scheduler": status.services.scheduler,
            "webapi": status.services.webapi,
            "memory": status.services.memory,
            "workspace": status.services.workspace,
        },
        usage={
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cached_tokens": usage.cached_tokens if usage else 0,
            "reasoning_tokens": usage.reasoning_tokens if usage else 0,
            "estimated_cost": usage.estimated_cost if usage else None,
            "currency": None,
        },
    )
