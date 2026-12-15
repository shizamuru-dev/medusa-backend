"""Register the application's API routers."""

from fastapi import APIRouter

from routes import auditoriums, groups, mail, system, teachers, weeks
from routes.groups import refresh_schedule as refresh_schedule

router = APIRouter(
    tags=["schedules"],
    responses={
        503: {"description": "Service unavailable - connection error"},
        500: {"description": "Internal server error"},
        429: {"description": "Too many requests - rate limit exceeded"},
    },
)

for module in (mail, system, teachers, weeks, groups, auditoriums):
    router.include_router(module.router)
