"""Passwords, tokens and signing in."""

import hashlib
import hmac
import re
import secrets
import unicodedata

from pwdlib import PasswordHash

from app.config import Settings
from app.database import (
    User,
    clear_login_attempts,
    get_user_by_username,
    record_audit_event,
    reserve_login_attempt,
)

USERNAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,31}")
MAXIMUM_USERNAME_LENGTH = 32
MAXIMUM_PASSWORD_LENGTH = 128
PASSWORD_HASH = PasswordHash.recommended()
DUMMY_PASSWORD_HASH = PASSWORD_HASH.hash(secrets.token_urlsafe(32))
COMMON_PASSWORDS = {
    "123456789012345",
    "adminadminadmin",
    "letmeinletmeinletmein",
    "password123456",
    "passwordpassword",
    "draftgatedraftgate",
    "qwertyuiopasdfgh",
}


def normalize_password(password: str) -> str:
    return unicodedata.normalize("NFC", password)


def password_errors(password: str, settings: Settings) -> list[str]:
    normalized = normalize_password(password)
    errors: list[str] = []
    if len(normalized) < settings.minimum_password_length:
        errors.append(f"Use at least {settings.minimum_password_length} characters.")
    if len(normalized) > MAXIMUM_PASSWORD_LENGTH:
        errors.append(f"Use no more than {MAXIMUM_PASSWORD_LENGTH} characters.")
    if normalized.casefold() in COMMON_PASSWORDS:
        errors.append("Choose a less common password or passphrase.")
    return errors


def username_error(username: str) -> str | None:
    if not USERNAME_PATTERN.fullmatch(username.strip()):
        return "Use 3–32 characters: letters, numbers, periods, underscores, or hyphens."
    return None


def hash_password(password: str) -> str:
    return PASSWORD_HASH.hash(normalize_password(password))


def verify_password(password: str, password_hash: str) -> bool:
    return PASSWORD_HASH.verify(normalize_password(password), password_hash)


def create_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_match(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return False
    return hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8"))


def authenticate_user(
    settings: Settings,
    *,
    username: str,
    password: str,
    client_ip: str | None,
) -> User | None:
    """Return the account if the sign-in is good, and record the attempt either way."""
    user = get_user_by_username(settings.database_path, username)
    can_try = (
        user is not None
        and user.is_active
        and reserve_login_attempt(
            settings.database_path,
            user.id,
            max_attempts=settings.login_max_attempts,
            lock_minutes=settings.login_lock_minutes,
        )
    )
    # A password is checked every time, so the response time doesn't give away
    # whether an account exists, is locked or is turned off.
    password_is_valid = verify_password(
        password, user.password_hash if user else DUMMY_PASSWORD_HASH
    )
    succeeded = can_try and password_is_valid

    if succeeded:
        clear_login_attempts(settings.database_path, user.id)
        event_type = "login_succeeded"
    elif user is not None and user.is_active and not can_try:
        event_type = "login_blocked"
    else:
        event_type = "login_failed"
    record_audit_event(
        settings.database_path,
        event_type=event_type,
        user_id=user.id if user else None,
        # Anyone can type anything here, so don't let it fill the log.
        subject=user.username if user else username.strip()[:MAXIMUM_USERNAME_LENGTH],
        client_ip=client_ip,
    )
    return user if succeeded else None
