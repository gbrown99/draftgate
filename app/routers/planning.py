"""Planning jobs: upload a repository, plan the change, approve it, check the patch.

A job only moves forward when its current step is done. The routes here check that
and start the next step; app/services/job_runner.py does the model work.
"""

import json
import logging
import re
import shutil
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from app.config import Settings
from app.dependencies import audit, get_settings, require_csrf, require_session
from app.formatting import format_bytes
from app.planning_store import (
    PlanningJob,
    create_planning_job,
    delete_planning_job,
    get_planning_job,
    list_planning_jobs,
    update_planning_job,
)
from app.services.job_runner import (
    coder_handoff,
    job_directory,
    run_coder_analysis,
    run_final_review,
    run_initial_planning,
    run_plan_revision,
    save_coder_analysis,
    unverified_references,
)
from app.services.planning_workflow import (
    WorkflowInputError,
    coder_analysis_example,
    parse_coder_analysis,
    parse_validation_report,
    validation_report_example,
)
from app.services.repository_intake import (
    RepositoryIntakeError,
    prepare_repository,
    save_upload,
    validate_patch_text,
)
from app.web import render

router = APIRouter(prefix="/planning")
logger = logging.getLogger(__name__)

# States where a patch can be handed in. After a rejected patch, that means another one.
_PATCH_STATUSES = frozenset({"approved", "validation_failed", "review_blocked"})

_STEPS = (
    "Repository",
    "First plan",
    "Code analysis",
    "Revised plan",
    "Your approval",
    "Patch and tests",
    "Final review",
)
# How many of those steps are finished in each state.
_STEPS_DONE = {
    "intake": 0,
    "failed": 0,
    "planning": 1,
    "planning_unavailable": 1,
    "analyzing": 2,
    "awaiting_coder_analysis": 2,
    "refining": 3,
    "awaiting_approval": 4,
    "approved": 5,
    "validation_failed": 5,
    "review_blocked": 5,
    "reviewing": 6,
    "review_unavailable": 6,
    "complete": 7,
}


def _find_job(request: Request, job_id: str) -> PlanningJob:
    """The job, if this person started it or is an administrator."""
    job = get_planning_job(get_settings(request).database_path, job_id)
    user = require_session(request).user
    if job is None or (job.user_id != user.id and not user.is_admin):
        raise HTTPException(status_code=404, detail="That planning job doesn't exist.")
    return job


def _require_status(job: PlanningJob, *allowed: str) -> None:
    if job.status not in allowed:
        raise HTTPException(
            status_code=409,
            detail=f"This job isn't ready for that. It's at \"{job.status_label}\".",
        )


def _back_to(job: PlanningJob) -> RedirectResponse:
    return RedirectResponse(url=f"/planning/jobs/{job.id}", status_code=303)


def _workflow_steps(job: PlanningJob) -> list[dict[str, str]]:
    done = _STEPS_DONE[job.status]
    if job.status == "planning_unavailable" and job.coder_analysis_json:
        done = _STEPS_DONE["refining"]
    return [
        {
            "label": label,
            "state": "complete" if index < done else "current" if index == done else "pending",
        }
        for index, label in enumerate(_STEPS)
    ]


def _job_context(request: Request, job: PlanningJob) -> dict[str, object]:
    settings = get_settings(request)
    patch_path = job_directory(settings, job.id) / "implementation.patch"
    return {
        "job": job,
        "workflow_steps": _workflow_steps(job),
        "repository_size": format_bytes(job.extracted_bytes),
        "planner_model": settings.planner_model,
        "coder_model": settings.coder_model,
        "coder_connected": settings.coder_connected,
        "missing_references": unverified_references(settings, job.id),
        "coder_analysis_example": coder_analysis_example(),
        "validation_report_example": validation_report_example(),
        "patch_text": patch_path.read_bytes().decode("utf-8") if job.status == "complete" else None,
    }


def _job_page(
    request: Request,
    job: PlanningJob,
    *,
    form_error: str | None = None,
) -> HTMLResponse:
    return render(
        request,
        "planning_job.html",
        status_code=400 if form_error else 200,
        page_title=f"Planning job {job.id[:8]}",
        active_page="planning",
        form_error=form_error,
        **_job_context(request, job),
    )


def _planning_page(
    request: Request,
    *,
    form_error: str | None = None,
    issue: str = "",
    constraints: str = "",
) -> HTMLResponse:
    settings = get_settings(request)
    user = require_session(request).user
    return render(
        request,
        "planning.html",
        status_code=400 if form_error else 200,
        page_title="Planning jobs",
        active_page="planning",
        jobs=list_planning_jobs(
            settings.database_path,
            user_id=None if user.is_admin else user.id,
        ),
        planner_model=settings.planner_model,
        coder_model=settings.coder_model,
        coder_connected=settings.coder_connected,
        upload_limit=format_bytes(settings.planning_upload_max_bytes),
        issue_limit=settings.planning_issue_max_characters,
        form_error=form_error,
        issue=issue,
        constraints=constraints,
    )


@router.get("")
def planning_home(request: Request) -> HTMLResponse:
    return _planning_page(request)


@router.post("/jobs")
async def create_job(
    request: Request,
    background_tasks: BackgroundTasks,
    repository: UploadFile = File(...),
    issue: str = Form(""),
    constraints: str = Form(""),
    csrf_token: str = Form(...),
) -> Response:
    require_csrf(request, csrf_token)
    settings = get_settings(request)
    issue, constraints = issue.strip(), constraints.strip()
    filename = Path(repository.filename or "").name

    form_error = None
    if not filename.casefold().endswith(".zip"):
        form_error = "Upload the repository as a ZIP file."
    elif not issue:
        form_error = "Describe the issue or feature."
    elif max(len(issue), len(constraints)) > settings.planning_issue_max_characters:
        form_error = "The issue or the constraints are too long."
    if form_error:
        return _planning_page(request, form_error=form_error, issue=issue, constraints=constraints)

    job = create_planning_job(
        settings.database_path,
        user_id=require_session(request).user.id,
        repository_filename=filename,
        issue_text=issue,
        constraints_text=constraints,
    )
    try:
        await _unpack_upload(settings, job, repository)
    except Exception as error:  # noqa: BLE001 - the job must not be left half created
        if not isinstance(error, RepositoryIntakeError):
            logger.exception("Repository intake failed for job %s", job.id)
        shutil.rmtree(job_directory(settings, job.id), ignore_errors=True)
        update_planning_job(
            settings.database_path,
            job.id,
            status="failed",
            error_message=(
                str(error)
                if isinstance(error, RepositoryIntakeError)
                else "DraftGate could not safely prepare the repository."
            ),
        )
        return _back_to(job)

    audit(request, "planning_job_created", job.id)
    background_tasks.add_task(run_initial_planning, settings, job.id)
    return _back_to(job)


async def _unpack_upload(settings: Settings, job: PlanningJob, repository: UploadFile) -> None:
    directory = job_directory(settings, job.id)
    archive_path = directory / "repository.zip"
    await save_upload(
        repository,
        archive_path,
        maximum_bytes=settings.planning_upload_max_bytes,
    )
    # Unpacking and scanning can take seconds, so keep it off the event loop.
    snapshot = await run_in_threadpool(
        prepare_repository,
        archive_path,
        directory / "repository",
        archive_name=job.repository_filename,
        issue_text=job.issue_text,
        constraints_text=job.constraints_text,
        settings=settings,
    )
    archive_path.unlink()
    (directory / "repository-tree.txt").write_text(snapshot.tree, encoding="utf-8")
    (directory / "repository-context.md").write_text(snapshot.context, encoding="utf-8")
    update_planning_job(
        settings.database_path,
        job.id,
        status="planning",
        repository_sha256=snapshot.sha256,
        file_count=snapshot.file_count,
        extracted_bytes=snapshot.extracted_bytes,
        context_characters=snapshot.context_characters,
    )


@router.get("/jobs/{job_id}")
def job_page(request: Request, job_id: str) -> HTMLResponse:
    return _job_page(request, _find_job(request, job_id))


@router.get("/jobs/{job_id}/status")
def job_status(request: Request, job_id: str) -> HTMLResponse:
    """The changing part of the job page, which HTMX fetches while a model is working."""
    job = _find_job(request, job_id)
    return render(request, "partials/planning_job_status.html", **_job_context(request, job))


@router.get("/jobs/{job_id}/coder-prompt")
def download_coder_prompt(request: Request, job_id: str) -> Response:
    """The coding model's prompt, for running that step somewhere else by hand."""
    job = _find_job(request, job_id)
    _require_status(job, "awaiting_coder_analysis")
    return Response(
        coder_handoff(get_settings(request), job.id),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="coder-prompt-{job.id[:8]}.txt"'},
    )


@router.post("/jobs/{job_id}/retry")
def retry_step(
    request: Request,
    job_id: str,
    background_tasks: BackgroundTasks,
    csrf_token: str = Form(...),
) -> RedirectResponse:
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    settings = get_settings(request)
    if job.status == "planning_unavailable":
        has_analysis = job.coder_analysis_json is not None
        status, step = (
            ("refining", run_plan_revision) if has_analysis else ("planning", run_initial_planning)
        )
    elif job.status == "awaiting_coder_analysis" and settings.coder_connected:
        status, step = "analyzing", run_coder_analysis
    elif job.status == "review_unavailable":
        status, step = "reviewing", run_final_review
    else:
        raise HTTPException(status_code=409, detail="There's nothing to try again on this job.")

    update_planning_job(
        settings.database_path,
        job.id,
        expected_status=job.status,
        status=status,
        error_message=None,
    )
    background_tasks.add_task(step, settings, job.id)
    return _back_to(job)


@router.post("/jobs/{job_id}/coder-analysis")
def submit_coder_analysis(
    request: Request,
    job_id: str,
    background_tasks: BackgroundTasks,
    analysis_json: str = Form(""),
    csrf_token: str = Form(...),
) -> Response:
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    _require_status(job, "awaiting_coder_analysis")
    try:
        analysis = parse_coder_analysis(analysis_json)
    except WorkflowInputError as error:
        return _job_page(request, job, form_error=str(error))

    settings = get_settings(request)
    save_coder_analysis(settings, job.id, analysis, expected_status=job.status)
    background_tasks.add_task(run_plan_revision, settings, job.id)
    return _back_to(job)


@router.post("/jobs/{job_id}/approval")
def decide_plan(
    request: Request,
    job_id: str,
    background_tasks: BackgroundTasks,
    action: str = Form(...),
    note: str = Form(""),
    confirmed: str = Form(""),
    csrf_token: str = Form(...),
) -> Response:
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    _require_status(job, "awaiting_approval")
    settings = get_settings(request)
    note = note.strip()

    if action == "approve":
        if confirmed != "yes":
            return _job_page(request, job, form_error="Tick the box to confirm you read the plan.")
        status, event_type = "approved", "planning_job_approved"
    elif action == "request_changes":
        if not note:
            return _job_page(request, job, form_error="Describe what the planner should change.")
        status, event_type = "refining", "planning_job_changes_requested"
    else:
        raise HTTPException(status_code=400, detail="Choose to approve the plan or change it.")

    update_planning_job(
        settings.database_path,
        job.id,
        expected_status=job.status,
        status=status,
        approval_note=note,
        error_message=None,
    )
    audit(request, event_type, job.id)
    if status == "refining":
        background_tasks.add_task(run_plan_revision, settings, job.id)
    return _back_to(job)


@router.post("/jobs/{job_id}/implementation")
async def submit_implementation(
    request: Request,
    job_id: str,
    background_tasks: BackgroundTasks,
    patch_file: UploadFile | None = File(None),
    patch_text: str = Form(""),
    validation_json: str = Form(""),
    csrf_token: str = Form(...),
) -> Response:
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    _require_status(job, *_PATCH_STATUSES)
    settings = get_settings(request)
    try:
        report = parse_validation_report(validation_json)
        patch = await _read_patch(
            patch_file, patch_text, maximum_bytes=settings.planning_patch_max_bytes
        )
    except (WorkflowInputError, RepositoryIntakeError) as error:
        return _job_page(request, job, form_error=str(error))

    problems = validate_patch_text(patch)
    if not report.is_clean:
        problems.insert(0, "Every test has to pass in an isolated runner before the final review.")
    report_json = report.model_dump_json(indent=2)
    update_planning_job(
        settings.database_path,
        job.id,
        expected_status=job.status,
        status="validation_failed" if problems else "reviewing",
        validation_json=report_json,
        final_review_json=None,
        error_message=" ".join(problems) or None,
    )
    directory = job_directory(settings, job.id)
    (directory / "implementation.patch").write_bytes(patch.encode("utf-8"))
    (directory / "validation.json").write_text(report_json, encoding="utf-8")
    audit(request, "patch_rejected" if problems else "patch_submitted", job.id)
    if not problems:
        background_tasks.add_task(run_final_review, settings, job.id)
    return _back_to(job)


@router.post("/jobs/{job_id}/extras")
def keep_extras(
    request: Request,
    job_id: str,
    confirmed: str = Form(""),
    csrf_token: str = Form(...),
) -> Response:
    """Approve a patch that was only blocked for unrelated changes."""
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    _require_status(job, "review_blocked")
    review = job.final_review or {}
    if not review.get("only_extras"):
        raise HTTPException(status_code=409, detail="This patch has to be fixed first.")
    if confirmed != "yes":
        return _job_page(request, job, form_error="Tick the box to confirm you read the changes.")

    username = require_session(request).user.username
    update_planning_job(
        get_settings(request).database_path,
        job.id,
        expected_status=job.status,
        status="complete",
        final_review_json=json.dumps(review | {"extras_kept_by": username}),
        error_message=None,
    )
    audit(request, "unrelated_changes_kept", job.id)
    return _back_to(job)


async def _read_patch(upload: UploadFile | None, text: str, *, maximum_bytes: int) -> str:
    if upload and upload.filename:
        data = await upload.read(maximum_bytes + 1)
    else:
        data = text.encode("utf-8")
    if len(data) > maximum_bytes:
        raise RepositoryIntakeError(f"The patch is larger than {format_bytes(maximum_bytes)}.")
    if not data.strip():
        raise RepositoryIntakeError("Upload or paste the Git patch.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RepositoryIntakeError("The patch must be UTF-8 text.") from error


@router.get("/jobs/{job_id}/patch")
def download_patch(request: Request, job_id: str) -> FileResponse:
    job = _find_job(request, job_id)
    _require_status(job, "complete")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(job.repository_filename).stem).strip("-")
    return FileResponse(
        job_directory(get_settings(request), job.id) / "implementation.patch",
        media_type="text/x-diff; charset=utf-8",
        filename=f"{name or 'draftgate'}-{job.id[:8]}.patch",
    )


@router.post("/jobs/{job_id}/delete")
def delete_job(
    request: Request,
    job_id: str,
    csrf_token: str = Form(...),
) -> RedirectResponse:
    """Delete a job along with its copy of the repository."""
    require_csrf(request, csrf_token)
    job = _find_job(request, job_id)
    if job.is_active:
        raise HTTPException(status_code=409, detail="Wait for this step to finish, then delete it.")
    settings = get_settings(request)
    directory = job_directory(settings, job.id)
    if directory.exists():
        shutil.rmtree(directory)
    delete_planning_job(settings.database_path, job.id)
    audit(request, "planning_job_deleted", job.id)
    return RedirectResponse(url="/planning", status_code=303)
