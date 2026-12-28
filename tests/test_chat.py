import dataclasses

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app
from tests.helpers import form_token, sign_in, submit


def _ask(client: TestClient, prompt: str, model: str = "planner:test", **headers: str):
    token = form_token(client.get("/chat").text)
    return client.post(
        "/chat/generate",
        data={"model": model, "prompt": prompt, "csrf_token": token},
        headers=headers,
    )


def test_asking_a_model(client: TestClient, model_server) -> None:
    sign_in(client)
    model_server.replies.append("It starts in app/main.py.")

    response = _ask(client, "Where does it start?")

    assert response.status_code == 200
    assert "It starts in app/main.py." in response.text
    assert "1.5 seconds" in response.text
    assert model_server.requests[0]["model"] == "planner:test"
    assert model_server.requests[0]["prompt"] == "Where does it start?"


def test_htmx_gets_only_the_new_answer(client: TestClient, model_server) -> None:
    sign_in(client)
    model_server.replies.append("An answer")

    response = _ask(client, "A question", **{"HX-Request": "true"})

    assert response.headers["X-DraftGate-Generation"] == "success"
    assert "<!doctype html>" not in response.text
    assert "A question" in response.text
    assert "An answer" in response.text


def test_model_output_is_shown_as_text(client: TestClient, model_server) -> None:
    sign_in(client)
    model_server.replies.append("<script>alert('unsafe')</script>")

    response = _ask(client, "Return a script tag")

    assert "<script>alert(" not in response.text
    assert "&lt;script&gt;alert(" in response.text


def test_bad_prompts_never_reach_the_model(client: TestClient, model_server) -> None:
    sign_in(client)

    empty = _ask(client, "   ")
    too_long = _ask(client, "x" * 20_001)
    unknown_model = _ask(client, "Hello", model="something-else:latest")
    bad_token = client.post(
        "/chat/generate", data={"model": "planner:test", "prompt": "Hi", "csrf_token": "made-up"}
    )

    assert "Enter a prompt first." in empty.text
    assert "The prompt is too long." in too_long.text
    assert "Choose a model that is currently installed" in unknown_model.text
    assert [r.status_code for r in (empty, too_long, unknown_model)] == [400, 400, 400]
    assert bad_token.status_code == 403
    assert model_server.requests == []


def test_a_failed_answer_is_explained(client: TestClient, model_server) -> None:
    sign_in(client)
    model_server.replies.append(500)

    response = _ask(client, "Hello", **{"HX-Request": "true"})

    assert response.status_code == 200
    assert response.headers["X-DraftGate-Generation"] == "error"
    assert "Ollama couldn&#39;t answer." in response.text
    assert "something the user should not see" not in response.text


def test_the_page_still_opens_without_ollama(client: TestClient, settings: Settings) -> None:
    app.state.settings = dataclasses.replace(settings, ollama_base_url="http://127.0.0.1:9")
    sign_in(client)

    page = client.get("/chat")
    response = submit(client, "/chat/generate", "/chat", prompt="Hello")

    assert page.status_code == 200
    assert "Ollama unavailable" in page.text
    assert response.status_code == 503
    assert "Ollama isn&#39;t answering." in response.text


def test_no_models_installed(client: TestClient, model_server) -> None:
    model_server.models = []
    sign_in(client)

    assert "no models are installed" in client.get("/chat").text
