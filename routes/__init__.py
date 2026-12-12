"""
API Routes Module

This module defines the REST API endpoints for the Medusa Backend application.
It provides endpoints for fetching week calculations and BSU class schedules.

Available endpoints:
- GET /: Redirect to API documentation
- GET /weeks: Get week number calculations
- GET /groups/{group_id}/schedules: Get schedule for a specific group and week
- GET /teachers: Resolve a BSU teacher id from a full name
"""

import os
import traceback
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse
from loguru import logger
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import text

from api import (
    WeekActions,
    fetch_auditorium_schedule,
    fetch_auditoriums,
    fetch_schedule,
    fetch_teacher_schedule,
    fetch_week,
    resolve_teacher_id,
    search_teachers,
)
from api.circuit_breaker import get_breaker_state
from cache import schedule_cache
from database import engine, save_schedule
from models import (
    AuditoriumListResponse,
    ScheduleResponse,
    TeacherIdResponse,
    TeacherSearchResponse,
    WeekResponse,
)
from observability.metrics import api_requests
from routes.mail import router as mail_router

# Initialize rate limiter
limiter = Limiter(key_func=get_remote_address)

# Initialize router with tags for API documentation
router = APIRouter(
    tags=["schedules"],
    responses={
        503: {"description": "Service unavailable - connection error"},
        500: {"description": "Internal server error"},
        429: {"description": "Too many requests - rate limit exceeded"},
    },
)
router.include_router(mail_router)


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
    """
    Redirect to the API documentation.

    Returns:
        RedirectResponse: Redirect to API docs
    """
    return RedirectResponse(url="/docs", status_code=302)


@router.get(
    "/teachers",
    response_model=TeacherIdResponse,
    summary="Resolve teacher id",
    description="Resolve a BSU teacher id from a full name via the schedule search",
    responses={404: {"description": "Teacher not found"}},
)
@limiter.limit("60/minute")
async def get_teacher_id(
    request: Request,
    name: str = Query(..., description="Teacher full name", min_length=1),
) -> TeacherIdResponse:
    """Resolve a BSU teacher id, preferring an exact name match."""
    try:
        logger.info(f"Teacher lookup: name={name}")
        teacher_id = await resolve_teacher_id(name)
        return TeacherIdResponse(teacher_id=teacher_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_teacher_id: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_teacher_id: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.get(
    "/weeks",
    response_model=WeekResponse,
    summary="Get week number",
    description="Calculate week number based on action (current/next/previous week)",
)
@limiter.limit("60/minute")
async def get_weeks(
    request: Request,
    action: str = Query(
        "this", description="Week action to perform (this, next, last)"
    ),
    week: Optional[str] = Query(
        None, description="Base week number for calculations (optional)"
    ),
) -> WeekResponse:
    """
    Get the week number based on the specified action and optional base week.

    This endpoint calculates academic week numbers for BSU schedule system.
    It can return the current week, next week, or previous week number.

    Args:
        action: Week action to perform (this, next, last)
        week: Base week number for relative calculations (optional)

    Returns:
        WeekResponse: JSON response containing the calculated week number

    Raises:
        HTTPException:
            - 503: Service unavailable due to connection errors
            - 500: Internal server error for unexpected issues

    Example:
        GET /weeks?action=this -> {"week": "15"}
        GET /weeks?action=next&week=2508202531082025 -> {"week": "2608202531082025"}
    """
    try:
        logger.info(f"Week calculation request: action={action}, week={week}")
        # Convert string action to enum
        action_mapping = {
            "this": WeekActions.THIS_WEEK,
            "next": WeekActions.NEXT_WEEK,
            "last": WeekActions.LAST_WEEK,
        }

        week_action = action_mapping.get(action, WeekActions.THIS_WEEK)
        week_number = await fetch_week(action=week_action, week=week or "0")
        logger.debug(f"Calculated week: {week_number}")
        return WeekResponse(week=str(week_number))
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_weeks: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_weeks: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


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
    """
    Get schedule for a specific BSU group and academic week.

    This endpoint allows fetching schedules for any specific week number.
    If no week is specified, it defaults to the current academic week.
    The schedule data includes class times, subjects, rooms, and instructors.

    Args:
        group_id: The BSU group ID for which the schedule is requested
        week: Academic week number (optional, defaults to current week)

    Returns:
        ScheduleResponse: JSON response containing the schedule data for the specified week

    Raises:
        HTTPException:
            - 503: Service unavailable due to connection errors
            - 500: Internal server error for unexpected issues

    Example:
        GET /groups/12345/schedules?week=15
        GET /groups/12345/schedules  # Uses current week
    """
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
    """Refresh and persist a group's schedule using the protected admin endpoint.

    The request requires ``ADMIN_API_TOKEN`` and is rate-limited per group.
    """
    admin_token = os.getenv("ADMIN_API_TOKEN")
    # Sanitize Authorization header in logs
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


@router.get(
    "/teachers/search",
    response_model=TeacherSearchResponse,
    summary="Search teachers",
    description="Search BSU teachers by name; returns matches with their ids",
    responses={404: {"description": "No teachers found"}},
)
@limiter.limit("60/minute")
async def search_teachers_endpoint(
    request: Request,
    query: str = Query(..., description="Teacher name or part of it", min_length=1),
) -> TeacherSearchResponse:
    """
    Search BSU teachers by name.

    Returns all teachers matching the query with their ids, ranks, departments
    and faculties. Use the returned id to fetch the teacher's schedule via
    ``GET /teachers/{teacher_id}/schedules``.

    Example:
        GET /teachers/search?query=Ануфриева
    """
    try:
        logger.info(f"Teacher search: query={query}")
        teachers = await search_teachers(query)
        return TeacherSearchResponse(teachers=teachers)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConnectionError as e:
        logger.error(
            f"Connection error in search_teachers: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in search_teachers: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.get(
    "/teachers/{teacher_id}/schedules",
    response_model=ScheduleResponse,
    summary="Get teacher schedule",
    description="Fetch schedule for a specific teacher for the current week",
)
@limiter.limit("60/minute")
async def get_teacher_schedule(
    request: Request,
    teacher_id: int = Path(..., description="BSU teacher ID", examples=[107180]),
) -> ScheduleResponse:
    """
    Get schedule for a specific BSU teacher.

    This endpoint fetches the schedule for a teacher for the current week.
    The schedule data includes all classes the teacher is teaching across all groups.

    Args:
        teacher_id: The BSU teacher ID

    Returns:
        ScheduleResponse: JSON response containing the schedule data

    Raises:
        HTTPException:
            - 503: Service unavailable due to connection errors
            - 500: Internal server error for unexpected issues

    Example:
        GET /teachers/107180/schedules
    """
    try:
        logger.info(f"Teacher schedule request: teacher_id={teacher_id}")
        schedule = await fetch_teacher_schedule(teacher_id)
        logger.info(f"Successfully fetched schedule for teacher {teacher_id}")
        return ScheduleResponse(schedule=schedule)
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_teacher_schedule for teacher {teacher_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_teacher_schedule for teacher {teacher_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.get(
    "/auditoriums",
    response_model=AuditoriumListResponse,
    summary="Get all auditoriums",
    description="Fetch list of all available auditoriums in the university",
)
@limiter.limit("30/minute")
async def get_auditoriums(request: Request) -> AuditoriumListResponse:
    """
    Get list of all available auditoriums.

    This endpoint fetches all auditoriums from all buildings in the university.
    The data can be used for searching and selecting auditoriums.

    Returns:
        AuditoriumListResponse: JSON response containing list of auditoriums

    Raises:
        HTTPException:
            - 503: Service unavailable due to connection errors
            - 500: Internal server error for unexpected issues

    Example:
        GET /auditoriums
    """
    try:
        logger.info("Auditoriums list request")
        auditoriums = await fetch_auditoriums()
        logger.info(f"Successfully fetched {len(auditoriums)} auditoriums")
        return AuditoriumListResponse(auditoriums=auditoriums)
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_auditoriums: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_auditoriums: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


@router.get(
    "/auditoriums/{auditorium_id}/schedules",
    response_model=ScheduleResponse,
    summary="Get auditorium schedule",
    description="Fetch schedule for a specific auditorium and week",
)
@limiter.limit("60/minute")
async def get_auditorium_schedule(
    request: Request,
    auditorium_id: str = Path(..., description="BSU auditorium ID", examples=["7236"]),
    week: Optional[str] = Query(
        None,
        description="Academic week number (defaults to current week)",
        examples=["0109202507092025"],
    ),
) -> ScheduleResponse:
    """
    Get schedule for a specific auditorium.

    This endpoint fetches the schedule for an auditorium showing all classes
    that take place in that room during the specified week.

    Args:
        auditorium_id: The BSU auditorium ID
        week: Academic week number (optional, defaults to current week)

    Returns:
        ScheduleResponse: JSON response containing the schedule data

    Raises:
        HTTPException:
            - 503: Service unavailable due to connection errors
            - 500: Internal server error for unexpected issues

    Example:
        GET /auditoriums/7236/schedules
        GET /auditoriums/7236/schedules?week=0109202507092025
    """
    try:
        logger.info(
            f"Auditorium schedule request: auditorium_id={auditorium_id}, week={week}"
        )
        schedule = await fetch_auditorium_schedule(auditorium_id, week)
        logger.info(f"Successfully fetched schedule for auditorium {auditorium_id}")
        return ScheduleResponse(schedule=schedule)
    except ConnectionError as e:
        logger.error(
            f"Connection error in get_auditorium_schedule for auditorium {auditorium_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(
            f"Unexpected error in get_auditorium_schedule for auditorium {auditorium_id}: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")
