"""Runs the model steps of a planning job in the background.

Each step loads the job, asks a model, and saves either the result or a message
saying what went wrong. A failed step leaves the job somewhere it can be retried.
"""

import json
import logging
from pathlib import Path
from threading import Lock

from app.config import Settings
from app.planning_store import PlanningJob, get_planning_job, update_planning_job
from app.services.evidence import missing_references
from app.services.ollama_service import OllamaError, PromptTooLongError
from app.services.planning_workflow import (
    CoderAnalysis,
    WorkflowInputError,
    coder_prompt,
    generate_coder_analysis,
    generate_final_review,
    generate_initial_plan,
    generate_revised_plan,
    parse_coder_analysis,
    parse_validation_report,
)

logger = logging.getLogger(__name__)

# One request at a time for each model, since two large prompts won't fit on one graphics
# card. A second job waits its turn here instead of getting a "busy" error.
_planner_lock = Lock()
_coder_lock = Lock()


def job_directory(settings: Settings, job_id: str) -> Path:
    return settings.resolved_planning_job_root / job_id


def repository_context(settings: Settings, job_id: str) -> str:
    return (job_directory(settings, job_id) / "repository-context.md").read_text(encoding="utf-8")


def coder_handoff(settings: Settings, job_id: str) -> str:
    """The full prompt for the coding model, for people who run that step by hand."""
    return coder_prompt(repository_context(settings, job_id))


def unverified_references(settings: Settings, job_id: str) -> list[str]:
    """References from the analysis that aren't in the repository."""
    path = job_directory(settings, job_id) / "missing-references.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def save_coder_analysis(
    settings: Settings,
    job_id: str,
    analysis: CoderAnalysis,
    *,
    expected_status: str,
) -> None:
    """Accept an analysis, check its references, and move the job on to the revised plan."""
    directory = job_directory(settings, job_id)
    analysis_json = analysis.model_dump_json(indent=2)
    missing = missing_references(directory / "repository", analysis)
    update_planning_job(
        settings.database_path,
        job_id,
        expected_status=expected_status,
        status="refining",
        coder_analysis_json=analysis_json,
        error_message=None,
    )
    (directory / "coder-analysis.json").write_text(analysis_json, encoding="utf-8")
    (directory / "missing-references.json").write_text(json.dumps(missing), encoding="utf-8")


def run_initial_planning(settings: Settings, job_id: str) -> None:
    job = get_planning_job(settings.database_path, job_id)
    if job is None:
        return
    try:
        with _planner_lock:
            plan = generate_initial_plan(settings, repository_context(settings, job_id))
        _save_artifact(settings, job_id, "initial-plan.md", plan)
    except Exception as error:  # noqa: BLE001 - a background step must always leave a result
        _planner_failed(settings, job, error)
        return
    update_planning_job(
        settings.database_path,
        job_id,
        status="analyzing" if settings.coder_connected else "awaiting_coder_analysis",
        initial_plan=plan,
        error_message=None,
    )
    if settings.coder_connected:
        run_coder_analysis(settings, job_id)


def run_coder_analysis(settings: Settings, job_id: str) -> None:
    """Ask the coding model for its analysis. If that fails, it can still be pasted in."""
    try:
        with _coder_lock:
            analysis = generate_coder_analysis(settings, repository_context(settings, job_id))
        save_coder_analysis(settings, job_id, analysis, expected_status="analyzing")
    except Exception as error:  # noqa: BLE001 - a background step must always leave a result
        if isinstance(error, PromptTooLongError | WorkflowInputError):
            message = str(error)
        elif isinstance(error, OllamaError):
            message = f"The coding model ({settings.coder_model}) didn't answer. {error}"
        else:
            logger.exception("Code analysis failed for job %s", job_id)
            message = "DraftGate could not get a code analysis."
        update_planning_job(
            settings.database_path,
            job_id,
            status="awaiting_coder_analysis",
            error_message=message,
        )
        return
    run_plan_revision(settings, job_id)


def run_plan_revision(settings: Settings, job_id: str) -> None:
    job = get_planning_job(settings.database_path, job_id)
    if job is None or not job.initial_plan or not job.coder_analysis_json:
        return
    try:
        with _planner_lock:
            plan = generate_revised_plan(
                settings,
                repository_context=repository_context(settings, job_id),
                initial_plan=job.initial_plan,
                coder_analysis=parse_coder_analysis(job.coder_analysis_json),
                missing_references=unverified_references(settings, job_id),
                human_feedback=job.approval_note or "",
            )
        _save_artifact(settings, job_id, "revised-plan.md", plan)
    except Exception as error:  # noqa: BLE001 - a background step must always leave a result
        _planner_failed(settings, job, error)
        return
    update_planning_job(
        settings.database_path,
        job_id,
        status="awaiting_approval",
        revised_plan=plan,
        error_message=None,
    )


def run_final_review(settings: Settings, job_id: str) -> None:
    job = get_planning_job(settings.database_path, job_id)
    if job is None or not job.revised_plan or not job.validation_json:
        return
    patch_path = job_directory(settings, job_id) / "implementation.patch"
    try:
        with _planner_lock:
            review = generate_final_review(
                settings,
                repository_root=job_directory(settings, job_id) / "repository",
                issue_text=job.issue_text,
                revised_plan=job.revised_plan,
                patch_text=patch_path.read_bytes().decode("utf-8"),
                validation_report=parse_validation_report(job.validation_json),
            )
        review_json = review.model_dump_json(indent=2)
        _save_artifact(settings, job_id, "final-review.json", review_json)
    except OllamaError as error:
        update_planning_job(
            settings.database_path,
            job_id,
            status="review_unavailable",
            error_message=f"The patch is on hold until it has been reviewed. {error}",
        )
        return
    except Exception as error:  # noqa: BLE001 - a background step must always leave a result
        if not isinstance(error, WorkflowInputError):
            logger.exception("Final review failed for job %s", job_id)
        update_planning_job(
            settings.database_path,
            job_id,
            status="review_unavailable",
            error_message="The reviewer's answer couldn't be read, so the patch is still on hold.",
        )
        return
    update_planning_job(
        settings.database_path,
        job_id,
        status="complete" if review.approved else "review_blocked",
        final_review_json=review_json,
        error_message=(
            None
            if review.approved
            else "This patch didn't pass the review. Fix what's listed below and hand it in again."
        ),
    )


def _planner_failed(settings: Settings, job: PlanningJob, error: Exception) -> None:
    if isinstance(error, PromptTooLongError | WorkflowInputError):
        message = str(error)
    elif isinstance(error, OllamaError):
        message = f"The planning model ({settings.planner_model}) didn't answer. {error}"
    else:
        logger.error("Planning failed for job %s", job.id, exc_info=error)
        message = "DraftGate could not write the plan."
    update_planning_job(
        settings.database_path,
        job.id,
        status="planning_unavailable",
        error_message=f"{message} Your repository and progress are saved.",
    )


def _save_artifact(settings: Settings, job_id: str, filename: str, text: str) -> None:
    (job_directory(settings, job_id) / filename).write_text(text, encoding="utf-8")
