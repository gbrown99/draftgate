import dataclasses

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app
from app.routers import pages
from tests.helpers import sign_in


def test_unknown_pages_get_a_page_not_json(client: TestClient) -> None:
    sign_in(client)

    response = client.get("/nothing-here")

    assert response.status_code == 404
    assert "<!doctype html>" in response.text
    assert "There&#39;s nothing at this address." in response.text


def test_scripts_get_json_errors(client: TestClient) -> None:
    sign_in(client)

    response = client.get("/nothing-here", headers={"Accept": "application/json"})

    assert response.status_code == 404
    assert response.json() == {"detail": "There's nothing at this address."}


def test_a_form_with_missing_parts_gets_a_page(client: TestClient) -> None:
    sign_in(client)

    page = client.post("/account/password", data={})
    script = client.post("/account/password", data={}, headers={"Accept": "*/*"})

    assert page.status_code == 422
    assert "The form was missing something." in page.text
    assert script.json()["detail"][0]["type"] == "missing"


def test_a_crash_gets_a_page_without_details(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(settings: Settings) -> None:
        raise RuntimeError("private detail")

    sign_in(client)
    monkeypatch.setattr(pages, "check_services", crash)
    browser = TestClient(app, headers={"Accept": "text/html"}, raise_server_exceptions=False)
    browser.cookies = client.cookies

    response = browser.get("/status")

    assert response.status_code == 500
    assert "DraftGate hit a problem." in response.text
    assert "private detail" not in response.text


def test_the_status_page_checks_the_models(
    client: TestClient, settings: Settings, model_server
) -> None:
    sign_in(client)

    ready = client.get("/status").text
    model_server.models = ["something-else:latest"]
    missing = client.get("/status").text
    app.state.settings = dataclasses.replace(settings, ollama_base_url="http://127.0.0.1:9")
    offline = client.get("/partials/readiness").text

    assert "planner:test is installed." in ready
    assert "By hand" in ready
    assert "Try: ollama pull planner:test" in missing
    assert "The model server could not be reached." in offline


def test_the_status_page_checks_a_connected_coding_model(
    client: TestClient, settings: Settings, model_server
) -> None:
    app.state.settings = dataclasses.replace(
        settings, coder_base_url=model_server.url, coder_token="shared-token"
    )
    sign_in(client)

    page = client.get("/status").text

    assert "coder:test is installed." in page
    assert model_server.tokens == [None, "Bearer shared-token"]
