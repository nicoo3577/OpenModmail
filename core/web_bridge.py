"""MongoDB bridge for running the OpenModmail web inbox separately from the bot.

When the Discord bot runs on a host without an exposed inbound HTTP port, enable
``WEB_BRIDGE_ENABLED=true`` on the bot and run ``scripts/run_local_web_inbox.py``
locally against the same MongoDB ``CONNECTION_URI``.

* The local web server reads tickets directly from the shared ``logs`` collection.
* Write actions (reply, note, close) are queued in ``web_actions``, claimed
  atomically by the hosted bot, executed through the normal ``Thread`` methods,
  and answered with the exact same JSON payload as the in-process API.
* The hosted bot writes a heartbeat to ``web_bridge_status`` so ``/healthz``
  reports whether the remote bot is online and ready.
* API bearer tokens (``WEB_API_TOKENS``) stay exclusively on the local web server
  and are never written to MongoDB.
"""

from __future__ import annotations

import asyncio
import typing
import uuid
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from core.models import getLogger
from core.web_inbox import (
    MAX_MESSAGE_LENGTH,
    MIN_DATETIME,
    TICKET_KEY_RE,
    VALID_PERMISSIONS,
    ApiError,
    WebIdentity,
    WebInbox,
    _normalize_ticket,
    _parse_datetime,
    _parse_int,
    _require_permission,
    _summarize_log,
    _validate_content,
)

logger = getLogger(__name__)

ACTIONS_COLLECTION = "web_actions"
STATUS_COLLECTION = "web_bridge_status"
ACTION_MAX_AGE_SECONDS = 60.0
HEARTBEAT_INTERVAL_SECONDS = 5.0
HEARTBEAT_STALE_SECONDS = 20.0
CLEANUP_INTERVAL_SECONDS = 300.0
ACTION_RETENTION_SECONDS = 3600.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: typing.Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return _parse_datetime(value)


def _status_doc_id(guild_id: str) -> str:
    return f"bot:{guild_id}"


def _serialize_identity(identity: WebIdentity) -> dict[str, typing.Any]:
    return {
        "name": identity.name,
        "discord_user_id": identity.discord_user_id,
        "permissions": sorted(identity.permissions & VALID_PERMISSIONS),
    }


def _deserialize_identity(raw: typing.Any) -> WebIdentity:
    if not isinstance(raw, dict):
        raise ApiError(400, "invalid_action", "Bridge action identity must be an object.")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ApiError(400, "invalid_action", "Bridge action identity name is missing.")
    discord_user_id = raw.get("discord_user_id")
    if discord_user_id is not None:
        if isinstance(discord_user_id, bool):
            raise ApiError(400, "invalid_action", "Invalid discord_user_id on bridge action.")
        try:
            discord_user_id = int(discord_user_id)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_action", "Invalid discord_user_id on bridge action.")
    raw_perms = raw.get("permissions")
    if not isinstance(raw_perms, list):
        raise ApiError(400, "invalid_action", "Bridge action permissions must be a list.")
    perms = frozenset(p for p in raw_perms if isinstance(p, str) and p in VALID_PERMISSIONS)
    # The bot never stores the real bearer token; a sentinel satisfies the dataclass.
    return WebIdentity(
        name=name.strip(),
        token="",
        discord_user_id=discord_user_id,
        permissions=perms,
    )


class WebBridgeWorker:
    """Runs inside the hosted Discord bot to process queued web inbox actions."""

    def __init__(self, inbox: WebInbox, *, poll_seconds: float = 0.75):
        self.inbox = inbox
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_heartbeat = 0.0
        self._last_cleanup = 0.0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="openmodmail-web-bridge")
        logger.info("Web inbox MongoDB bridge enabled (poll interval: %.2fs).", self.poll_seconds)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Best-effort mark offline on graceful shutdown.
        try:
            guild_id = self.inbox.bot.guild_id
            if guild_id is not None and self.inbox.bot.api is not None:
                db = self.inbox.bot.api.db
                if db is not None:
                    await self._write_heartbeat(db, str(guild_id), ready=False)
        except Exception:
            pass

    async def _write_heartbeat(self, db: typing.Any, guild_id: str, *, ready: bool) -> None:
        await db[STATUS_COLLECTION].update_one(
            {"_id": _status_doc_id(guild_id)},
            {
                "$set": {
                    "guild_id": guild_id,
                    "ready": bool(ready),
                    "updated_at": _utcnow(),
                }
            },
            upsert=True,
        )

    async def _cleanup_old_actions(self, db: typing.Any, guild_id: str) -> None:
        cutoff = _utcnow() - timedelta(seconds=ACTION_RETENTION_SECONDS)
        await db[ACTIONS_COLLECTION].delete_many(
            {
                "guild_id": guild_id,
                "status": {"$in": ["done", "error"]},
                "finished_at": {"$lt": cutoff},
            }
        )

    async def process_one(self, db: typing.Any, guild_id: str) -> bool:
        """Claim and execute at most one pending action. Returns True if one was processed."""
        now = _utcnow()
        doc = await db[ACTIONS_COLLECTION].find_one_and_update(
            {"guild_id": guild_id, "status": "pending"},
            {"$set": {"status": "running", "started_at": now}},
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            return False

        action_id = doc["_id"]
        created_at = _as_utc(doc.get("created_at"))
        if created_at is not None and (now - created_at).total_seconds() > ACTION_MAX_AGE_SECONDS:
            await db[ACTIONS_COLLECTION].update_one(
                {"_id": action_id},
                {
                    "$set": {
                        "status": "error",
                        "error": {
                            "status": 504,
                            "code": "action_expired",
                            "message": "The request expired before the bot picked it up. Please try again.",
                        },
                        "finished_at": _utcnow(),
                    }
                },
            )
            return True

        try:
            identity = _deserialize_identity(doc.get("identity"))
            action = doc.get("action")
            key = doc.get("key")
            payload = doc.get("payload") or {}
            if not isinstance(key, str) or not TICKET_KEY_RE.fullmatch(key):
                raise ApiError(400, "invalid_ticket_key", "Invalid ticket key on bridge action.")
            if not isinstance(payload, dict):
                raise ApiError(400, "invalid_action", "Bridge action payload must be an object.")

            if action == "reply":
                result = await self.inbox.send_reply(
                    identity,
                    key,
                    content=payload.get("content"),
                    anonymous=bool(payload.get("anonymous", False)),
                    plain=bool(payload.get("plain", False)),
                )
            elif action == "note":
                result = await self.inbox.add_note(
                    identity,
                    key,
                    content=payload.get("content"),
                    persistent=bool(payload.get("persistent", False)),
                )
            elif action == "close":
                result = await self.inbox.close_ticket(
                    identity,
                    key,
                    message=payload.get("message"),
                    silent=bool(payload.get("silent", False)),
                )
            else:
                raise ApiError(400, "invalid_action", f"Unknown bridge action: {action!r}.")
        except ApiError as exc:
            await db[ACTIONS_COLLECTION].update_one(
                {"_id": action_id},
                {
                    "$set": {
                        "status": "error",
                        "error": {
                            "status": exc.status,
                            "code": exc.code,
                            "message": exc.message,
                        },
                        "finished_at": _utcnow(),
                    }
                },
            )
        except Exception:
            logger.exception("Unhandled error while executing web bridge action %s.", action_id)
            await db[ACTIONS_COLLECTION].update_one(
                {"_id": action_id},
                {
                    "$set": {
                        "status": "error",
                        "error": {
                            "status": 500,
                            "code": "internal_error",
                            "message": "The bot ran into an unexpected error while handling that request.",
                        },
                        "finished_at": _utcnow(),
                    }
                },
            )
        else:
            await db[ACTIONS_COLLECTION].update_one(
                {"_id": action_id},
                {
                    "$set": {
                        "status": "done",
                        "result": result,
                        "finished_at": _utcnow(),
                    }
                },
            )
        return True

    async def _run(self) -> None:
        wait_until_ready = getattr(self.inbox.bot, "wait_until_ready", None)
        if callable(wait_until_ready):
            await wait_until_ready()
        logger.info("Web inbox MongoDB bridge connected and listening for actions.")

        while not self._stop_event.is_set():
            try:
                guild_id = self.inbox.bot.guild_id
                db = self.inbox.bot.api.db if guild_id is not None else None
                if guild_id is not None and db is not None:
                    gid = str(guild_id)
                    loop_now = asyncio.get_running_loop().time()
                    if loop_now - self._last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                        is_ready = getattr(self.inbox.bot, "is_ready", None)
                        ready = bool(is_ready()) if callable(is_ready) else True
                        await self._write_heartbeat(db, gid, ready=ready)
                        self._last_heartbeat = loop_now

                    if loop_now - self._last_cleanup >= CLEANUP_INTERVAL_SECONDS:
                        await self._cleanup_old_actions(db, gid)
                        self._last_cleanup = loop_now

                    # Drain queued actions promptly before sleeping again.
                    while not self._stop_event.is_set():
                        handled = await self.process_one(db, gid)
                        if not handled:
                            break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Web inbox MongoDB bridge loop error; retrying shortly.")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass


class _RemoteBotStatusProxy:
    """Minimal ``bot`` facade exposing ``is_ready()`` for ``create_app``."""

    def __init__(self) -> None:
        self.ready = False

    def is_ready(self) -> bool:
        return self.ready


class RemoteWebInbox:
    """Inbox implementation for a standalone local web server sharing MongoDB with the bot."""

    def __init__(
        self,
        db: typing.Any,
        guild_id: str | int,
        *,
        action_timeout: float = 20.0,
        poll_interval: float = 0.15,
    ):
        self.db = db
        self.guild_id = str(guild_id)
        self.action_timeout = action_timeout
        self.poll_interval = poll_interval
        self.bot = _RemoteBotStatusProxy()
        self._status_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        await self.refresh_status()
        if self._status_task is None or self._status_task.done():
            self._stop_event.clear()
            self._status_task = asyncio.create_task(self._status_loop(), name="web-bridge-status")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._status_task is not None:
            self._status_task.cancel()
            try:
                await self._status_task
            except asyncio.CancelledError:
                pass
            self._status_task = None

    async def refresh_status(self) -> bool:
        try:
            doc = await self.db[STATUS_COLLECTION].find_one({"_id": _status_doc_id(self.guild_id)})
        except Exception:
            self.bot.ready = False
            return False
        if not isinstance(doc, dict) or not doc.get("ready"):
            self.bot.ready = False
            return False
        updated_at = _as_utc(doc.get("updated_at"))
        if updated_at is None:
            self.bot.ready = False
            return False
        age = (_utcnow() - updated_at).total_seconds()
        self.bot.ready = age <= HEARTBEAT_STALE_SECONDS
        return self.bot.ready

    async def _status_loop(self) -> None:
        while not self._stop_event.is_set():
            await self.refresh_status()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def _get_log(self, key: str) -> dict | None:
        if not TICKET_KEY_RE.fullmatch(key or ""):
            return None
        return await self.db.logs.find_one({"key": key, "guild_id": self.guild_id})

    async def _require_log(self, key: str) -> dict:
        doc = await self._get_log(key)
        if doc is None:
            raise ApiError(404, "ticket_not_found", "No ticket with that key was found.")
        return doc

    async def _all_logs(self, query: dict) -> list[dict]:
        scoped = dict(query)
        scoped["guild_id"] = self.guild_id
        docs = await self.db.logs.find(scoped).to_list(None)
        return [doc for doc in docs if isinstance(doc, dict)]

    async def list_tickets(
        self,
        *,
        status: str = "open",
        q: str = "",
        limit: typing.Any = None,
        offset: typing.Any = None,
    ) -> dict:
        status = (status or "open").strip().lower()
        if status not in {"open", "closed", "all", "awaiting_reply"}:
            raise ApiError(
                400,
                "invalid_status",
                "'status' must be one of: open, closed, all, awaiting_reply.",
            )
        limit_value = _parse_int(limit, default=50, minimum=1, maximum=100, name="limit")
        offset_value = _parse_int(offset, default=0, minimum=0, maximum=1_000_000, name="offset")

        query: dict[str, typing.Any] = {}
        if status in {"open", "awaiting_reply"}:
            query["open"] = True
        elif status == "closed":
            query["open"] = False

        docs = await self._all_logs(query)
        pairs = [(doc, _summarize_log(doc)) for doc in docs]
        if status == "awaiting_reply":
            pairs = [(doc, summary) for doc, summary in pairs if summary["awaiting_reply"]]

        search = (q or "").strip().casefold()
        if search:
            pairs = [
                (doc, summary)
                for doc, summary in pairs
                if WebInbox._matches_search(summary, doc, search)
            ]

        pairs.sort(
            key=lambda pair: _parse_datetime(pair[1].get("last_activity")) or MIN_DATETIME,
            reverse=True,
        )
        total = len(pairs)
        page = [summary for _, summary in pairs[offset_value : offset_value + limit_value]]
        return {
            "ok": True,
            "tickets": page,
            "total": total,
            "limit": limit_value,
            "offset": offset_value,
            "status": status,
        }

    async def get_ticket(self, key: str) -> dict:
        doc = await self._require_log(key)
        return {"ok": True, "ticket": _normalize_ticket(doc)}

    async def _dispatch_action(
        self,
        identity: WebIdentity,
        action: str,
        key: str,
        payload: dict[str, typing.Any],
    ) -> dict:
        if not TICKET_KEY_RE.fullmatch(key or ""):
            raise ApiError(404, "ticket_not_found", "No ticket with that key was found.")

        action_id = uuid.uuid4().hex
        doc = {
            "_id": action_id,
            "guild_id": self.guild_id,
            "action": action,
            "key": key,
            "identity": _serialize_identity(identity),
            "payload": payload,
            "status": "pending",
            "created_at": _utcnow(),
        }
        await self.db[ACTIONS_COLLECTION].insert_one(doc)

        deadline = asyncio.get_running_loop().time() + self.action_timeout
        while True:
            updated = await self.db[ACTIONS_COLLECTION].find_one({"_id": action_id})
            if isinstance(updated, dict):
                status = updated.get("status")
                if status == "done":
                    result = updated.get("result")
                    return result if isinstance(result, dict) else {"ok": True}
                if status == "error":
                    err = updated.get("error") or {}
                    raise ApiError(
                        int(err.get("status", 502)),
                        str(err.get("code", "bridge_error")),
                        str(err.get("message", "The bot could not complete that request.")),
                    )
            if asyncio.get_running_loop().time() >= deadline:
                raise ApiError(
                    504,
                    "bot_timeout",
                    "The hosted bot did not respond in time. Check that it is online and WEB_BRIDGE_ENABLED=true.",
                )
            await asyncio.sleep(self.poll_interval)

    async def send_reply(
        self,
        identity: WebIdentity,
        key: str,
        *,
        content: typing.Any,
        anonymous: bool = False,
        plain: bool = False,
    ) -> dict:
        _require_permission(identity, "reply")
        text = _validate_content(content)
        return await self._dispatch_action(
            identity,
            "reply",
            key,
            {"content": text, "anonymous": bool(anonymous), "plain": bool(plain)},
        )

    async def add_note(
        self,
        identity: WebIdentity,
        key: str,
        *,
        content: typing.Any,
        persistent: bool = False,
    ) -> dict:
        _require_permission(identity, "note")
        text = _validate_content(content)
        return await self._dispatch_action(
            identity,
            "note",
            key,
            {"content": text, "persistent": bool(persistent)},
        )

    async def close_ticket(
        self,
        identity: WebIdentity,
        key: str,
        *,
        message: typing.Any = None,
        silent: bool = False,
    ) -> dict:
        _require_permission(identity, "close")
        if message is not None:
            if not isinstance(message, str):
                raise ApiError(400, "invalid_field", "'message' must be a string.")
            message = message.strip() or None
            if message and len(message) > MAX_MESSAGE_LENGTH:
                raise ApiError(
                    400,
                    "content_too_long",
                    f"Closing message must be {MAX_MESSAGE_LENGTH} characters or fewer.",
                )
        if not isinstance(silent, bool):
            raise ApiError(400, "invalid_field", "'silent' must be true or false.")
        return await self._dispatch_action(
            identity,
            "close",
            key,
            {"message": message, "silent": silent},
        )
