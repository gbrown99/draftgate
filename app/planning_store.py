"""Storage for planning jobs and the states they move through."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.database import connection, utc_now

STATUS_LABELS = {
    "intake": "Preparing repository",
    "planning": "Writing first plan",
    "planning_unavailable": "Planner unavailable",
    "analyzing": "Reading the code",
    "awaiting_coder_analysis": "Waiting for code analysis",
    "refining": "Revising plan",
    "awaiting_approval": "Waiting for your approval",
    "approved": "Approved",
    "validation_failed": "Patch rejected",
    "reviewing": "Reviewing patch",
    "review_unavailable": "Reviewer unavailable",
    "review_blocked": "Blocked by review",
    "complete": "Patch ready",
    "failed": "Failed",
}

# States where DraftGate is working, so the page keeps checking for changes.
ACTIVE_STATUSES = frozenset({"intake", "planning", "analyzing", "refining", "reviewing"})

# Where a job goes if DraftGate stops while it was in an active state. All but
# "failed" have a "Try again" button.
_AFTER_RESTART = {
    "intake": "failed",
    "planning": "planning_unavailable",
    "analyzing": "awaiting_coder_analysis",
    "refining": "planning_unavailable",
    "reviewing": "review_unavailable",
}

_UPDATABLE_FIELDS = frozenset(
    {
        "status",
        "repository_sha256",
        "file_count",
        "extracted_bytes",
        "context_characters",
        "initial_plan",
        "coder_analysis_json",
        "revised_plan",
        "approval_note",
        "validation_json",
        "final_review_json",
        "error_message",
    }
)


class JobStateError(RuntimeError):
    """The job moved on, or was deleted, before this change could be made."""


@dataclass(frozen=True)
class PlanningJob:
    id: str
    user_id: int
    status: str
    repository_filename: str
    repository_sha256: str | None
    issue_text: str
    constraints_text: str
    file_count: int
    extracted_bytes: int
    context_characters: int
    initial_plan: str | None
    coder_analysis_json: str | None
    revised_plan: str | None
    approval_note: str | None
    validation_json: str | None
    final_review_json: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def coder_analysis(self) -> dict[str, Any] | None:
        return _json_object(self.coder_analysis_json)

    @property
    def validation(self) -> dict[str, Any] | None:
        return _json_object(self.validation_json)

    @property
    def final_review(self) -> dict[str, Any] | None:
        return _json_object(self.final_review_json)


def _json_object(value: str | None) -> dict[str, Any] | None:
    return json.loads(value) if value else None


def _job_from_row(row: sqlite3.Row) -> PlanningJob:
    values = dict(row)
    values["created_at"] = datetime.fromisoformat(row["created_at"])
    values["updated_at"] = datetime.fromisoformat(row["updated_at"])
    return PlanningJob(**values)


def create_planning_job(
    database_path: Path,
    *,
    user_id: int,
    repository_filename: str,
    issue_text: str,
    constraints_text: str,
) -> PlanningJob:
    created_at = utc_now().isoformat()
    with connection(database_path) as database:
        row = database.execute(
            """
            INSERT INTO planning_jobs (
                id, user_id, status, repository_filename, issue_text,
                constraints_text, created_at, updated_at
            )
            VALUES (?, ?, 'intake', ?, ?, ?, ?, ?)
            RETURNING *
            """,
            (
                uuid4().hex,
                user_id,
                repository_filename,
                issue_text,
                constraints_text,
                created_at,
                created_at,
            ),
        ).fetchone()
    return _job_from_row(row)


def get_planning_job(database_path: Path, job_id: str) -> PlanningJob | None:
    with connection(database_path) as database:
        row = database.execute("SELECT * FROM planning_jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_from_row(row) if row else None


def list_planning_jobs(
    database_path: Path,
    *,
    user_id: int | None = None,
    limit: int = 20,
) -> list[PlanningJob]:
    """The newest jobs, either one person's or, with no user_id, everyone's."""
    with connection(database_path) as database:
        rows = database.execute(
            """
            SELECT * FROM planning_jobs
            WHERE :user_id IS NULL OR user_id = :user_id
            ORDER BY created_at DESC
            LIMIT :limit
            """,
            {"user_id": user_id, "limit": limit},
        ).fetchall()
    return [_job_from_row(row) for row in rows]


def update_planning_job(
    database_path: Path,
    job_id: str,
    *,
    expected_status: str | None = None,
    **fields: object,
) -> None:
    """Save changes to a job.

    With expected_status, the change only happens if the job is still in that state.
    That stops a double click from starting the same step twice.
    """
    unexpected = set(fields) - _UPDATABLE_FIELDS
    if unexpected:
        raise ValueError(f"Unsupported planning-job fields: {sorted(unexpected)}")

    fields["updated_at"] = utc_now().isoformat()
    assignments = ", ".join(f"{field} = ?" for field in fields)
    query = f"UPDATE planning_jobs SET {assignments} WHERE id = ?"  # noqa: S608 - names checked above
    parameters = [*fields.values(), job_id]
    if expected_status is not None:
        query += " AND status = ?"
        parameters.append(expected_status)
    with connection(database_path) as database:
        if database.execute(query, parameters).rowcount != 1:
            raise JobStateError(
                "This job has already moved on. Reload the page to see where it is."
            )


def delete_planning_job(database_path: Path, job_id: str) -> None:
    with connection(database_path) as database:
        database.execute("DELETE FROM planning_jobs WHERE id = ?", (job_id,))


def recover_interrupted_jobs(database_path: Path) -> int:
    """Free jobs that were being worked on when DraftGate last stopped.

    Model requests run inside the app, so nothing is left to finish them after a
    restart. Without this they would say "Writing first plan" forever.
    """
    recovered = 0
    with connection(database_path) as database:
        for status, next_status in _AFTER_RESTART.items():
            message = (
                "DraftGate stopped while it was preparing the repository. Upload the ZIP again."
                if next_status == "failed"
                else "DraftGate stopped during this step. Try again to pick up where it left off."
            )
            recovered += database.execute(
                """
                UPDATE planning_jobs
                SET status = ?, error_message = ?, updated_at = ?
                WHERE status = ?
                """,
                (next_status, message, utc_now().isoformat(), status),
            ).rowcount
    return recovered
