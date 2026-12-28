"""Administrator pages: the host, accounts, the audit log and settings."""

from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.database import (
    ROLE_USER,
    DuplicateUsernameError,
    active_session_count,
    active_user_count,
    create_user,
    get_user_by_id,
    list_audit_events,
    list_users,
    set_user_active,
)
from app.dependencies import audit, get_settings, require_admin, require_csrf
from app.security import hash_password, password_errors, username_error
from app.system_stats import collect_server_statistics
from app.web import render

router = APIRouter(prefix="/admin")


def _users_page(
    request: Request,
    *,
    notice: str | None = None,
    errors: list[str] | None = None,
    form_username: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    settings = get_settings(request)
    return render(
        request,
        "admin/users.html",
        status_code=status_code,
        page_title="Accounts",
        active_page="admin",
        users=list_users(settings.database_path),
        notice=notice,
        errors=errors or [],
        form_username=form_username,
        minimum_password_length=settings.minimum_password_length,
    )


@router.get("")
def admin_dashboard(request: Request) -> HTMLResponse:
    require_admin(request)
    database_path = get_settings(request).database_path
    return render(
        request,
        "admin/dashboard.html",
        page_title="Administration",
        active_page="admin",
        statistics=collect_server_statistics(database_path),
        user_count=active_user_count(database_path),
        session_count=active_session_count(database_path),
    )


@router.get("/statistics")
def host_statistics(request: Request) -> HTMLResponse:
    require_admin(request)
    return render(
        request,
        "admin/partials/host_resources.html",
        statistics=collect_server_statistics(get_settings(request).database_path),
    )


@router.get("/users")
def users_page(
    request: Request,
    created: str = "",
    disabled: str = "",
    enabled: str = "",
) -> HTMLResponse:
    require_admin(request)
    notice = None
    if created:
        notice = f"{created} can now sign in."
    elif disabled:
        notice = (
            f"{disabled} has been signed out and can't sign in again until you turn it back on."
        )
    elif enabled:
        notice = f"{enabled} can sign in again."
    return _users_page(request, notice=notice)


@router.post("/users")
def create_standard_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirmation: str = Form(...),
    csrf_token: str = Form(...),
) -> Response:
    session = require_admin(request)
    require_csrf(request, csrf_token)
    settings = get_settings(request)

    errors = password_errors(password, settings)
    username_problem = username_error(username)
    if username_problem:
        errors.append(username_problem)
    if password != password_confirmation:
        errors.append("The password confirmation does not match.")
    if not errors:
        try:
            user = create_user(
                settings.database_path,
                username=username,
                password_hash=hash_password(password),
                role=ROLE_USER,
                created_by=session.user.id,
            )
        except DuplicateUsernameError as error:
            errors.append(str(error))
    if errors:
        return _users_page(request, errors=errors, form_username=username, status_code=400)

    audit(request, "user_created", user.username)
    return RedirectResponse(url=f"/admin/users?created={quote(user.username)}", status_code=303)


@router.post("/users/{user_id}/active")
def change_user_access(
    request: Request,
    user_id: int,
    active: bool = Form(...),
    csrf_token: str = Form(...),
) -> RedirectResponse:
    session = require_admin(request)
    require_csrf(request, csrf_token)
    database_path = get_settings(request).database_path
    user = get_user_by_id(database_path, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="That account doesn't exist.")
    if user.id == session.user.id:
        raise HTTPException(status_code=400, detail="You can't turn off your own account.")

    set_user_active(database_path, user.id, is_active=active)
    audit(request, "user_enabled" if active else "user_disabled", user.username)
    outcome = "enabled" if active else "disabled"
    return RedirectResponse(url=f"/admin/users?{outcome}={quote(user.username)}", status_code=303)


@router.get("/audit")
def audit_page(request: Request) -> HTMLResponse:
    require_admin(request)
    return render(
        request,
        "admin/audit.html",
        page_title="Audit log",
        active_page="admin",
        events=list_audit_events(get_settings(request).database_path),
    )


@router.get("/configuration")
def configuration_page(request: Request) -> HTMLResponse:
    require_admin(request)
    return render(
        request,
        "admin/configuration.html",
        page_title="Configuration",
        active_page="admin",
        settings=get_settings(request),
    )
