"""SQLite storage for accounts, sign-in sessions and the audit log."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROLE_ADMIN = "admin"
ROLE_USER = "user"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    normalized_username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    failed_login_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    created_at TEXT NOT NULL,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_normalized_username
ON users(normalized_username);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL,
    csrf_token TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_token_hash
ON sessions(token_hash);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id
ON sessions(user_id);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    subject TEXT,
    client_ip TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_created_at
ON audit_events(created_at);

CREATE TABLE IF NOT EXISTS planning_jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    repository_filename TEXT NOT NULL,
    repository_sha256 TEXT,
    issue_text TEXT NOT NULL,
    constraints_text TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    extracted_bytes INTEGER NOT NULL DEFAULT 0,
    context_characters INTEGER NOT NULL DEFAULT 0,
    initial_plan TEXT,
    coder_analysis_json TEXT,
    revised_plan TEXT,
    approval_note TEXT,
    validation_json TEXT,
    final_review_json TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_planning_jobs_user_created
ON planning_jobs(user_id, created_at DESC);

PRAGMA user_version = 2;
"""


class DuplicateUsernameError(ValueError):
    pass


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str
    role: str
    is_active: bool
    created_at: datetime

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN


@dataclass(frozen=True)
class AuthenticatedSession:
    user: User
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class AuditEvent:
    event_type: str
    username: str | None
    subject: str | None
    client_ip: str | None
    created_at: datetime

    @property
    def label(self) -> str:
        return self.event_type.replace("_", " ").capitalize()


def utc_now() -> datetime:
    return datetime.now(UTC)


def normalize_username(username: str) -> str:
    return username.strip().casefold()


def _user_from_row(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        password_hash=row["password_hash"],
        role=row["role"],
        is_active=bool(row["is_active"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


@contextmanager
def connection(database_path: Path) -> Iterator[sqlite3.Connection]:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(database_path, timeout=10)
    database.row_factory = sqlite3.Row
    database.execute("PRAGMA foreign_keys = ON")
    try:
        yield database
        database.commit()
    except Exception:
        database.rollback()
        raise
    finally:
        database.close()


def initialize_database(database_path: Path) -> None:
    with connection(database_path) as database:
        database.execute("PRAGMA journal_mode = WAL")
        database.executescript(SCHEMA)
        database.execute("PRAGMA optimize")


def create_user(
    database_path: Path,
    *,
    username: str,
    password_hash: str,
    role: str,
    created_by: int | None = None,
) -> User:
    try:
        with connection(database_path) as database:
            row = database.execute(
                """
                INSERT INTO users (
                    username, normalized_username, password_hash, role, created_at, created_by
                )
                VALUES (?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (
                    username.strip(),
                    normalize_username(username),
                    password_hash,
                    role,
                    utc_now().isoformat(),
                    created_by,
                ),
            ).fetchone()
    except sqlite3.IntegrityError as error:
        if "normalized_username" not in str(error):
            raise
        raise DuplicateUsernameError("That username already exists.") from error
    return _user_from_row(row)


def get_user_by_id(database_path: Path, user_id: int) -> User | None:
    with connection(database_path) as database:
        row = database.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_from_row(row) if row else None


def get_user_by_username(database_path: Path, username: str) -> User | None:
    with connection(database_path) as database:
        row = database.execute(
            "SELECT * FROM users WHERE normalized_username = ?",
            (normalize_username(username),),
        ).fetchone()
    return _user_from_row(row) if row else None


def list_users(database_path: Path) -> list[User]:
    with connection(database_path) as database:
        rows = database.execute(
            "SELECT * FROM users ORDER BY role ASC, normalized_username ASC"
        ).fetchall()
    return [_user_from_row(row) for row in rows]


def set_user_active(database_path: Path, user_id: int, *, is_active: bool) -> None:
    """Turn an account on or off. Turning it off signs the person out everywhere."""
    with connection(database_path) as database:
        database.execute(
            "UPDATE users SET is_active = ? WHERE id = ?",
            (int(is_active), user_id),
        )
        if not is_active:
            database.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def change_password(
    database_path: Path,
    user_id: int,
    *,
    password_hash: str,
    keep_token_hash: str,
) -> None:
    """Save a new password and end every session except the one that changed it."""
    with connection(database_path) as database:
        database.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (password_hash, user_id),
        )
        database.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user_id, keep_token_hash),
        )


def reserve_login_attempt(
    database_path: Path,
    user_id: int,
    *,
    max_attempts: int,
    lock_minutes: int,
) -> bool:
    """Count one sign-in attempt, or return False if the account is locked.

    This runs before the password is checked, and in a single transaction. Counting
    afterwards would let a burst of guesses sent at the same moment all get checked
    before any of them had been counted.
    """
    now = utc_now()
    with connection(database_path) as database:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT failed_login_count, locked_until FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if row["locked_until"] and datetime.fromisoformat(row["locked_until"]) > now:
            return False

        attempts = row["failed_login_count"] + 1
        locked_until = None
        if attempts >= max_attempts:
            attempts = 0
            locked_until = (now + timedelta(minutes=lock_minutes)).isoformat()
        database.execute(
            "UPDATE users SET failed_login_count = ?, locked_until = ? WHERE id = ?",
            (attempts, locked_until, user_id),
        )
    return True


def clear_login_attempts(database_path: Path, user_id: int) -> None:
    with connection(database_path) as database:
        database.execute(
            "UPDATE users SET failed_login_count = 0, locked_until = NULL WHERE id = ?",
            (user_id,),
        )


def create_session(
    database_path: Path,
    *,
    token_hash: str,
    csrf_token: str,
    user_id: int,
    lifetime_minutes: int,
) -> None:
    created_at = utc_now()
    expires_at = created_at + timedelta(minutes=lifetime_minutes)
    with connection(database_path) as database:
        database.execute("DELETE FROM sessions WHERE expires_at <= ?", (created_at.isoformat(),))
        database.execute(
            """
            INSERT INTO sessions (token_hash, csrf_token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token_hash, csrf_token, user_id, created_at.isoformat(), expires_at.isoformat()),
        )


def get_session(database_path: Path, *, token_hash: str) -> AuthenticatedSession | None:
    with connection(database_path) as database:
        row = database.execute(
            """
            SELECT
                users.*,
                sessions.csrf_token AS session_csrf_token,
                sessions.expires_at AS session_expires_at
            FROM sessions
            JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = ?
              AND sessions.expires_at > ?
              AND users.is_active = 1
            """,
            (token_hash, utc_now().isoformat()),
        ).fetchone()
    if row is None:
        return None
    return AuthenticatedSession(
        user=_user_from_row(row),
        csrf_token=row["session_csrf_token"],
        expires_at=datetime.fromisoformat(row["session_expires_at"]),
    )


def delete_session(database_path: Path, *, token_hash: str) -> None:
    with connection(database_path) as database:
        database.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def record_audit_event(
    database_path: Path,
    *,
    event_type: str,
    user_id: int | None,
    subject: str | None,
    client_ip: str | None,
) -> None:
    with connection(database_path) as database:
        database.execute(
            """
            INSERT INTO audit_events (user_id, event_type, subject, client_ip, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, event_type, subject, client_ip, utc_now().isoformat()),
        )


def list_audit_events(database_path: Path, *, limit: int = 200) -> list[AuditEvent]:
    with connection(database_path) as database:
        rows = database.execute(
            """
            SELECT audit_events.*, users.username
            FROM audit_events
            LEFT JOIN users ON users.id = audit_events.user_id
            ORDER BY audit_events.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [
        AuditEvent(
            event_type=row["event_type"],
            username=row["username"],
            subject=row["subject"],
            client_ip=row["client_ip"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )
        for row in rows
    ]


def active_user_count(database_path: Path) -> int:
    return _count(database_path, "SELECT COUNT(*) FROM users WHERE is_active = 1")


def admin_count(database_path: Path) -> int:
    return _count(database_path, "SELECT COUNT(*) FROM users WHERE role = ?", ROLE_ADMIN)


def user_exists(database_path: Path) -> bool:
    return _count(database_path, "SELECT COUNT(*) FROM users") > 0


def active_session_count(database_path: Path) -> int:
    return _count(
        database_path,
        "SELECT COUNT(*) FROM sessions WHERE expires_at > ?",
        utc_now().isoformat(),
    )


def _count(database_path: Path, query: str, *parameters: object) -> int:
    with connection(database_path) as database:
        return int(database.execute(query, parameters).fetchone()[0])
