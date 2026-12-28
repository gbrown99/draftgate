"""Things a person would do in the browser."""

import re
import zipfile
from io import BytesIO

from fastapi.testclient import TestClient
from httpx import Response

from app.main import app

ADMIN_PASSWORD = "correct horse battery staple"
USER_PASSWORD = "standard user passphrase"


def form_token(html: str, field_name: str = "csrf_token") -> str:
    match = re.search(rf'name="{field_name}" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def sign_in(
    client: TestClient,
    username: str = "reader",
    password: str = USER_PASSWORD,
    next_path: str = "/",
) -> Response:
    token = form_token(client.get("/login").text, "login_csrf_token")
    return client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "login_csrf_token": token,
            "next_path": next_path,
        },
        follow_redirects=False,
    )


def sign_in_admin(client: TestClient) -> Response:
    return sign_in(client, "admin", ADMIN_PASSWORD)


def another_browser() -> TestClient:
    """A second browser on the same running app."""
    return TestClient(app, headers={"Accept": "text/html"})


def submit(client: TestClient, path: str, page: str, **fields: object) -> Response:
    """Send a form with the token from the page it's on."""
    token = form_token(client.get(page).text)
    return client.post(path, data={"csrf_token": token, **fields}, follow_redirects=False)


def repository_zip(files: dict[str, str]) -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()
