"""WebUI bootstrap and system action endpoints.

Bootstrap is unauthenticated (it tells the UI how to authenticate).
System actions (restart/shutdown) are dangerous and require auth.
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status

from nahida_bot.gateway.deps import get_application
from nahida_bot.gateway.schemas import (
    BootstrapResponse,
    SystemActionRequest,
    SystemActionResponse,
)
from nahida_bot.gateway.services import audit_log

logger = structlog.get_logger(__name__)

# Public: no auth required
bootstrap_router = APIRouter()

# Admin: auth required
system_router = APIRouter()


@bootstrap_router.get("/api/webui/bootstrap", response_model=BootstrapResponse)
async def get_bootstrap(
    request: Request,
    app=Depends(get_application),
) -> BootstrapResponse:
    webui_auth = getattr(request.app.state, "webui_auth", None)
    password_auth = bool(webui_auth is not None and webui_auth.password_configured)
    api_token = bool(app.settings.webapi.auth_token)
    auth_mode = "password" if password_auth else "bearer" if api_token else "none"
    return BootstrapResponse(
        app_name=app.settings.app_name,
        version=app.version,
        api_base="/api",
        webui_base="/",
        auth={
            "required": password_auth or api_token,
            "mode": auth_mode,
            "api_token_supported": api_token,
            "session_cookie": password_auth,
        },
        features=[
            {"id": "home", "route": "/", "label": "Overview", "scope": "operator.read"},
            {
                "id": "performance",
                "route": "/performance",
                "label": "Performance",
                "scope": "operator.read",
            },
            {
                "id": "config",
                "route": "/config",
                "label": "Config",
                "scope": "operator.admin",
            },
            {"id": "cron", "route": "/cron", "label": "CRON", "scope": "operator.read"},
            {
                "id": "sessions",
                "route": "/sessions",
                "label": "Sessions",
                "scope": "operator.read",
            },
            {
                "id": "memory",
                "route": "/memory",
                "label": "Memory",
                "scope": "operator.admin",
            },
            {
                "id": "files",
                "route": "/files",
                "label": "Files",
                "scope": "operator.read",
            },
            {
                "id": "logs",
                "route": "/logs",
                "label": "Logs",
                "scope": "operator.read",
            },
            {
                "id": "skills",
                "route": "/skills",
                "label": "Skills",
                "scope": "operator.read",
            },
        ],
        server_time=datetime.now(UTC).isoformat(),
    )


@system_router.post("/api/system/actions/restart", response_model=SystemActionResponse)
async def system_restart(
    body: SystemActionRequest,
    app=Depends(get_application),
) -> SystemActionResponse:
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm=true is required",
        )

    audit_log.audit("system.restart_requested", detail=body.reason)
    logger.warning("webapi.restart_requested", reason=body.reason)

    # Request shutdown; external supervisor must restart.
    app.request_shutdown()

    return SystemActionResponse(
        accepted=True,
        action="restart",
        mode="supervisor_required",
        message="Shutdown requested; external supervisor must restart the process.",
    )


@system_router.post("/api/system/actions/shutdown", response_model=SystemActionResponse)
async def system_shutdown(
    body: SystemActionRequest,
    app=Depends(get_application),
) -> SystemActionResponse:
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm=true is required",
        )

    audit_log.audit("system.shutdown_requested", detail=body.reason)
    logger.warning("webapi.shutdown_requested", reason=body.reason)

    app.request_shutdown()

    return SystemActionResponse(
        accepted=True,
        action="shutdown",
        mode="shutdown_only",
        message="Shutdown requested. Process will exit.",
    )
