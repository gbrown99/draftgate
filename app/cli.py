"""Command line: create the first administrator."""

import argparse
from getpass import getpass

from app.config import load_settings
from app.database import (
    ROLE_ADMIN,
    DuplicateUsernameError,
    admin_count,
    create_user,
    initialize_database,
    record_audit_event,
)
from app.security import hash_password, password_errors, username_error


def create_admin(username: str) -> int:
    settings = load_settings()
    initialize_database(settings.database_path)

    if admin_count(settings.database_path):
        print("An administrator account already exists.")
        return 1

    validation_error = username_error(username)
    if validation_error:
        print(f"Invalid username: {validation_error}")
        return 1

    password = getpass("New administrator password: ")
    if password != getpass("Confirm administrator password: "):
        print("The passwords did not match. No account was created.")
        return 1

    errors = password_errors(password, settings)
    if errors:
        for error in errors:
            print(f"Password error: {error}")
        return 1

    try:
        administrator = create_user(
            settings.database_path,
            username=username,
            password_hash=hash_password(password),
            role=ROLE_ADMIN,
        )
    except DuplicateUsernameError as error:
        print(error)
        return 1

    record_audit_event(
        settings.database_path,
        event_type="administrator_created",
        user_id=administrator.id,
        subject=administrator.username,
        client_ip=None,
    )
    print(f"Administrator '{administrator.username}' created.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="DraftGate administration")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_admin_parser = subparsers.add_parser(
        "create-admin",
        help="Create the first administrator. It asks for the password privately.",
    )
    create_admin_parser.add_argument("--username", default="admin")
    arguments = parser.parse_args()
    return create_admin(arguments.username)


if __name__ == "__main__":
    raise SystemExit(main())
