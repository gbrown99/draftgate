import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import create_session, get_user_by_username, reserve_login_attempt
from app.security import password_errors, token_hash
from tests.helpers import form_token, sign_in, sign_in_admin, submit


def test_signed_out_visitors_are_sent_to_the_sign_in_page(client: TestClient) -> None:
    response = client.get("/planning?page=2", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/planning%3Fpage%3D2"


def test_signed_out_scripts_get_json(client: TestClient) -> None:
    response = client.get("/planning", headers={"Accept": "*/*"}, follow_redirects=False)

    assert response.status_code == 401
    assert response.json() == {"detail": "Sign in first."}


def test_every_page_has_security_headers(client: TestClient) -> None:
    for path in ("/login", "/planning", "/static/css/app.css"):
        response = client.get(path, follow_redirects=False)
        assert "default-src 'self'" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_signing_in(client: TestClient) -> None:
    response = sign_in_admin(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]
    assert "Administration" in client.get("/").text


def test_the_browsers_icon_request_does_not_break_the_sign_in_form(client: TestClient) -> None:
    # Browsers ask for /favicon.ico by themselves. That request ends up on the sign-in
    # page, which must not replace the token in the form that's already open.
    token = form_token(client.get("/login").text, "login_csrf_token")
    client.get("/favicon.ico")

    response = client.post(
        "/login",
        data={
            "username": "reader",
            "password": "standard user passphrase",
            "login_csrf_token": token,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303


def test_wrong_details_all_get_the_same_answer(client: TestClient) -> None:
    wrong_password = sign_in(client, "reader", "not the right password")
    unknown_account = sign_in(client, "nobody", "not the right password")

    for response in (wrong_password, unknown_account):
        assert response.status_code == 401
        assert "Sign-in failed. Check your username and password" in response.text


def test_account_locks_after_too_many_wrong_passwords(client: TestClient) -> None:
    for _ in range(3):
        assert sign_in(client, "reader", "not the right password").status_code == 401

    assert sign_in(client, "reader").status_code == 401


def test_a_good_sign_in_resets_the_count(client: TestClient) -> None:
    for _ in range(2):
        for _ in range(2):
            sign_in(client, "reader", "not the right password")
        assert sign_in(client, "reader").status_code == 303
        client.cookies.clear()


def test_guesses_sent_at_the_same_moment_cannot_beat_the_limit(
    client: TestClient, settings: Settings
) -> None:
    user = get_user_by_username(settings.database_path, "reader")

    def guess(_: int) -> bool:
        return reserve_login_attempt(
            settings.database_path, user.id, max_attempts=3, lock_minutes=15
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        allowed = list(pool.map(guess, range(24)))

    assert allowed.count(True) == 3


def test_a_huge_username_does_not_fill_the_audit_log(
    client: TestClient, settings: Settings
) -> None:
    sign_in(client, "x" * 5_000, "not the right password")

    with sqlite3.connect(settings.database_path) as database:
        (subject,) = database.execute("SELECT subject FROM audit_events").fetchone()
    assert subject == "x" * 32


@pytest.mark.parametrize(
    ("next_path", "expected"),
    [
        ("/planning", "/planning"),
        ("https://example.com/", "/"),
        ("//example.com/", "/"),
        ("/\\example.com/", "/"),
        ("", "/"),
    ],
)
def test_signing_in_never_leads_to_another_site(
    client: TestClient, next_path: str, expected: str
) -> None:
    assert sign_in(client, next_path=next_path).headers["location"] == expected


def test_a_form_from_another_site_cannot_sign_someone_in(client: TestClient) -> None:
    client.get("/login")
    response = client.post(
        "/login",
        data={
            "username": "reader",
            "password": "standard user passphrase",
            "login_csrf_token": "made-up",
        },
        follow_redirects=False,
    )

    assert response.status_code == 400


def test_signing_out_ends_the_session(client: TestClient, settings: Settings) -> None:
    sign_in(client)
    session_cookie = client.cookies[settings.session_cookie_name]

    assert client.post("/logout", data={"csrf_token": "wrong"}).status_code == 403
    response = submit(client, "/logout", "/")
    assert response.headers["location"] == "/login"

    client.cookies.set(settings.session_cookie_name, session_cookie)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_expired_sessions_do_not_work(client: TestClient, settings: Settings) -> None:
    user = get_user_by_username(settings.database_path, "reader")
    create_session(
        settings.database_path,
        token_hash=token_hash("old-token"),
        csrf_token="old",
        user_id=user.id,
        lifetime_minutes=-1,
    )
    client.cookies.set(settings.session_cookie_name, "old-token")

    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_partial_update_after_the_session_ends_goes_back_to_the_full_page(
    client: TestClient,
) -> None:
    response = client.get(
        "/planning/jobs/abc/status",
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/planning/jobs/abc"},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.headers["HX-Redirect"] == "/login?next=/planning/jobs/abc"


def test_passwords_and_session_tokens_are_not_stored_as_plain_text(
    client: TestClient, settings: Settings
) -> None:
    sign_in_admin(client)

    with sqlite3.connect(settings.database_path) as database:
        (password_hash,) = database.execute(
            "SELECT password_hash FROM users WHERE username = 'admin'"
        ).fetchone()
        (stored_token,) = database.execute("SELECT token_hash FROM sessions").fetchone()
    assert password_hash.startswith("$argon2id$")
    assert stored_token == token_hash(client.cookies[settings.session_cookie_name])
    assert stored_token != client.cookies[settings.session_cookie_name]


def test_common_and_short_passwords_are_refused(settings: Settings) -> None:
    assert password_errors("PasswordPassword", settings) == [
        "Choose a less common password or passphrase."
    ]
    assert password_errors("too short", settings) == ["Use at least 15 characters."]
    assert password_errors("three random words", settings) == []
