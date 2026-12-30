"""The ``sodbreak user`` command.

Accounts come from the OIDC provider, so this command creates nobody's password. What it
does is the platform side of an account: who is an admin, who may still log in, whose pinned
provider subject needs resetting, and which API tokens exist.

``grant <user> admin`` is the one action a fresh deployment needs. Nobody is an admin until
either ``auth.admins`` names them or an operator runs this. It works before the person's
first login, because the directory writes a placeholder account the login then fills in.

``token <user> --name NAME`` mints a service JWT and prints it once. The store holds the
token's id, its name, and its expiry, and never the token itself. A person who loses the
value mints another one.

:var ACTIONS: The actions the command accepts.
:var FORMATS: The output formats the command accepts.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from typing import TYPE_CHECKING, Any

from sodbreak.cli.common import (
    EXIT_OK,
    EXIT_USAGE,
    add_global_arguments,
    cli_actor,
    settings_from_args,
)

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from sodbreak.auth.users import UserDirectory
    from sodbreak.config import Settings
    from sodbreak.models.auth import ApiToken, User

__all__ = ["ACTIONS", "FORMATS", "add_arguments", "get_argparse", "run"]

#: The actions the command accepts.
ACTIONS = (
    "list",
    "show",
    "grant",
    "revoke",
    "disable",
    "enable",
    "reset-subject",
    "token",
    "tokens",
    "revoke-token",
)

#: The output formats the command accepts.
FORMATS = ("text", "json")

#: The actions that name a user.
_NEEDS_USER = frozenset(ACTIONS) - {"list"}

#: The one thing ``grant`` and ``revoke`` grant and revoke.
_ADMIN = "admin"


def get_argparse(
    color: bool = False,
    prog: str = "sodbreak user",
) -> argparse.ArgumentParser:
    """Build the parser for the user command.

    :param color: Color the help output. `sphinx-argparse` relies on the ``False`` default.
    :param prog: The program name that the help output shows.
    :returns: The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Manage the platform side of an account. Identity comes from the OIDC provider, "
            "so this creates no password. It grants and revokes the platform admin flag, "
            "disables and enables an account, resets the provider subject pinned at first "
            "login, and mints or revokes API tokens."
        ),
        epilog=(
            "A user id is the lower cased email address, or svc: and a slug for a service "
            "principal. grant works before the first login, so the first admin of a fresh "
            "deployment can be named from a terminal. A minted token prints once and is "
            "stored nowhere."
        ),
        color=color,
    )
    add_arguments(parser)
    return parser


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Add the user command arguments to a parser.

    :param parser: The parser or subparser to extend.
    :returns: The same parser.
    """
    add_global_arguments(parser)
    parser.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=list(ACTIONS),
        help=(
            "list prints every account. show prints one. grant USER admin and revoke USER "
            "admin set the platform admin flag. disable and enable say whether the account "
            "may log in. reset-subject forgets the provider subject pinned at first login, "
            "so the next login pins a new one. token USER --name NAME mints an API token and "
            "prints it once. tokens USER lists them. revoke-token USER JTI revokes one."
        ),
    )
    parser.add_argument(
        "user",
        nargs="?",
        default=None,
        metavar="USER",
        help="The user id, in any spelling of the email. Every action but list needs it.",
    )
    parser.add_argument(
        "what",
        nargs="?",
        default=None,
        metavar="WHAT",
        help="The word admin for grant and revoke, or the token id for revoke-token.",
    )
    parser.add_argument(
        "--name",
        default="token",
        metavar="NAME",
        help="token only. What the person calls the token, such as the host it lives on.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        metavar="N",
        help=(
            "token only. How many days the token lasts. The configured auth.token_max_days "
            "applies when this flag is absent, and caps the flag when it is present."
        ),
    )
    parser.add_argument(
        "--service",
        action="store_true",
        help=(
            "grant and show only. Create the account as a service principal rather than a "
            "person when it does not exist yet. Such an id starts with svc: and never logs in."
        ),
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        default="text",
        choices=list(FORMATS),
        help="text prints a table or a readable page. json prints the stored models.",
    )
    parser.set_defaults(handler=run)
    return parser


def run(args: argparse.Namespace) -> int:
    """Run the user command.

    :param args: The parsed arguments.
    :returns: A process exit code. 2 means a missing argument, an unknown user, a storage
        fault, or a refused write.
    """
    if args.action in _NEEDS_USER and not args.user:
        print(
            f"{args.action} needs a user id. Run sodbreak user list to see them.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.action in ("grant", "revoke") and args.what != _ADMIN:
        print(f"{args.action} needs the word admin after the user id.", file=sys.stderr)
        return EXIT_USAGE
    if args.action == "revoke-token" and not args.what:
        print("revoke-token needs the token id. Run sodbreak user tokens USER.", file=sys.stderr)
        return EXIT_USAGE

    from sodbreak.auth.users import AuthError, UserDirectory
    from sodbreak.storage import StorageError, record_store

    settings = settings_from_args(args)
    try:
        users = UserDirectory(records=record_store(settings))
        return _dispatch(args, settings, users)
    except AuthError as exc:
        print(f"user error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ValueError as exc:
        print(f"user error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except StorageError as exc:
        print(f"storage error: {exc}", file=sys.stderr)
        print("Run sodbreak storage describe to check the table.", file=sys.stderr)
        return EXIT_USAGE


def _dispatch(args: argparse.Namespace, settings: Settings, users: UserDirectory) -> int:
    """Run one action against the directory.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param users: The user directory.
    :raises AuthError: The directory refused.
    :returns: A process exit code.
    """
    from sodbreak.models.auth import UserKind

    by = cli_actor()
    kind = UserKind.SERVICE if args.service else UserKind.HUMAN
    if args.action == "list":
        return _print_users(users.list(), args.output_format)
    if args.action == "show":
        user = users.get(args.user)
        if user is None:
            print(f"no user {args.user!r} exists.", file=sys.stderr)
            return EXIT_USAGE
        return _print_user(user, users.tokens(user.id), args.output_format)
    if args.action == "grant":
        users.ensure(args.user, by=by, kind=kind)
        user = users.set_admin(args.user, True, by=by)
        print(f"{user.id} is a platform admin.")
        return EXIT_OK
    if args.action == "revoke":
        user = users.set_admin(args.user, False, by=by)
        print(f"{user.id} is no longer a platform admin.")
        return EXIT_OK
    if args.action == "disable":
        user = users.set_disabled(args.user, True, by=by)
        print(f"{user.id} is disabled, and every login and token of theirs is refused.")
        return EXIT_OK
    if args.action == "enable":
        user = users.set_disabled(args.user, False, by=by)
        print(f"{user.id} may log in again.")
        return EXIT_OK
    if args.action == "reset-subject":
        user = users.reset_subject(args.user, by=by)
        print(f"{user.id} has no pinned subject. The next login pins a new one.")
        return EXIT_OK
    if args.action == "token":
        return _mint(args, settings, users)
    if args.action == "tokens":
        user = users.require(args.user)
        return _print_tokens(users.tokens(user.id), args.output_format)
    user = users.require(args.user)
    if not users.revoke_token(user.id, args.what):
        print(f"{user.id} holds no token {args.what!r}.", file=sys.stderr)
        return EXIT_USAGE
    print(f"token {args.what} is revoked.")
    return EXIT_OK


def _mint(args: argparse.Namespace, settings: Settings, users: UserDirectory) -> int:
    """Mint one API token and print it once.

    :param args: The parsed arguments.
    :param settings: The resolved settings.
    :param users: The user directory.
    :raises AuthError: The directory refused.
    :returns: A process exit code. 2 means no signing key is configured.
    """
    key = settings.token_signing_key()
    if key is None:
        print(
            "no signing key is configured, so no token can be minted. Set "
            "SODBREAK_API_TOKEN_KEY or SODBREAK_WEB_SECRET_KEY.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    ceiling = settings.auth.token_max_days
    days = ceiling if args.days is None else max(1, min(args.days, ceiling))
    token, encoded = users.mint_token(
        args.user, args.name, key=key, lifetime=dt.timedelta(days=days)
    )
    if args.output_format == "json":
        payload = {"token": token.model_dump(mode="json"), "jwt": encoded}
        json.dump(payload, sys.stdout, indent=2, sort_keys=True, default=str)
        print()
        return EXIT_OK
    print(f"token {token.jti} for {token.user_id} expires {token.expires_at:%Y-%m-%d}.")
    print("The value below prints once and is stored nowhere. Pass it as a Bearer header.")
    print()
    print(encoded)
    return EXIT_OK


def _print_users(users: list[User], output_format: str) -> int:
    """Print one row per account.

    :param users: The accounts, in id order.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code.
    """
    if output_format == "json":
        _dump([user.model_dump(mode="json") for user in users])
        return EXIT_OK
    if not users:
        print("The store holds no account. The first login, or sodbreak user grant, writes one.")
        return EXIT_OK
    width = max(len("USER"), *(len(user.id) for user in users))
    print(f"{'USER':<{width}}  ADMIN  STATUS    KIND     LAST LOGIN")
    for user in users:
        last = user.last_login_at.strftime("%Y-%m-%d %H:%M") if user.last_login_at else "never"
        print(
            f"{user.id:<{width}}  {'yes' if user.is_admin else 'no':<5}  "
            f"{user.status:<8}  {user.kind.value:<7}  {last}"
        )
    print()
    print(f"{len(users)} accounts.")
    return EXIT_OK


def _print_user(user: User, tokens: list[ApiToken], output_format: str) -> int:
    """Print one account in full.

    :param user: The account.
    :param tokens: Its tokens, newest first.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code.
    """
    if output_format == "json":
        _dump(
            {
                "user": user.model_dump(mode="json"),
                "tokens": [token.model_dump(mode="json") for token in tokens],
            }
        )
        return EXIT_OK
    print(f"{user.id}  ({user.display_name or 'no display name'})")
    print()
    print(f"email         {user.email or '(none)'}")
    print(f"kind          {user.kind.value}")
    print(f"admin         {'yes' if user.is_admin else 'no'}")
    print(f"status        {user.status}")
    print(f"subject       {user.subject or '(not pinned yet)'}")
    print(f"created       {user.created_at or '(not recorded)'}")
    print(f"last login    {user.last_login_at or 'never'}")
    print()
    print("Tokens")
    if not tokens:
        print("  (none)")
    for token in tokens:
        print(f"  {_token_line(token)}")
    return EXIT_OK


def _print_tokens(tokens: list[ApiToken], output_format: str) -> int:
    """Print one row per token.

    :param tokens: The tokens, newest first.
    :param output_format: ``text`` or ``json``.
    :returns: A process exit code.
    """
    if output_format == "json":
        _dump([token.model_dump(mode="json") for token in tokens])
        return EXIT_OK
    if not tokens:
        print("This account holds no token.")
        return EXIT_OK
    for token in tokens:
        print(_token_line(token))
    return EXIT_OK


def _token_line(token: ApiToken) -> str:
    """Render one token as one line.

    :param token: The token.
    :returns: The line.
    """
    state = "revoked" if token.revoked_at else f"expires {token.expires_at:%Y-%m-%d}"
    used = token.last_used_at.strftime("%Y-%m-%d") if token.last_used_at else "never"
    return f"{token.jti}  {token.name:<16}  {state:<20}  last used {used}"


def _dump(payload: Any) -> None:
    """Print one JSON document.

    :param payload: What to print.
    """
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, default=str)
    print()
