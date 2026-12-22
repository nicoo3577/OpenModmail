#!/usr/bin/env python3
"""Generate a token entry for the OpenModmail web inbox.

Examples:
    python scripts/create_web_token.py --name triage-agent
    python scripts/create_web_token.py --name alice --discord-user-id 123456789012345678 --permissions reply,note,close
    python scripts/create_web_token.py --name bot --env

Paste the printed entry into the WEB_API_TOKENS list in your .env file.
See WEB_INBOX.md for the full setup guide.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys

VALID_PERMISSIONS = ("reply", "note", "close")
DEFAULT_PERMISSIONS = ("reply", "note")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create a WEB_API_TOKENS entry for the OpenModmail web inbox.",
    )
    parser.add_argument(
        "--name", required=True, help="Display name for the agent or token, e.g. 'support' or 'alice'."
    )
    parser.add_argument(
        "--discord-user-id",
        type=int,
        default=None,
        help="Optional Discord user ID. When set, replies post as this guild member instead of the token name.",
    )
    parser.add_argument(
        "--permissions",
        default=",".join(DEFAULT_PERMISSIONS),
        help="Comma-separated permissions: reply, note, close. Default: reply,note. 'close' must be requested explicitly.",
    )
    parser.add_argument(
        "--merge",
        metavar="JSON",
        default=None,
        help="Existing JSON list of token entries to append the new entry to.",
    )
    parser.add_argument(
        "--env",
        action="store_true",
        help="Print a ready-to-paste WEB_API_TOKENS='...' line for .env instead of just the JSON entry.",
    )
    return parser


def parse_permissions(raw: str) -> list[str]:
    permissions: list[str] = []
    for item in raw.replace(",", " ").split():
        permission = item.strip().lower()
        if not permission:
            continue
        if permission not in VALID_PERMISSIONS:
            raise ValueError(
                f"Unknown permission '{permission}'. Valid permissions: {', '.join(VALID_PERMISSIONS)}."
            )
        if permission not in permissions:
            permissions.append(permission)
    return permissions


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    name = args.name.strip()
    if not name:
        print("Error: --name cannot be empty.", file=sys.stderr)
        return 2

    try:
        permissions = parse_permissions(args.permissions)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    entry: dict = {"name": name, "token": secrets.token_urlsafe(32)}
    if args.discord_user_id is not None:
        if args.discord_user_id <= 0:
            print("Error: --discord-user-id must be a positive integer.", file=sys.stderr)
            return 2
        entry["discord_user_id"] = args.discord_user_id
    entry["permissions"] = permissions

    entries: list[dict] = []
    if args.merge:
        try:
            existing = json.loads(args.merge)
        except json.JSONDecodeError as exc:
            print(f"Error: --merge is not valid JSON: {exc.msg}.", file=sys.stderr)
            return 2
        if not isinstance(existing, list):
            print("Error: --merge must be a JSON list of token entries.", file=sys.stderr)
            return 2
        entries.extend(existing)
    entries.append(entry)

    if args.env:
        if "'" in name:
            print(
                "Error: --env cannot quote a name containing a single quote. Use the JSON output instead.",
                file=sys.stderr,
            )
            return 2
        print(f"WEB_API_TOKENS='{json.dumps(entries)}'")
    else:
        print(json.dumps(entries if args.merge else entry, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
