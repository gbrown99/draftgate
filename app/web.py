"""Rendering pages."""

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import APP_DIR


def _shared_context(request: Request) -> dict[str, object]:
    session = getattr(request.state, "authenticated_session", None)
    return {
        "current_user": session.user if session else None,
        "csrf_token": session.csrf_token if session else None,
    }


templates = Jinja2Templates(
    directory=APP_DIR / "templates",
    context_processors=[_shared_context],
)


def render(
    request: Request,
    template: str,
    *,
    status_code: int = 200,
    **context: object,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name=template,
        context=context,
        status_code=status_code,
    )


def wants_html(request: Request) -> bool:
    """True for a browser opening a page, false for scripts and API clients."""
    return "text/html" in request.headers.get("accept", "")


def is_htmx(request: Request) -> bool:
    """True when HTMX is asking for part of a page."""
    return request.headers.get("HX-Request") == "true"
