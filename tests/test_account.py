from fastapi.testclient import TestClient

from tests.helpers import USER_PASSWORD, another_browser, sign_in, submit

NEW_PASSWORD = "a different long passphrase"


def _change_password(client: TestClient, **fields: str):
    values = {
        "current_password": USER_PASSWORD,
        "new_password": NEW_PASSWORD,
        "password_confirmation": NEW_PASSWORD,
        **fields,
    }
    return submit(client, "/account/password", "/account/password", **values)


def test_changing_your_password(client: TestClient) -> None:
    sign_in(client)

    response = _change_password(client)

    assert response.status_code == 303
    assert "Your password was changed." in client.get(response.headers["location"]).text
    client.cookies.clear()
    assert sign_in(client, "reader", USER_PASSWORD).status_code == 401
    assert sign_in(client, "reader", NEW_PASSWORD).status_code == 303


def test_changing_your_password_signs_you_out_everywhere_else(client: TestClient) -> None:
    laptop = another_browser()
    sign_in(laptop)
    sign_in(client)

    _change_password(client)

    assert client.get("/", follow_redirects=False).status_code == 200
    assert laptop.get("/", follow_redirects=False).status_code == 303


def test_a_bad_password_change_is_refused(client: TestClient) -> None:
    sign_in(client)

    wrong = _change_password(client, current_password="not the right password")
    mismatch = _change_password(client, password_confirmation="something else entirely")
    short = _change_password(client, new_password="short", password_confirmation="short")

    assert [wrong.status_code, mismatch.status_code, short.status_code] == [400, 400, 400]
    assert "Your current password is not right." in wrong.text
    assert "The password confirmation does not match." in mismatch.text
    assert "Use at least 15 characters." in short.text
