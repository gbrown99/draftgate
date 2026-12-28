"""The overview and status pages."""

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.dependencies import get_settings, require_session
from app.planning_store import list_planning_jobs
from app.readiness import check_services
from app.web import render

router = APIRouter()


@router.get("/")
def home(request: Request) -> HTMLResponse:
    settings = get_settings(request)
    return render(
        request,
        "index.html",
        page_title="Overview",
        active_page="overview",
        planner_model=settings.planner_model,
        coder_model=settings.coder_model,
        jobs=list_planning_jobs(
            settings.database_path,
            user_id=require_session(request).user.id,
            limit=5,
        ),
    )


@router.get("/status")
def system_status(request: Request) -> HTMLResponse:
    return render(
        request,
        "system_status.html",
        page_title="Status",
        active_page="status",
        services=check_services(get_settings(request)),
        checked_at=datetime.now(UTC),
    )


@router.get("/partials/readiness")
def readiness(request: Request) -> HTMLResponse:
    return render(
        request,
        "partials/readiness_panel.html",
        services=check_services(get_settings(request)),
        checked_at=datetime.now(UTC),
    )
