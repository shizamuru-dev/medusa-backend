"""Academic week calculations."""

import traceback
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from loguru import logger

from api import WeekActions, fetch_week
from models import WeekResponse
from routes.limiter import limiter

router = APIRouter()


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
    """Calculate the current, next or previous academic week."""
    try:
        logger.info(f"Week calculation request: action={action}, week={week}")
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
