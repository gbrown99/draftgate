"""The FastAPI application."""

import logging
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import APP_DIR, load_settings
from app.database import get_session, initialize_database
from app.errors import add_error_handlers
from app.planning_store import recover_interrupted_jobs
from app.routers import account, admin, auth, chat, pages, planning
from app.security import token_hash
from app.web import is_htmx, wants_html

logger = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "base-uri 'self'; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "script-src 'self'; "
        "style-src 'self'"
    ),
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@asynccontextmanager
async def lifespan(application: FastAPI):
    database_path = application.state.settings.database_path
    initialize_database(database_path)
    recovered = recover_interrupted_jobs(database_path)
    if recovered:
        logger.warning("Freed %d planning job(s) interrupted by the last shutdown", recovered)
    yield


app = FastAPI(
    title="DraftGate",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.state.settings = load_settings()
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
add_error_handlers(app)


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    """Everything except the sign-in page and static files needs a session."""
    settings = request.app.state.settings
    is_static = request.url.path.startswith("/static/")
    request.state.authenticated_session = None

    session_token = request.cookies.get(settings.session_cookie_name)
    if session_token and not is_static:
        request.state.authenticated_session = get_session(
            settings.database_path,
            token_hash=token_hash(session_token),
        )

    is_public = is_static or request.url.path == "/login"
    if is_public or request.state.authenticated_session:
        response = await call_next(request)
    else:
        response = _ask_to_sign_in(request)
    response.headers.update(SECURITY_HEADERS)
    return response


def _ask_to_sign_in(request: Request) -> Response:
    if is_htmx(request):
        # This was a request for part of a page, so come back to the whole page.
        next_path = urlsplit(request.headers.get("HX-Current-URL", "")).path or "/"
        login_url = f"/login?next={quote(next_path)}"
        return Response(status_code=401, headers={"HX-Redirect": login_url})
    if not wants_html(request):
        return JSONResponse({"detail": "Sign in first."}, status_code=401)

    next_path = "/"
    if request.method == "GET":
        next_path = request.url.path
        if request.url.query:
            next_path += f"?{request.url.query}"
    return RedirectResponse(url=f"/login?next={quote(next_path)}", status_code=303)


app.include_router(auth.router)
app.include_router(account.router)
app.include_router(pages.router)
app.include_router(planning.router)
app.include_router(chat.router)
app.include_router(admin.router)
