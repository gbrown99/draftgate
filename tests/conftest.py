"""Fixtures: a fresh database for each test, and a stand-in for the model server."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import ROLE_ADMIN, ROLE_USER, create_user
from app.main import app
from app.security import hash_password
from tests.helpers import ADMIN_PASSWORD, USER_PASSWORD


class FakeModelServer:
    """Answers like Ollama. Queue replies with `replies.append(...)`.

    A string is returned as the model's text, and a number as an HTTP error. A
    dictionary replaces fields of the answer.
    """

    def __init__(self) -> None:
        self.models = ["planner:test", "coder:test"]
        self.replies: list[str | int | dict] = []
        self.requests: list[dict] = []
        self.tokens: list[str | None] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                fake.tokens.append(self.headers.get("Authorization"))
                self.answer(200, {"models": [{"name": name} for name in fake.models]})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                fake.tokens.append(self.headers.get("Authorization"))
                reply = fake.replies.pop(0) if fake.replies else 500
                if isinstance(reply, int):
                    self.answer(reply, {"error": "something the user should not see"})
                    return
                fields = reply if isinstance(reply, dict) else {"response": reply}
                self.answer(
                    200,
                    {
                        "model": body["model"],
                        "prompt_eval_count": 12,
                        "eval_count": 8,
                        "total_duration": 1_500_000_000,
                        "done_reason": "stop",
                        **fields,
                    },
                )

            def answer(self, status: int, payload: dict) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def prompt(self, index: int) -> str:
        return self.requests[index]["prompt"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def model_server() -> Iterator[FakeModelServer]:
    server = FakeModelServer()
    yield server
    server.close()


@pytest.fixture
def settings(tmp_path: Path, model_server: FakeModelServer) -> Settings:
    return Settings(
        database_path=tmp_path / "draftgate.db",
        login_max_attempts=3,
        ollama_connect_timeout_seconds=0.5,
        ollama_base_url=model_server.url,
        planner_model="planner:test",
        coder_model="coder:test",
    )


@pytest.fixture(scope="session")
def password_hashes() -> dict[str, str]:
    """Argon2 is slow on purpose, so hash the test passwords once."""
    return {password: hash_password(password) for password in (ADMIN_PASSWORD, USER_PASSWORD)}


@pytest.fixture
def client(settings: Settings, password_hashes: dict[str, str]) -> Iterator[TestClient]:
    """A signed-out browser."""
    original_settings = app.state.settings
    app.state.settings = settings
    with TestClient(app, headers={"Accept": "text/html"}) as test_client:
        for username, password, role in (
            ("admin", ADMIN_PASSWORD, ROLE_ADMIN),
            ("reader", USER_PASSWORD, ROLE_USER),
            ("other", USER_PASSWORD, ROLE_USER),
        ):
            create_user(
                settings.database_path,
                username=username,
                password_hash=password_hashes[password],
                role=role,
            )
        yield test_client
    app.state.settings = original_settings
