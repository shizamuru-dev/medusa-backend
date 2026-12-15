"""System information and health endpoints."""

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import text

from api.circuit_breaker import get_breaker_state
from cache import schedule_cache
from database import engine
from models import VersionResponse
from utils.version import get_build_number, get_git_branch, get_git_commit

router = APIRouter()


@router.get(
    "/version",
    response_model=VersionResponse,
    summary="Get backend version",
    description="Get application version and build metadata",
    tags=["health"],
)
async def get_backend_version(request: Request) -> VersionResponse:
    return VersionResponse(
        version=request.app.version,
        commit=get_git_commit(),
        branch=get_git_branch(),
        build=get_build_number(),
    )


@router.get(
    "/health",
    summary="Check service health",
    description="Check database, Redis, circuit breaker, and background updater readiness.",
    tags=["health"],
)
async def health_check(request: Request):
    checks = {}
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"
    try:
        await schedule_cache._get_client().ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "error"
    checks["circuit_breaker"] = get_breaker_state()
    updater = getattr(request.app.state, "updater", None)
    checks["background_updater"] = (
        "ok" if updater is None or not updater.done() else "stopped"
    )
    healthy = checks["database"] == "ok" and checks["redis"] == "ok"
    return {"status": "ok" if healthy else "degraded", "checks": checks}


@router.get(
    "/", summary="Redirect to docs", description="Redirect to the API documentation"
)
async def redirect_to_docs():
    """Redirect to the API documentation."""
    return RedirectResponse(url="/docs", status_code=302)
