"""Signing in and out."""

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.database import create_session, delete_session, user_exists
from app.dependencies import audit, client_ip, get_settings, require_csrf
from app.security import authenticate_user, create_token, token_hash, tokens_match
from app.web import render

router = APIRouter()


def _safe_next_path(next_path: str) -> str:
    """Only ever send people to a page on this site."""
    if next_path.startswith("/") and not next_path.startswith(("//", "/\\")):
        return next_path
    return "/"


def _login_page(
    request: Request,
    *,
    next_path: str,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    settings = get_settings(request)
    # Keep the token this browser already has. Replacing it would break a sign-in form
    # that is open in another tab.
    login_token = request.cookies.get(settings.login_csrf_cookie_name) or create_token()
    response = render(
        request,
        "login.html",
        status_code=status_code,
        page_title="Sign in",
        login_csrf_token=login_token,
        next_path=_safe_next_path(next_path),
        error=error,
        needs_first_admin=not user_exists(settings.database_path),
    )
    response.set_cookie(
        settings.login_csrf_cookie_name,
        login_token,
        secure=settings.secure_cookies,
        httponly=True,
        samesite="strict",
        path="/login",
    )
    return response


@router.get("/login")
def login_page(request: Request, next: str = "/") -> Response:
    if request.state.authenticated_session:
        return RedirectResponse(url="/", status_code=303)
    return _login_page(request, next_path=next)


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    login_csrf_token: str = Form(...),
    next_path: str = Form("/"),
) -> Response:
    settings = get_settings(request)
    if not tokens_match(request.cookies.get(settings.login_csrf_cookie_name), login_csrf_token):
        return _login_page(
            request,
            next_path=next_path,
            error="Your sign-in form expired. Please try again.",
            status_code=400,
        )

    user = authenticate_user(
        settings,
        username=username,
        password=password,
        client_ip=client_ip(request),
    )
    if user is None:
        return _login_page(
            request,
            next_path=next_path,
            error="Sign-in failed. Check your username and password, then try again.",
            status_code=401,
        )

    session_token = create_token()
    create_session(
        settings.database_path,
        token_hash=token_hash(session_token),
        csrf_token=create_token(),
        user_id=user.id,
        lifetime_minutes=settings.session_lifetime_minutes,
    )
    response = RedirectResponse(url=_safe_next_path(next_path), status_code=303)
    response.set_cookie(
        settings.session_cookie_name,
        session_token,
        max_age=settings.session_lifetime_minutes * 60,
        secure=settings.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(settings.login_csrf_cookie_name, path="/login")
    return response


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    require_csrf(request, csrf_token)
    settings = get_settings(request)
    session_token = request.cookies[settings.session_cookie_name]
    delete_session(settings.database_path, token_hash=token_hash(session_token))
    audit(request, "logout", request.state.authenticated_session.user.username)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(settings.session_cookie_name)
    return response
