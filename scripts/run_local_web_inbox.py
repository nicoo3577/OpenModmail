"""Run the OpenModmail web inbox and agent API locally while the bot runs remotely.

Reads configuration from ``.env.local`` (if present) or ``.env`` / environment
variables:

* ``CONNECTION_URI`` (or ``MONGO_URI``) — same MongoDB URI used by the hosted bot
* ``GUILD_ID`` — Discord server ID
* ``WEB_API_TOKENS`` — JSON list of API tokens (generated via ``scripts/create_web_token.py``)
* ``WEB_API_HOST`` — bind address (default: ``127.0.0.1``)
* ``WEB_API_PORT`` — bind port (default: ``8080``)
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

from aiohttp import web as aiohttp_web
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.uri_parser import parse_uri

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.web_bridge import RemoteWebInbox  # noqa: E402
from core.web_inbox import create_app, parse_identities  # noqa: E402


def _load_env() -> None:
    env_local = ROOT / ".env.local"
    if env_local.exists():
        load_dotenv(env_local, override=False)
    env_file = ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


async def _serve() -> None:
    _load_env()

    mongo_uri = os.environ.get("CONNECTION_URI") or os.environ.get("MONGO_URI")
    if not mongo_uri:
        raise SystemExit("Missing CONNECTION_URI in .env.local / .env / environment.")

    guild_id = os.environ.get("GUILD_ID")
    if not guild_id:
        raise SystemExit("Missing GUILD_ID in .env.local / .env / environment.")

    try:
        identities = parse_identities(os.environ.get("WEB_API_TOKENS"))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if not identities:
        raise SystemExit(
            "WEB_API_TOKENS is empty. Generate one with: python scripts/create_web_token.py --name triage-agent"
        )

    host = os.environ.get("WEB_API_HOST") or "127.0.0.1"
    port = int(os.environ.get("WEB_API_PORT") or "8080")

    database_name = parse_uri(mongo_uri).get("database") or "modmail_bot"
    client = AsyncIOMotorClient(mongo_uri)
    db = client[database_name]

    inbox = RemoteWebInbox(db, guild_id)
    await inbox.start()

    app = create_app(inbox, identities)
    runner = aiohttp_web.AppRunner(app, access_log=None)
    await runner.setup()
    site = aiohttp_web.TCPSite(runner, host, port)
    await site.start()

    print(
        f"Local OpenModmail web inbox listening on http://{host}:{port} "
        f"(guild {guild_id}, db {database_name}, {len(identities)} token(s)).",
        flush=True,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        await inbox.stop()
        await runner.cleanup()
        client.close()


def main() -> None:
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
