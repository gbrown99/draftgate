"""Changing your own password."""

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.database import change_password
from app.dependencies import audit, get_settings, require_csrf, require_session
from app.security import hash_password, password_errors, token_hash, verify_password
from app.web import render

router = APIRouter(prefix="/account")


def _password_page(
    request: Request,
    *,
    errors: list[str],
    changed: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "account_password.html",
        status_code=status_code,
        page_title="Change password",
        minimum_password_length=get_settings(request).minimum_password_length,
        errors=errors,
        changed=changed,
    )


@router.get("/password")
def password_page(request: Request, changed: bool = False) -> HTMLResponse:
    return _password_page(request, errors=[], changed=changed)


@router.post("/password")
def update_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    password_confirmation: str = Form(...),
    csrf_token: str = Form(...),
) -> Response:
    require_csrf(request, csrf_token)
    settings = get_settings(request)
    user = require_session(request).user

    if not verify_password(current_password, user.password_hash):
        errors = ["Your current password is not right."]
    else:
        errors = password_errors(new_password, settings)
        if new_password != password_confirmation:
            errors.append("The password confirmation does not match.")
    if errors:
        return _password_page(request, errors=errors, status_code=400)

    change_password(
        settings.database_path,
        user.id,
        password_hash=hash_password(new_password),
        keep_token_hash=token_hash(request.cookies[settings.session_cookie_name]),
    )
    audit(request, "password_changed", user.username)
    return RedirectResponse(url="/account/password?changed=true", status_code=303)
