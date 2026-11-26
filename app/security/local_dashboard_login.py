"""Issue a local dashboard handoff from an authorized Docker operator shell."""

from __future__ import annotations

import argparse

from psycopg.rows import dict_row

from app.api.auth_routes import _conn, _get_user_by_email, _normalize_role, local_dashboard_login_enabled
from app.api.models import Role
from app.core.session_store import issue_local_dashboard_ticket


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", nargs="?", help="Existing Phoenix dashboard account")
    args = parser.parse_args()

    if not local_dashboard_login_enabled():
        raise SystemExit("Local dashboard login is disabled for this deployment.")
    if args.email:
        user = _get_user_by_email(args.email.strip())
        if not user:
            raise SystemExit("The specified Phoenix dashboard account does not exist.")
    else:
        with _conn() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT id, email, role FROM users WHERE role = %s LIMIT 2", (Role.ADMIN.value,))
                users = cur.fetchall()
        if len(users) != 1:
            raise SystemExit("Specify the dashboard email when the database has zero or multiple admins.")
        user = users[0]

    role = _normalize_role(user["role"])
    print(issue_local_dashboard_ticket(user_id=str(user["id"]), email=user["email"], role=role.value))


if __name__ == "__main__":
    main()
