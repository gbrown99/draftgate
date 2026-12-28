"""What the routes need to know about a request: the settings and who is asking."""

from fastapi import HTTPException, Request

from app.config import Settings
from app.database import AuthenticatedSession, record_audit_event
from app.security import tokens_match


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def require_session(request: Request) -> AuthenticatedSession:
    session = request.state.authenticated_session
    if session is None:
        raise HTTPException(status_code=401, detail="Sign in first.")
    return session


def require_admin(request: Request) -> AuthenticatedSession:
    session = require_session(request)
    if not session.user.is_admin:
        raise HTTPException(status_code=403, detail="Only administrators can open this page.")
    return session


def require_csrf(request: Request, submitted_token: str) -> None:
    if not tokens_match(require_session(request).csrf_token, submitted_token):
        raise HTTPException(
            status_code=403,
            detail="This form is out of date. Reload the page and try again.",
        )


def audit(request: Request, event_type: str, subject: str) -> None:
    """Record something the signed-in person did."""
    record_audit_event(
        get_settings(request).database_path,
        event_type=event_type,
        user_id=require_session(request).user.id,
        subject=subject,
        client_ip=client_ip(request),
    )
