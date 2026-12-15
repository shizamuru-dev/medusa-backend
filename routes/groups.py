"""Group schedules and administrative refresh."""

import os
import traceback
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from loguru import logger

from api import fetch_schedule
from cache import schedule_cache
from database import save_schedule
from models import ScheduleResponse
from observability.metrics import api_requests
from routes.limiter import limiter

router = APIRouter()


@router.get(
    "/groups/{group_id}/schedules/current",
    response_model=ScheduleResponse,
    summary="Get current schedule",
    description="Fetch the current week's schedule for a specific group",
)
@router.get(
    "/groups/{group_id}/schedules",
    response_model=ScheduleResponse,
    summary="Get schedule by week",
    description="Fetch schedule for a specific group and week number",
)
@limiter.limit("60/minute")
async def get_schedules(
    request: Request,
    group_id: int = Path(..., description="BSU group ID", examples=[12345]),
    week: Optional[str] = Query(
        None,
        description="Academic week number (defaults to current week)",
        examples=["0109202507092025"],
    ),
) -> ScheduleResponse:
    """Get schedule for a specific BSU group and academic week."""
    try:
        logger.info(f"Schedule request: group_id={group_id}, week={week}")
        schedule = await fetch_schedule(group=group_id, week=week)
        await save_schedule(group_id, schedule)
        logger.info(f"Successfully fetched schedule for group {group_id}")
        return ScheduleResponse(schedule=schedule)
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_schedules for group {group_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_schedules for group {group_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.post(
    "/groups/{group_id}/schedules/refresh",
    response_model=ScheduleResponse,
    summary="Refresh schedule",
    description="Fetch the latest schedule and persist it for background updates",
)
async def refresh_schedule(
    group_id: int = Path(..., description="BSU group ID", examples=[12345]),
    week: Optional[str] = Query(None, description="Academic week number"),
    authorization: Optional[str] = Header(None),
) -> ScheduleResponse:
    """Refresh and persist a group's schedule using the protected admin endpoint."""
    admin_token = os.getenv("ADMIN_API_TOKEN")
    masked_auth = (
        "Bearer ***" if authorization and authorization.startswith("Bearer ") else None
    )
    if not admin_token or authorization != f"Bearer {admin_token}":
        logger.warning(
            f"Unauthorized admin refresh attempt for group {group_id}, auth: {masked_auth}"
        )
        raise HTTPException(status_code=401, detail="Admin API token required")
    rate_limit = int(os.getenv("ADMIN_REFRESH_RATE_LIMIT", "5"))
    rate_window = int(os.getenv("ADMIN_REFRESH_RATE_WINDOW_SECONDS", "60"))
    allowed = await schedule_cache.allow_request(
        f"medusa:admin-refresh:{group_id}", rate_limit, rate_window
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Refresh rate limit exceeded")
    lock_token = await schedule_cache.acquire_lock(f"admin-refresh:{group_id}", ttl=300)
    if not lock_token:
        raise HTTPException(status_code=409, detail="A refresh is already in progress")
    try:
        schedule = await fetch_schedule(group=group_id, week=week)
        await save_schedule(group_id, schedule)
        api_requests.labels("POST", "/groups/{group_id}/schedules/refresh", "200").inc()
        return ScheduleResponse(schedule=schedule)
    except ConnectionError as e:
        api_requests.labels("POST", "/groups/{group_id}/schedules/refresh", "503").inc()
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        api_requests.labels("POST", "/groups/{group_id}/schedules/refresh", "500").inc()
        logger.exception("Failed to refresh schedule for group %s", group_id)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await schedule_cache.release_lock(f"admin-refresh:{group_id}", lock_token)
