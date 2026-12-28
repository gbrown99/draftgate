"""The whole workflow, from upload to patch, through the pages a person would use."""

import dataclasses
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import list_audit_events
from app.main import app
from app.planning_store import (
    JobStateError,
    create_planning_job,
    get_planning_job,
    recover_interrupted_jobs,
    update_planning_job,
)
from app.services.job_runner import job_directory
from app.services.planning_workflow import (
    FinalReview,
    WorkflowInputError,
    generate_final_review,
    parse_validation_report,
)
from tests.helpers import (
    another_browser,
    form_token,
    repository_zip,
    sign_in,
    sign_in_admin,
    submit,
)

REPOSITORY = {
    "README.md": "# Greeter\nA small web service.",
    "app/greeting.py": "def greet(name: str) -> str:\n    return f'Hello {name}'\n",
}
PATCH = """diff --git a/app/greeting.py b/app/greeting.py
--- a/app/greeting.py
+++ b/app/greeting.py
@@ -1,2 +1,2 @@
 def greet(name: str) -> str:
-    return f'Hello {name}'
+    return f'Hello, {name}!'
"""
LONG_PATCH = PATCH.replace("+1,2 @@", "+1,2002 @@") + "+# padding\n" * 2_000


def _analysis(*references: str) -> str:
    return json.dumps(
        {
            "summary": "The greeting lives in one function.",
            "affected_files": [
                {
                    "path": "app/greeting.py",
                    "reason": "Builds the greeting",
                    "references": list(references) or ["app/greeting.py:2"],
                }
            ],
            "important_symbols": [],
            "architectural_constraints": ["Keep the function name."],
            "risks": [],
            "tests": ["Check the punctuation."],
            "questions": [],
        }
    )


def _report(exit_code: int = 0, isolated: bool = True) -> str:
    return json.dumps(
        {
            "passed": exit_code == 0,
            "isolated_runner": isolated,
            "commands": [{"command": "pytest -q", "exit_code": exit_code, "summary": "5 tests"}],
        }
    )


ANSWER = {"reason": "Greets people more warmly.", "purpose": "requested"}
ALL_ANSWERS = {str(number): ANSWER for number in range(1, 200)}
FINDING = {
    "severity": "high",
    "file": "app/greeting.py",
    "evidence": "The name is not escaped.",
    "recommendation": "Escape it.",
}


def _review(decision: str = "approve", **fields: object) -> str:
    review = {
        "changes": {"1": ANSWER},
        "findings": [FINDING] if decision == "block" else [],
        "required_actions": ["Escape the name."] if decision == "block" else [],
        "summary": f"Decision: {decision}.",
        "decision": decision,
    }
    return json.dumps(review | fields)


def _review_directly(settings: Settings, repository: Path, patch: str) -> FinalReview:
    return generate_final_review(
        settings,
        repository_root=repository,
        issue_text="Greet people politely.",
        revised_plan="Say hello.",
        patch_text=patch,
        validation_report=parse_validation_report(_report()),
    )


def _numbers_asked_for(request: dict) -> list[int]:
    return [int(number) for number in request["format"]["properties"]["changes"]["required"]]


def _start_job(client: TestClient, files: dict[str, str] | None = None, **fields: str) -> str:
    token = form_token(client.get("/planning").text)
    response = client.post(
        "/planning/jobs",
        data={"issue": "Greet people politely.", "csrf_token": token, **fields},
        files={"repository": ("greeter.zip", repository_zip(files or REPOSITORY))},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response.headers["location"]


def _post(client: TestClient, job: str, step: str, **fields: str):
    return submit(client, f"{job}/{step}", job, **fields)


def _job(settings: Settings, job: str):
    return get_planning_job(settings.database_path, job.rsplit("/", 1)[-1])


@pytest.fixture
def connected(client: TestClient, settings: Settings, model_server) -> Settings:
    """Settings with a coding model connected."""
    app.state.settings = dataclasses.replace(
        settings, coder_base_url=model_server.url, coder_token="shared-token"
    )
    return app.state.settings


@pytest.fixture
def approved_job(client: TestClient, connected: Settings, model_server) -> str:
    sign_in(client)
    model_server.replies += ["First plan", _analysis(), "Revised plan"]
    job = _start_job(client)
    response = _post(client, job, "approval", action="approve", confirmed="yes")
    assert response.status_code == 303
    return job


def test_a_job_runs_from_upload_to_patch(
    client: TestClient, connected: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies += ["First plan", _analysis(), "Revised plan"]

    job = _start_job(client, constraints="Keep the function name.")

    page = client.get(job).text
    for text in ("First plan", "The greeting lives in one function.", "Revised plan"):
        assert text in page
    assert "Every reference checked" in page
    assert "Approve this plan?" in page
    planner_first, coder, planner_revised = model_server.requests
    assert "Greet people politely." in planner_first["prompt"]
    assert "     2:     return f'Hello {name}'" in planner_first["prompt"]
    assert coder["model"] == "coder:test"
    assert coder["format"]["title"] == "CoderAnalysis"
    assert "The greeting lives in one function." in planner_revised["prompt"]
    assert model_server.tokens == [None, "Bearer shared-token", None]

    early = client.get(f"{job}/patch")
    assert early.status_code == 409
    unconfirmed = _post(client, job, "approval", action="approve")
    assert "Tick the box to confirm you read the plan." in unconfirmed.text
    _post(client, job, "approval", action="approve", confirmed="yes")

    model_server.replies.append(_review())
    _post(client, job, "implementation", patch_text=PATCH, validation_json=_report())

    page = client.get(job).text
    assert "Your patch is ready" in page
    assert "+    return f'Hello, {name}!'" in model_server.prompt(-1)
    assert "-    2:     return f'Hello {name}'" in model_server.prompt(-1)
    download = client.get(f"{job}/patch")
    assert download.text == PATCH
    assert 'filename="greeter-' in download.headers["content-disposition"]


def test_without_a_coding_model_the_analysis_is_pasted_in(
    client: TestClient, settings: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies.append("First plan")
    job = _start_job(client)
    page = client.get(job).text
    assert "No coding model is connected, so this step is yours." in page

    prompt = client.get(f"{job}/coder-prompt")
    assert "attachment" in prompt.headers["content-disposition"]
    assert "Greet people politely." in prompt.text

    invalid = _post(client, job, "coder-analysis", analysis_json='{"summary": "Only this"}')
    assert invalid.status_code == 400
    assert "The code analysis has a problem at affected_files" in invalid.text

    model_server.replies.append("Revised plan")
    _post(client, job, "coder-analysis", analysis_json=_analysis())
    assert _job(settings, job).status == "awaiting_approval"


def test_made_up_references_are_pointed_out(
    client: TestClient, connected: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies += [
        "First plan",
        _analysis("app/greeting.py:2", "app/greeting.py:88", "app/helpers.py:1"),
        "Revised plan",
    ]

    page = client.get(_start_job(client)).text

    assert "2 references not found" in page
    assert "<code>app/greeting.py:88</code>" in page
    told_the_planner = model_server.prompt(-1)
    assert "- app/greeting.py:88\n- app/helpers.py:1" in told_the_planner


def test_the_planner_can_be_retried(client: TestClient, settings: Settings, model_server) -> None:
    sign_in(client)
    job = _start_job(client)
    page = client.get(job).text
    assert "The planning model (planner:test) didn&#39;t answer." in page
    assert "Your repository and progress are saved." in page

    model_server.replies.append("First plan")
    _post(client, job, "retry")

    assert _job(settings, job).status == "awaiting_coder_analysis"
    assert _post(client, job, "retry").status_code == 409


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (503, "didn&#39;t answer. The model server answered with HTTP 503."),
        ("I could not do that.", "The code analysis did not contain a JSON object."),
        ('{"summary": ""}', "The code analysis has a problem at summary"),
    ],
)
def test_the_coding_model_can_fail(
    client: TestClient, connected: Settings, model_server, reply: str | int, message: str
) -> None:
    sign_in(client)
    model_server.replies += ["First plan", reply]
    job = _start_job(client)
    page = client.get(job).text
    assert message in page
    assert "You can also do this step by hand." in page

    model_server.replies += [f"Here you go:\n```json\n{_analysis()}\n```", "Revised plan"]
    _post(client, job, "retry")

    assert _job(connected, job).status == "awaiting_approval"


def test_answers_that_hit_the_length_limit(
    client: TestClient, connected: Settings, model_server
) -> None:
    """A model's thinking can use up the whole reply, so the answer may be short or missing."""
    sign_in(client)
    model_server.replies.append({"response": "", "done_reason": "length"})
    job = _start_job(client)
    assert "reached its length limit before it wrote anything" in client.get(job).text

    model_server.replies += ["First plan", {"response": _analysis()[:40], "done_reason": "length"}]
    _post(client, job, "retry")
    assert "so the code analysis has no end." in client.get(job).text

    model_server.replies += [_analysis(), {"response": "1. Change", "done_reason": "length"}]
    _post(client, job, "retry")
    assert "the end of this plan is missing" in client.get(job).text
    assert _job(connected, job).status == "awaiting_approval"


def test_a_plan_can_be_sent_back(client: TestClient, connected: Settings, model_server) -> None:
    sign_in(client)
    model_server.replies += ["First plan", _analysis(), "Revised plan"]
    job = _start_job(client)

    empty = _post(client, job, "approval", action="request_changes")
    assert "Describe what the planner should change." in empty.text
    model_server.replies.append("A better plan")
    _post(client, job, "approval", action="request_changes", note="Add a test for empty names.")

    assert "Add a test for empty names." in model_server.prompt(-1)
    assert _job(connected, job).revised_plan == "A better plan"
    assert _job(connected, job).status == "awaiting_approval"


@pytest.mark.parametrize(
    ("patch", "report", "message"),
    [
        (PATCH, _report(exit_code=1), "Every test has to pass in an isolated runner"),
        (PATCH, _report(isolated=False), "Every test has to pass in an isolated runner"),
        (PATCH + "+KEY = 'ghp_" + "x1" * 18 + "'\n", _report(), "credential or private key"),
        (PATCH.replace("b/app", "b/../app"), _report(), "unsafe path"),
        ("Not a patch", _report(), "not a Git unified diff"),
        (PATCH.split("@@")[0], _report(), "doesn&#39;t change anything"),
        (PATCH + "+one more\n", _report(), "The patch is damaged."),
    ],
)
def test_bad_patches_never_reach_the_reviewer(
    client: TestClient,
    connected: Settings,
    approved_job: str,
    model_server,
    patch: str,
    report: str,
    message: str,
) -> None:
    requests_before = len(model_server.requests)

    _post(client, approved_job, "implementation", patch_text=patch, validation_json=report)

    assert _job(connected, approved_job).status == "validation_failed"
    assert message in client.get(approved_job).text
    assert client.get(f"{approved_job}/patch").status_code == 409
    assert len(model_server.requests) == requests_before


def test_patch_forms_with_missing_parts_explain_themselves(
    client: TestClient, connected: Settings, approved_job: str
) -> None:
    no_patch = _post(client, approved_job, "implementation", validation_json=_report())
    no_report = _post(client, approved_job, "implementation", patch_text=PATCH)
    huge = _post(
        client,
        approved_job,
        "implementation",
        patch_text="x" * (connected.planning_patch_max_bytes + 1),
        validation_json=_report(),
    )

    assert "Upload or paste the Git patch." in no_patch.text
    assert "The test report has a problem" in no_report.text
    assert "The patch is larger than 512 KiB." in huge.text
    assert _job(connected, approved_job).status == "approved"


def test_a_patch_file_can_be_uploaded(
    client: TestClient, connected: Settings, approved_job: str, model_server
) -> None:
    model_server.replies.append(_review())
    token = form_token(client.get(approved_job).text)

    client.post(
        f"{approved_job}/implementation",
        data={"validation_json": _report(), "csrf_token": token},
        files={"patch_file": ("change.patch", PATCH.encode())},
    )

    assert client.get(f"{approved_job}/patch").text == PATCH


def test_the_reviewer_can_block_a_patch(
    client: TestClient, connected: Settings, approved_job: str, model_server
) -> None:
    model_server.replies.append(_review("block"))
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())
    page = client.get(approved_job).text
    assert "The name is not escaped." in page
    assert "<li>Escape the name.</li>" in page
    assert "Greets people more warmly." in page
    assert client.get(f"{approved_job}/patch").status_code == 409

    model_server.replies.append(_review())
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())
    assert _job(connected, approved_job).status == "complete"


@pytest.mark.parametrize(
    ("problem", "label", "action"),
    [
        ({"changes": {"1": ANSWER | {"purpose": "unrelated"}}}, "Unrelated", "Take out change 1."),
        ({"changes": {}}, "No answer", "The reviewer skipped change 1."),
        ({"findings": [FINDING]}, "The name is not escaped.", "<li>Escape it.</li>"),
    ],
)
def test_an_approval_that_contradicts_itself_does_not_count(
    client: TestClient,
    connected: Settings,
    approved_job: str,
    model_server,
    problem: dict,
    label: str,
    action: str,
) -> None:
    model_server.replies.append(_review("approve", **problem))
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())

    assert _job(connected, approved_job).status == "review_blocked"
    page = client.get(approved_job).text
    assert label in page
    assert action in page
    assert client.get(f"{approved_job}/patch").status_code == 409


def test_a_person_can_keep_a_change_that_nobody_asked_for(
    client: TestClient, connected: Settings, approved_job: str, model_server
) -> None:
    model_server.replies.append(_review(changes={"1": ANSWER | {"purpose": "unrelated"}}))
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())

    assert "I read the changes marked Unrelated." in client.get(approved_job).text
    assert "Tick the box" in _post(client, approved_job, "extras").text
    assert _job(connected, approved_job).status == "review_blocked"

    _post(client, approved_job, "extras", confirmed="yes")
    page = client.get(approved_job).text
    assert "reader read the changes marked Unrelated and kept them." in page
    assert "What has to be fixed" not in page
    assert client.get(f"{approved_job}/patch").status_code == 200
    assert list_audit_events(connected.database_path)[0].event_type == "unrelated_changes_kept"


def test_serious_problems_cannot_be_kept(
    client: TestClient, connected: Settings, approved_job: str, model_server
) -> None:
    changes = {"1": ANSWER | {"purpose": "unrelated"}}
    model_server.replies.append(_review("block", changes=changes))
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())

    assert "I read the changes" not in client.get(approved_job).text
    assert _post(client, approved_job, "extras", confirmed="yes").status_code == 409
    assert _job(connected, approved_job).status == "review_blocked"


@pytest.mark.parametrize("reply", [500, "No JSON here"])
def test_an_unreadable_review_keeps_the_patch_on_hold(
    client: TestClient, connected: Settings, approved_job: str, model_server, reply: str | int
) -> None:
    model_server.replies.append(reply)
    _post(client, approved_job, "implementation", patch_text=PATCH, validation_json=_report())
    assert _job(connected, approved_job).status == "review_unavailable"
    assert client.get(f"{approved_job}/patch").status_code == 409

    model_server.replies.append(_review())
    _post(client, approved_job, "retry")
    assert _job(connected, approved_job).status == "complete"


def test_a_long_patch_is_reviewed_in_parts(
    client: TestClient, connected: Settings, approved_job: str, model_server
) -> None:
    model_server.replies += [_review(changes=ALL_ANSWERS)] * 3

    _post(client, approved_job, "implementation", patch_text=LONG_PATCH, validation_json=_report())

    parts = [model_server.prompt(index) for index in (-3, -2, -1)]
    assert "Your share is changes 26 to 50." in parts[1]
    assert _numbers_asked_for(model_server.requests[-2]) == list(range(26, 51))
    # All of it is in one file, so every reviewer sees the rest too.
    assert [part.count("+# padding") for part in parts] == [2_000] * 3
    reason = "app/greeting.py: Greets people more warmly."
    assert [part.count(reason) for part in parts] == [0, 25, 50]
    assert _job(connected, approved_job).status == "complete"


def test_reviewers_see_less_of_a_patch_that_is_too_long(
    connected: Settings, model_server, tmp_path: Path
) -> None:
    model_server.replies += [_review(changes=ALL_ANSWERS)] * 3

    review = _review_directly(
        dataclasses.replace(connected, ollama_context_tokens=32_768), tmp_path, LONG_PATCH
    )

    parts = [model_server.prompt(index) for index in (-3, -2, -1)]
    assert sum(part.count("+# padding") for part in parts) == 2_000
    assert review.approved


def test_a_part_is_split_again_if_the_answer_is_cut_off(
    connected: Settings, model_server, tmp_path: Path
) -> None:
    cut_off = {"response": '{"changes": {', "done_reason": "length"}
    second_file = PATCH.replace("greeting.py", "farewell.py")
    model_server.replies += [cut_off, *[_review(changes=ALL_ANSWERS)] * 2]

    review = _review_directly(connected, tmp_path, PATCH + second_file)

    assert [_numbers_asked_for(request) for request in model_server.requests] == [[1, 2], [1], [2]]
    assert [change.file for change in review.changes] == ["app/greeting.py", "app/farewell.py"]
    assert review.summary.startswith("Reviewed in 2 parts.")

    model_server.replies += [cut_off]
    with pytest.raises(WorkflowInputError, match="reached its length limit"):
        _review_directly(connected, tmp_path, PATCH)


def test_the_reviewer_has_to_answer_for_every_change(
    client: TestClient, approved_job: str, model_server
) -> None:
    second_file = PATCH.replace("greeting.py", "farewell.py")
    extra = {"reason": "Says goodbye the same way.", "purpose": "goes with change 1"}
    model_server.replies.append(_review(changes={"1": ANSWER, "2": extra}))

    _post(
        client,
        approved_job,
        "implementation",
        patch_text=PATCH + second_file,
        validation_json=_report(),
    )

    request = model_server.requests[-1]
    assert _numbers_asked_for(request) == [1, 2]
    assert request["format"]["$defs"]["JudgedChange"]["properties"]["purpose"]["enum"] == [
        "requested",
        "goes with change 1",
        "goes with change 2",
        "unrelated",
    ]
    assert "[change 2]\n-    return f'Hello {name}'" in request["prompt"]
    assert "<span>Goes with change 1</span>" in client.get(approved_job).text


@pytest.mark.parametrize(
    ("purposes", "approved"),
    [
        (["requested", "goes with change 1", "goes with change 2"], True),
        (["goes with change 3", "goes with change 1", "requested"], True),
        (["requested", "goes with change 2", "requested"], False),
        (["requested", "goes with change 3", "goes with change 2"], False),
        (["requested", "goes with change 3", "unrelated"], False),
    ],
)
def test_an_extra_change_has_to_lead_to_a_requested_one(
    connected: Settings, model_server, tmp_path: Path, purposes: list[str], approved: bool
) -> None:
    patch = "".join(PATCH.replace("greeting.py", name) for name in ("a.py", "b.py", "c.py"))
    answers = {
        str(number): ANSWER | {"purpose": purpose} for number, purpose in enumerate(purposes, 1)
    }
    model_server.replies.append(_review(changes=answers))

    review = _review_directly(connected, tmp_path, patch)

    assert review.approved == approved
    assert ("unrelated" in [change.purpose for change in review.changes]) != approved


def test_a_refused_upload_leaves_nothing_behind(client: TestClient, settings: Settings) -> None:
    sign_in(client)

    job = _start_job(client, {"README.md": "# Hi", ".env": "TOKEN=abc"})

    assert "Potential credentials or private keys were detected" in client.get(job).text
    assert _job(settings, job).status == "failed"
    assert not job_directory(settings, _job(settings, job).id).exists()


def test_a_bad_upload_form_keeps_what_was_typed(client: TestClient) -> None:
    sign_in(client)
    token = form_token(client.get("/planning").text)

    response = client.post(
        "/planning/jobs",
        data={"issue": "Greet people politely.", "csrf_token": token},
        files={"repository": ("notes.txt", b"hello")},
    )

    assert response.status_code == 400
    assert "Upload the repository as a ZIP file." in response.text
    assert "Greet people politely.</textarea>" in response.text


def test_people_only_see_their_own_jobs(
    client: TestClient, settings: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies.append("First plan")
    job = _start_job(client)
    stranger, admin = another_browser(), another_browser()
    sign_in(stranger, "other")
    sign_in_admin(admin)

    for path in (job, f"{job}/status", f"{job}/coder-prompt", f"{job}/patch"):
        assert stranger.get(path).status_code == 404
    assert submit(stranger, f"{job}/delete", "/planning").status_code == 404
    assert "Greet people politely." not in stranger.get("/planning").text
    assert "Greet people politely." in admin.get("/planning").text
    assert admin.get(job).status_code == 200


def test_deleting_a_job_deletes_the_repository(
    client: TestClient, settings: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies.append("First plan")
    job = _start_job(client)
    directory = job_directory(settings, _job(settings, job).id)
    assert (directory / "repository" / "README.md").is_file()

    _post(client, job, "delete")

    assert not directory.exists()
    assert client.get(job).status_code == 404


def test_a_job_cannot_be_deleted_while_a_model_is_working(
    client: TestClient, settings: Settings, model_server
) -> None:
    sign_in(client)
    model_server.replies.append("First plan")
    job = _start_job(client)
    update_planning_job(settings.database_path, _job(settings, job).id, status="refining")

    assert submit(client, f"{job}/delete", "/planning").status_code == 409


def test_jobs_interrupted_by_a_restart_can_continue(settings: Settings, client: TestClient) -> None:
    after = {}
    for status in ("intake", "planning", "analyzing", "refining", "reviewing", "approved"):
        job = create_planning_job(
            settings.database_path,
            user_id=1,
            repository_filename="a.zip",
            issue_text=status,
            constraints_text="",
        )
        update_planning_job(settings.database_path, job.id, status=status)
        after[status] = job.id

    assert recover_interrupted_jobs(settings.database_path) == 5

    states = {
        before: get_planning_job(settings.database_path, job_id).status
        for before, job_id in after.items()
    }
    assert states == {
        "intake": "failed",
        "planning": "planning_unavailable",
        "analyzing": "awaiting_coder_analysis",
        "refining": "planning_unavailable",
        "reviewing": "review_unavailable",
        "approved": "approved",
    }


def test_a_double_click_cannot_start_a_step_twice(settings: Settings, client: TestClient) -> None:
    job = create_planning_job(
        settings.database_path,
        user_id=1,
        repository_filename="a.zip",
        issue_text="x",
        constraints_text="",
    )
    change = {"expected_status": "intake", "status": "planning"}
    update_planning_job(settings.database_path, job.id, **change)

    with pytest.raises(JobStateError):
        update_planning_job(settings.database_path, job.id, **change)
