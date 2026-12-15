"""Teacher lookup, search and schedules."""

import traceback

from fastapi import APIRouter, HTTPException, Path, Query, Request
from loguru import logger

from api import fetch_teacher_schedule, resolve_teacher_id, search_teachers
from models import ScheduleResponse, TeacherIdResponse, TeacherSearchResponse
from routes.limiter import limiter

router = APIRouter()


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
    """Search BSU teachers by name."""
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
    """Get schedule for a specific BSU teacher."""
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
