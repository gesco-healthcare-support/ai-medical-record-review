"""Admin CLI: grant, revoke, and list admin accounts by email; put records nobody started into the
team queue.

Mirrors the Flask `mrr_ai/cli.py` admin group. There is no seed script and self-registration only
creates ordinary accounts, so this bootstraps the first admin(s). Runs on a synchronous session
(an operational one-shot, not a request), toggling the `is_admin` column (== FastAPI-Users'
`is_superuser` via the model synonym).

Usage (from backend/, with the DB env set):
    python -m app.cli admin grant  someone@example.com
    python -m app.cli admin revoke someone@example.com
    python -m app.cli admin list
    python -m app.cli queue unstarted [--owner ID ...]                   # lists, moves nothing
    python -m app.cli queue unstarted --apply --by admin@example.com    # moves them

`queue unstarted` (the office's answer, 2026-11-30): every record nobody has started goes into the
team queue, as a new upload does (`services/team_queue.py` says which records qualify). It lists
ids, owners, dates and page counts - never a file name - and moves nothing without `--apply`; each
record moved is audited under the admin named by `--by`.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import date

from sqlalchemy import select

from app.db import get_sessionmaker
from app.models import User
from app.services import team_queue


def _set_admin(email: str, value: bool) -> int:
    with get_sessionmaker()() as session:
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            print(f"No user with email {email}", file=sys.stderr)
            return 1
        user.is_admin = value
        session.commit()
        print(f"{'Granted admin to' if value else 'Revoked admin from'} {email}")
        return 0


def _list_admins() -> None:
    """Unlike `_set_admin` this returns nothing: listing has no failure mode, so an exit code it
    could only ever set to 0 was noise. `main` supplies the 0."""
    with get_sessionmaker()() as session:
        admins = session.scalars(
            select(User).where(User.is_admin.is_(True)).order_by(User.email)
        ).all()
        if not admins:
            print("No admin accounts.")
            return
        for user in admins:
            print(user.email)


def _day(value: date | None) -> str:
    return value.strftime("%m/%d/%Y") if value else "none"


def _queue_unstarted(owners: list[int], apply: bool, by: str | None) -> int:
    """List the records nobody has started; with `apply`, put them into the team queue under the
    admin `by`. Exit 1, moving nothing, when `by` is not an active admin account."""
    with get_sessionmaker()() as session:
        admin = None
        if apply:
            admin = session.scalar(select(User).where(User.email == by))
            if admin is None or not admin.is_admin or not admin.active:
                print(f"{by} is not an active admin account; nothing moved.", file=sys.stderr)
                return 1
        records = team_queue.never_started(session, owners)
        print(f"{len(records)} record(s) never identified, outside the team queue:")
        for document in records:
            uploaded, due = _day(document.created_at), _day(document.due_on())
            print(
                f"  {document.id[:8]}  owner {document.user_id}  uploaded {uploaded}"
                f"  {document.page_count} pages  due {due}"
            )
        if admin is None:
            print("Dry run: nothing moved. Add --apply --by <admin email> to move them.")
            return 0
        moved = team_queue.put_in_queue(session, records, admin)
        print(f"Moved {moved} record(s) to the team queue.")
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    groups = parser.add_subparsers(dest="group", required=True)

    admin = groups.add_parser("admin", help="Grant, revoke, and list admin accounts.")
    actions = admin.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("grant", "Mark the account with EMAIL as an admin."),
        ("revoke", "Remove admin from the account with EMAIL."),
    ):
        sub = actions.add_parser(action, help=help_text)
        sub.add_argument("email")
    actions.add_parser("list", help="List the email of every admin account.")

    queue = groups.add_parser("queue", help="Put records nobody has started into the team queue.")
    queue_actions = queue.add_subparsers(dest="action", required=True)
    unstarted = queue_actions.add_parser(
        "unstarted",
        help="List the records nobody has started (never identified, outside the team queue).",
    )
    unstarted.add_argument(
        "--owner", type=int, action="append", default=[], help="Only this account's (repeatable)."
    )
    unstarted.add_argument("--apply", action="store_true", help="Move them; without it, only list.")
    unstarted.add_argument("--by", help="The admin's email, recorded on each record moved.")

    args = parser.parse_args(argv)
    if args.group == "queue":
        if args.apply and not args.by:
            parser.error("--apply needs --by <admin email>")
        return _queue_unstarted(args.owner, args.apply, args.by)
    if args.action == "grant":
        return _set_admin(args.email, True)
    if args.action == "revoke":
        return _set_admin(args.email, False)
    _list_admins()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
