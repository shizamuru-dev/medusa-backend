"""Auditorium list and schedules."""

import traceback
from typing import Optional

from fastapi import APIRouter, HTTPException, Path, Query, Request
from loguru import logger

from api import fetch_auditorium_schedule, fetch_auditoriums
from models import AuditoriumListResponse, ScheduleResponse
from routes.limiter import limiter

router = APIRouter()


@router.get(
    "/auditoriums",
    response_model=AuditoriumListResponse,
    summary="Get all auditoriums",
    description="Fetch list of all available auditoriums in the university",
)
@limiter.limit("30/minute")
async def get_auditoriums(request: Request) -> AuditoriumListResponse:
    """Get list of all available auditoriums."""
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
    """Get schedule for a specific auditorium."""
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
