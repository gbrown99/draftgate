import dataclasses

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import get_user_by_username
from app.main import app
from tests.helpers import another_browser, sign_in, sign_in_admin, submit


@pytest.mark.parametrize(
    "path",
    ["/admin", "/admin/statistics", "/admin/users", "/admin/audit", "/admin/configuration"],
)
def test_standard_users_cannot_open_administrator_pages(client: TestClient, path: str) -> None:
    sign_in(client)

    response = client.get(path)

    assert response.status_code == 403
    assert "Only administrators can open this page." in response.text


def test_the_dashboard_shows_the_host(client: TestClient) -> None:
    sign_in_admin(client)

    page = client.get("/admin")
    fragment = client.get("/admin/statistics", headers={"HX-Request": "true"})

    for text in ("CPU", "Memory", "Disk", "Operating system"):
        assert text in page.text
        assert text in fragment.text
    assert "<!doctype html>" not in fragment.text


def test_adding_an_account(client: TestClient) -> None:
    sign_in_admin(client)

    response = submit(
        client,
        "/admin/users",
        "/admin/users",
        username="new.person",
        password="a first passphrase",
        password_confirmation="a first passphrase",
    )

    assert response.status_code == 303
    assert "new.person can now sign in." in client.get(response.headers["location"]).text
    assert sign_in(another_browser(), "new.person", "a first passphrase").status_code == 303


def test_a_bad_account_is_refused_with_every_reason(client: TestClient) -> None:
    sign_in_admin(client)

    response = submit(
        client,
        "/admin/users",
        "/admin/users",
        username="no spaces",
        password="short",
        password_confirmation="different",
    )
    duplicate = submit(
        client,
        "/admin/users",
        "/admin/users",
        username="READER",
        password="a first passphrase",
        password_confirmation="a first passphrase",
    )

    assert response.status_code == 400
    assert "Use at least 15 characters." in response.text
    assert "Use 3–32 characters" in response.text
    assert "does not match" in response.text
    assert "That username already exists." in duplicate.text


def test_forms_need_a_token_from_this_session(client: TestClient) -> None:
    sign_in_admin(client)

    response = client.post(
        "/admin/users",
        data={
            "username": "blocked",
            "password": "blocked passphrase",
            "password_confirmation": "blocked passphrase",
            "csrf_token": "made-up",
        },
    )

    assert response.status_code == 403
    assert "This form is out of date." in response.text


def test_turning_an_account_off_and_on(client: TestClient, settings: Settings) -> None:
    reader = another_browser()
    sign_in(reader)
    sign_in_admin(client)
    path = f"/admin/users/{get_user_by_username(settings.database_path, 'reader').id}/active"

    response = submit(client, path, "/admin/users", active="false")
    assert "reader has been signed out" in client.get(response.headers["location"]).text
    assert reader.get("/", follow_redirects=False).status_code == 303
    assert sign_in(reader).status_code == 401

    submit(client, path, "/admin/users", active="true")
    assert sign_in(reader).status_code == 303


def test_administrators_cannot_turn_themselves_off(client: TestClient, settings: Settings) -> None:
    sign_in_admin(client)
    admin_id = get_user_by_username(settings.database_path, "admin").id

    own = submit(client, f"/admin/users/{admin_id}/active", "/admin/users", active="false")
    missing = submit(client, "/admin/users/999/active", "/admin/users", active="false")

    assert own.status_code == 400
    assert missing.status_code == 404
    assert client.get("/admin").status_code == 200


def test_the_audit_log_shows_what_happened(client: TestClient) -> None:
    sign_in(client, "someone-else", "not the right password")
    sign_in_admin(client)

    page = client.get("/admin/audit").text

    assert "Login failed" in page
    assert "someone-else" in page
    assert "Login succeeded" in page


def test_the_configuration_page_hides_the_token(client: TestClient, settings: Settings) -> None:
    app.state.settings = dataclasses.replace(
        settings, coder_base_url="http://192.0.2.10:8081", coder_token="keep-this-private"
    )
    sign_in_admin(client)

    page = client.get("/admin/configuration").text

    assert "http://192.0.2.10:8081" in page
    assert "keep-this-private" not in page
