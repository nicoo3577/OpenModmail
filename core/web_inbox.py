"""Web inbox and agent API for OpenModmail.

The bridge is deliberately thin: tickets are read from the same MongoDB
``logs`` collection the bot already writes, and replies are sent through the
existing :class:`core.thread.Thread` methods. Discord stays the source of
truth, so messages sent from the web inbox are also logged and synced like any
other staff reply.

Enable it with ``WEB_API_ENABLED=true`` and at least one entry in
``WEB_API_TOKENS`` (see ``WEB_INBOX.md``).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import typing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import discord
from aiohttp import web as aiohttp_web

from core.models import getLogger

if typing.TYPE_CHECKING:
    from bot import ModmailBot

logger = getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

VALID_PERMISSIONS = frozenset({"reply", "note", "close"})
DEFAULT_PERMISSIONS = ("reply", "note")
MAX_MESSAGE_LENGTH = 2000
MAX_BODY_BYTES = 64 * 1024
TICKET_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MIN_DATETIME = datetime.min.replace(tzinfo=timezone.utc)

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "img-src 'self' https: data:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class ApiError(Exception):
    """An error that should be returned to the API caller as JSON."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WebIdentity:
    """One API token and the inbox permissions attached to it."""

    name: str
    token: str = field(repr=False)
    discord_user_id: int | None = None
    permissions: frozenset[str] = frozenset(DEFAULT_PERMISSIONS)

    def public(self) -> dict:
        return {
            "name": self.name,
            "discord_user_id": self.discord_user_id,
            "permissions": sorted(self.permissions),
        }


def parse_identities(raw: typing.Any) -> list[WebIdentity]:
    """Parse the ``WEB_API_TOKENS`` value into validated identities.

    Accepted shape::

        [{"name": "support", "token": "...", "discord_user_id": 123,
          "permissions": ["reply", "note", "close"]}]

    ``discord_user_id`` and ``permissions`` are optional. Permissions default
    to ``reply`` and ``note``; closing a ticket must be granted explicitly.
    A plain ``{"name": "token"}`` mapping is accepted as a shorthand too.
    """
    if raw is None or raw == "" or raw == []:
        return []

    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"WEB_API_TOKENS is not valid JSON: {exc.msg}.") from exc
    else:
        data = raw

    if isinstance(data, dict):
        data = [{"name": name, "token": token} for name, token in data.items()]

    if not isinstance(data, list):
        raise ValueError("WEB_API_TOKENS must be a JSON list of token objects.")

    identities: list[WebIdentity] = []
    seen_names: set[str] = set()
    seen_tokens: set[str] = set()

    for index, entry in enumerate(data, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Token entry #{index} must be an object.")

        name = entry.get("name")
        token = entry.get("token")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Token entry #{index} needs a non-empty 'name'.")
        name = name.strip()
        if not isinstance(token, str) or len(token) < 16:
            raise ValueError(
                f"Token entry '{name}' needs a 'token' of at least 16 characters. "
                "Generate one with scripts/create_web_token.py."
            )
        if name.casefold() in seen_names:
            raise ValueError(f"Token name '{name}' is used more than once.")
        if token in seen_tokens:
            raise ValueError(f"Token for '{name}' is used more than once.")

        raw_permissions = entry.get("permissions", list(DEFAULT_PERMISSIONS))
        if isinstance(raw_permissions, str):
            raw_permissions = raw_permissions.replace(",", " ").split()
        if not isinstance(raw_permissions, (list, tuple)):
            raise ValueError(f"'permissions' for '{name}' must be a list.")
        permissions = frozenset(str(item).strip().lower() for item in raw_permissions if str(item).strip())
        unknown = permissions - VALID_PERMISSIONS
        if unknown:
            raise ValueError(
                f"Unknown permission(s) for '{name}': {', '.join(sorted(unknown))}. "
                f"Valid permissions are: {', '.join(sorted(VALID_PERMISSIONS))}."
            )

        discord_user_id = entry.get("discord_user_id")
        if discord_user_id in (None, ""):
            user_id = None
        else:
            if isinstance(discord_user_id, bool):
                raise ValueError(f"'discord_user_id' for '{name}' must be a Discord user ID.")
            try:
                user_id = int(discord_user_id)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"'discord_user_id' for '{name}' must be a Discord user ID.") from exc
            if user_id <= 0:
                raise ValueError(f"'discord_user_id' for '{name}' must be a positive Discord user ID.")

        identities.append(
            WebIdentity(
                name=name,
                token=token,
                discord_user_id=user_id,
                permissions=permissions,
            )
        )
        seen_names.add(name.casefold())
        seen_tokens.add(token)

    return identities


def _parse_datetime(value: typing.Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_timestamp(value: typing.Any) -> str | None:
    parsed = _parse_datetime(value)
    if parsed is not None:
        return parsed.isoformat()
    if value is None or value == "":
        return None
    return str(value)


def _message_kind(message: dict) -> str:
    message_type = message.get("type") or "thread_message"
    author = message.get("author") or {}
    if message_type == "note":
        return "note"
    if message_type == "internal":
        return "internal"
    if author.get("mod"):
        return "staff"
    return "user"


def _preview_text(message: dict | None) -> str:
    if not message:
        return ""
    text = " ".join(str(message.get("content") or "").split())
    if not text and message.get("attachments"):
        text = "Attachment"
    if len(text) > 160:
        text = text[:159].rstrip() + "…"
    return text


def _normalize_recipient(recipient: typing.Any) -> dict:
    if not isinstance(recipient, dict):
        recipient = {}
    return {
        "id": recipient.get("id"),
        "name": recipient.get("name") or "Unknown",
        "discriminator": recipient.get("discriminator"),
        "avatar_url": recipient.get("avatar_url"),
    }


def _normalize_attachments(raw_attachments: typing.Any) -> list[dict]:
    attachments: list[dict] = []
    if not isinstance(raw_attachments, list):
        return attachments
    for raw in raw_attachments:
        if not isinstance(raw, dict):
            continue
        url = raw.get("url")
        safe_url = url if isinstance(url, str) and url.startswith(("http://", "https://")) else None
        s3 = raw.get("s3") if isinstance(raw.get("s3"), dict) else {}
        attachments.append(
            {
                "id": raw.get("id"),
                "filename": raw.get("filename") or "attachment",
                "url": safe_url,
                "content_type": raw.get("content_type"),
                "size": raw.get("size"),
                "is_image": bool(raw.get("is_image")),
                "archived": bool(s3.get("archived")),
            }
        )
    return attachments


def _normalize_message(message: dict, index: int) -> dict:
    author = message.get("author") or {}
    kind = _message_kind(message)
    return {
        "id": str(message.get("message_id") or f"message-{index}"),
        "author": {
            "id": str(author.get("id")) if author.get("id") is not None else None,
            "name": author.get("name") or "Unknown",
            "avatar_url": author.get("avatar_url"),
            "staff": bool(author.get("mod")),
            "role": kind,
        },
        "content": str(message.get("content") or ""),
        "timestamp": _iso_timestamp(message.get("timestamp")),
        "edited": bool(message.get("edited")),
        "kind": kind,
        "attachments": _normalize_attachments(message.get("attachments")),
    }


def _summarize_log(doc: dict) -> dict:
    messages = doc.get("messages") if isinstance(doc.get("messages"), list) else []
    visible = [m for m in messages if isinstance(m, dict) and _message_kind(m) in ("user", "staff")]
    last_visible = visible[-1] if visible else None
    last_any = next((m for m in reversed(messages) if isinstance(m, dict)), None)

    is_open = bool(doc.get("open"))
    snoozed = bool(doc.get("snoozed"))
    if not is_open:
        state = "closed"
    elif snoozed:
        state = "snoozed"
    elif last_visible is not None and _message_kind(last_visible) == "user":
        state = "awaiting_reply"
    elif last_visible is not None:
        state = "replied"
    else:
        state = "open"

    last_activity = None
    if last_any is not None:
        last_activity = _iso_timestamp(last_any.get("timestamp"))
    if last_activity is None:
        last_activity = _iso_timestamp(doc.get("closed_at") or doc.get("created_at"))

    preview_source = last_visible or last_any
    last_message = None
    if preview_source is not None:
        author = preview_source.get("author") or {}
        last_message = {
            "preview": _preview_text(preview_source),
            "author": author.get("name") or "Unknown",
            "kind": _message_kind(preview_source),
            "timestamp": _iso_timestamp(preview_source.get("timestamp")),
            "has_attachments": bool(preview_source.get("attachments")),
        }

    return {
        "key": str(doc.get("key") or doc.get("_id") or ""),
        "status": "open" if is_open else "closed",
        "state": state,
        "awaiting_reply": state == "awaiting_reply",
        "snoozed": snoozed,
        "recipient": _normalize_recipient(doc.get("recipient")),
        "title": doc.get("title"),
        "created_at": _iso_timestamp(doc.get("created_at")),
        "closed_at": _iso_timestamp(doc.get("closed_at")),
        "last_activity": last_activity,
        "waiting_since": (
            _iso_timestamp(last_visible.get("timestamp"))
            if state == "awaiting_reply" and last_visible is not None
            else None
        ),
        "last_message": last_message,
        "message_count": len(messages),
    }


def _normalize_ticket(doc: dict) -> dict:
    ticket = _summarize_log(doc)
    messages = doc.get("messages") if isinstance(doc.get("messages"), list) else []
    ticket["messages"] = [
        _normalize_message(message, index)
        for index, message in enumerate(messages)
        if isinstance(message, dict)
    ]
    closer = doc.get("closer") if isinstance(doc.get("closer"), dict) else None
    ticket["closer"] = (
        {
            "id": str(closer.get("id")) if closer.get("id") is not None else None,
            "name": closer.get("name") or "Unknown",
            "avatar_url": closer.get("avatar_url"),
        }
        if closer
        else None
    )
    ticket["close_message"] = doc.get("close_message")
    return ticket


class _WebRole:
    """Stand-in for the author's top role used by Modmail's footer helpers."""

    def __init__(self, name: str):
        self.name = name
        self.position = 1
        self.hoist = True

    def __str__(self) -> str:
        return self.name


class WebAuthor:
    """Minimal author object for agents that are not linked to a Discord member."""

    def __init__(self, name: str, *, user_id: int, avatar_url: str):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.discriminator = "0"
        self.bot = False
        self.mention = f"**{name}**"
        self.display_avatar = typing.cast(typing.Any, type("_Avatar", (), {"url": avatar_url})())
        self.avatar = self.display_avatar
        # Thread.send reads the top role for footers and anonymous tags. Without
        # this, get_top_role() raises AttributeError and the reply is reported as
        # undelivered even though the bot could send it.
        self.roles = (_WebRole(name),)

    def __str__(self) -> str:
        return self.display_name


class WebMessage:
    """Duck-typed stand-in for a ``discord.Message`` sent from the web inbox.

    ``Thread.send`` and ``Thread.reply`` only read a handful of message
    attributes. This proxy supplies those so web replies go through the exact
    same delivery, logging and formatting path as a Discord ``?reply``.
    """

    def __init__(
        self, *, author: typing.Any, channel: typing.Any, content: str, created_at: datetime, message_id: int
    ):
        self.id = message_id
        self.author = author
        self.channel = channel
        self.guild = getattr(channel, "guild", None)
        self.content = content
        self.created_at = created_at
        self.edited_at = None
        self.attachments: tuple = ()
        self.embeds: tuple = ()
        self.stickers: tuple = ()
        self.message_snapshots: tuple = ()
        self.reference = None
        self.type = discord.MessageType.default
        self.web_inbox = True

    async def delete(self) -> None:
        # There is no Discord command message to remove for web-originated replies.
        return None


def _require_permission(identity: WebIdentity, permission: str) -> None:
    if permission not in identity.permissions:
        raise ApiError(
            403,
            "permission_denied",
            f"This token does not have the '{permission}' permission.",
        )


def _validate_content(value: typing.Any) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "invalid_content", "'content' must be a string.")
    content = value.strip()
    if not content:
        raise ApiError(400, "empty_content", "Message content cannot be empty.")
    if len(content) > MAX_MESSAGE_LENGTH:
        raise ApiError(
            400,
            "content_too_long",
            f"Message content must be {MAX_MESSAGE_LENGTH} characters or fewer.",
        )
    return content


def _require_bool(data: dict, key: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ApiError(400, "invalid_field", f"'{key}' must be true or false.")
    return value


def _parse_int(value: typing.Any, *, default: int, minimum: int, maximum: int, name: str) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ApiError(400, "invalid_parameter", f"'{name}' must be an integer.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_parameter", f"'{name}' must be an integer.") from exc
    if number < minimum or number > maximum:
        raise ApiError(
            400,
            "invalid_parameter",
            f"'{name}' must be between {minimum} and {maximum}.",
        )
    return number


async def _resolve_author(bot: "ModmailBot", identity: WebIdentity) -> typing.Any:
    if identity.discord_user_id is not None:
        guild = bot.guild
        member = guild.get_member(identity.discord_user_id) if guild is not None else None
        if member is None and guild is not None:
            try:
                member = await guild.fetch_member(identity.discord_user_id)
            except (discord.NotFound, discord.HTTPException):
                member = None
        if member is None:
            raise ApiError(
                403,
                "member_not_found",
                f"The Discord member linked to token '{identity.name}' could not be found in the staff server.",
            )
        return member

    bot_user = getattr(bot, "user", None)
    avatar_url = ""
    if bot_user is not None and getattr(bot_user, "display_avatar", None) is not None:
        avatar_url = bot_user.display_avatar.url
    return WebAuthor(
        identity.name,
        user_id=getattr(bot_user, "id", 0) or 0,
        avatar_url=avatar_url,
    )


class WebInbox:
    """Ticket store access, reply logic and the aiohttp server lifecycle."""

    def __init__(self, bot: "ModmailBot", identities: list[WebIdentity] | None = None):
        self.bot = bot
        self._identities: list[WebIdentity] | None = list(identities) if identities is not None else None
        self._locks: dict[str, asyncio.Lock] = {}
        self._runner: aiohttp_web.AppRunner | None = None
        self._site: aiohttp_web.TCPSite | None = None
        self._bridge_worker: typing.Any = None

    @property
    def identities(self) -> list[WebIdentity]:
        return list(self._identities or [])

    @property
    def started(self) -> bool:
        return self._site is not None

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _get_log(self, key: str) -> dict | None:
        if not TICKET_KEY_RE.fullmatch(key or ""):
            return None
        guild_id = self.bot.guild_id
        if guild_id is None:
            return None
        return await self.bot.api.logs.find_one({"key": key, "guild_id": str(guild_id)})

    async def _require_log(self, key: str) -> dict:
        doc = await self._get_log(key)
        if doc is None:
            raise ApiError(404, "ticket_not_found", "No ticket with that key was found.")
        return doc

    async def _all_logs(self, query: dict) -> list[dict]:
        guild_id = self.bot.guild_id
        if guild_id is None:
            return []
        scoped = dict(query)
        scoped["guild_id"] = str(guild_id)
        docs = await self.bot.api.logs.find(scoped).to_list(None)
        return [doc for doc in docs if isinstance(doc, dict)]

    async def _resolve_thread(self, doc: dict) -> typing.Any:
        bot = self.bot
        channel = None
        raw_channel_id = doc.get("channel_id")
        if raw_channel_id not in (None, ""):
            try:
                channel = bot.get_channel(int(raw_channel_id))
            except (TypeError, ValueError):
                channel = None

        thread = None
        if channel is not None:
            try:
                thread = await bot.threads.find(channel=channel)
            except Exception:
                logger.warning(
                    "Failed to resolve thread from channel for ticket %s.", doc.get("key"), exc_info=True
                )
                thread = None
        if thread is None:
            recipient = doc.get("recipient") or {}
            try:
                thread = await bot.threads.find(recipient_id=int(recipient.get("id")))
            except Exception:
                logger.warning(
                    "Failed to resolve thread from recipient for ticket %s.", doc.get("key"), exc_info=True
                )
                thread = None

        if thread is None or getattr(thread, "cancelled", False):
            raise ApiError(
                409,
                "ticket_unavailable",
                "This ticket is not active in the bot right now. Its channel may be gone or still loading after a restart.",
            )
        if getattr(thread, "snoozed", False):
            raise ApiError(
                409,
                "ticket_snoozed",
                "This ticket is snoozed. Unsnooze it in Discord before replying or adding notes from the inbox.",
            )
        return thread

    @staticmethod
    def _matches_search(summary: dict, doc: dict, query: str) -> bool:
        haystack = [
            summary.get("key") or "",
            summary.get("title") or "",
            (summary.get("recipient") or {}).get("name") or "",
            (summary.get("last_message") or {}).get("preview") or "",
        ]
        for message in doc.get("messages") or []:
            if not isinstance(message, dict):
                continue
            haystack.append(str(message.get("content") or ""))
            haystack.append(str((message.get("author") or {}).get("name") or ""))
        return any(query in str(item).casefold() for item in haystack)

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
            pairs = [(doc, summary) for doc, summary in pairs if self._matches_search(summary, doc, search)]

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

    async def send_reply(
        self,
        identity: WebIdentity,
        key: str,
        *,
        content: typing.Any,
        anonymous: typing.Any = False,
        plain: typing.Any = False,
    ) -> dict:
        _require_permission(identity, "reply")
        content = _validate_content(content)
        if not isinstance(anonymous, bool) or not isinstance(plain, bool):
            raise ApiError(400, "invalid_field", "'anonymous' and 'plain' must be true or false.")

        async with self._lock_for(key):
            doc = await self._require_log(key)
            if not doc.get("open"):
                raise ApiError(
                    409,
                    "ticket_closed",
                    "This ticket is closed. The user needs to message the bot again to start a new thread.",
                )
            thread = await self._resolve_thread(doc)
            author = await _resolve_author(self.bot, identity)
            now = discord.utils.utcnow()
            message = WebMessage(
                author=author,
                channel=thread.channel,
                content=content,
                created_at=now,
                message_id=discord.utils.time_snowflake(now),
            )
            try:
                sent_to_user, thread_copy = await thread.reply(
                    message,
                    content,
                    anonymous=anonymous,
                    plain=plain,
                )
            except discord.Forbidden:
                logger.warning("Web reply by %s to ticket %s was forbidden by Discord.", identity.name, key)
                raise ApiError(
                    502,
                    "delivery_failed",
                    "Discord refused the reply. The user may have blocked the bot or disabled direct messages.",
                )
            except discord.NotFound:
                raise ApiError(
                    409,
                    "ticket_unavailable",
                    "The Discord ticket channel no longer exists.",
                )
            except discord.HTTPException as exc:
                logger.warning("Discord rejected web reply by %s to ticket %s: %s", identity.name, key, exc)
                raise ApiError(
                    502,
                    "delivery_failed",
                    "Discord rejected the reply. Check the bot logs and try again.",
                )
            except Exception:
                logger.exception(
                    "Unexpected error while sending web reply by %s to ticket %s.", identity.name, key
                )
                raise ApiError(
                    502,
                    "delivery_failed",
                    "The reply could not be confirmed as delivered. Refresh the ticket before retrying so you do not send it twice.",
                )

            if sent_to_user is None:
                raise ApiError(
                    502,
                    "delivery_failed",
                    "The reply was not delivered. The user may have blocked the bot or disabled direct messages.",
                )

            updated = await self._get_log(key)
            return {
                "ok": True,
                "delivered": True,
                "message_id": str(thread_copy.id) if thread_copy is not None else None,
                "ticket": _normalize_ticket(updated) if updated else None,
            }

    async def add_note(
        self,
        identity: WebIdentity,
        key: str,
        *,
        content: typing.Any,
        persistent: typing.Any = False,
    ) -> dict:
        _require_permission(identity, "note")
        content = _validate_content(content)
        if not isinstance(persistent, bool):
            raise ApiError(400, "invalid_field", "'persistent' must be true or false.")

        async with self._lock_for(key):
            doc = await self._require_log(key)
            if not doc.get("open"):
                raise ApiError(
                    409, "ticket_closed", "This ticket is closed. Notes can only be added to open tickets."
                )
            thread = await self._resolve_thread(doc)
            author = await _resolve_author(self.bot, identity)
            now = discord.utils.utcnow()
            message = WebMessage(
                author=author,
                channel=thread.channel,
                content=content,
                created_at=now,
                message_id=discord.utils.time_snowflake(now),
            )
            try:
                note_message = await thread.note(message, persistent=persistent)
            except discord.NotFound:
                raise ApiError(409, "ticket_unavailable", "The Discord ticket channel no longer exists.")
            except discord.HTTPException as exc:
                logger.warning("Discord rejected web note by %s on ticket %s: %s", identity.name, key, exc)
                raise ApiError(
                    502,
                    "note_failed",
                    "Discord rejected the internal note. Check the bot logs and try again.",
                )
            except Exception:
                logger.exception(
                    "Unexpected error while adding web note by %s to ticket %s.", identity.name, key
                )
                raise ApiError(
                    502,
                    "note_failed",
                    "The internal note could not be saved. Check the bot logs and try again.",
                )

            updated = await self._wait_for_message(key, getattr(note_message, "id", None))
            return {
                "ok": True,
                "message_id": str(note_message.id) if note_message is not None else None,
                "ticket": _normalize_ticket(updated) if updated else None,
            }

    async def _wait_for_message(self, key: str, message_id: typing.Any, timeout: float = 1.5) -> dict | None:
        """Thread.note logs in a background task; wait briefly for it to land."""
        deadline = asyncio.get_running_loop().time() + timeout
        updated = None
        while True:
            updated = await self._get_log(key)
            if updated and message_id is not None:
                messages = updated.get("messages") or []
                if any(
                    str(message.get("message_id")) == str(message_id)
                    for message in messages
                    if isinstance(message, dict)
                ):
                    return updated
            if asyncio.get_running_loop().time() >= deadline:
                return updated
            await asyncio.sleep(0.05)

    async def close_ticket(
        self,
        identity: WebIdentity,
        key: str,
        *,
        message: typing.Any = None,
        silent: typing.Any = False,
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

        async with self._lock_for(key):
            doc = await self._require_log(key)
            if not doc.get("open"):
                raise ApiError(409, "ticket_closed", "This ticket is already closed.")
            thread = await self._resolve_thread(doc)
            author = await _resolve_author(self.bot, identity)
            try:
                await thread.close(closer=author, silent=silent, message=message)
            except discord.NotFound:
                raise ApiError(409, "ticket_unavailable", "The Discord ticket channel no longer exists.")
            except discord.HTTPException as exc:
                logger.warning("Discord rejected web close by %s on ticket %s: %s", identity.name, key, exc)
                raise ApiError(
                    502,
                    "close_failed",
                    "Discord rejected the close request. Check the bot logs and try again.",
                )
            except Exception:
                logger.exception("Unexpected error while closing ticket %s from the web inbox.", key)
                updated = await self._get_log(key)
                if updated is not None and not updated.get("open"):
                    return {
                        "ok": True,
                        "ticket": _normalize_ticket(updated),
                        "warning": "The ticket closed, but Discord reported an error while cleaning up the channel. Check the bot logs.",
                    }
                raise ApiError(
                    502, "close_failed", "The ticket could not be closed. Check the bot logs and try again."
                )

            updated = await self._get_log(key)
            return {"ok": True, "ticket": _normalize_ticket(updated) if updated else None}

    async def start(self) -> None:
        """Start the aiohttp server and/or MongoDB bridge when enabled."""
        if self.bot.config.get("web_bridge_enabled") and self._bridge_worker is None:
            from core.web_bridge import WebBridgeWorker

            raw_poll = self.bot.config.get("web_bridge_poll_seconds")
            try:
                poll_seconds = 0.75 if raw_poll in (None, "") else float(raw_poll)
                if poll_seconds < 0.2 or poll_seconds > 30:
                    raise ValueError
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid WEB_BRIDGE_POLL_SECONDS=%r; falling back to 0.75s.", raw_poll
                )
                poll_seconds = 0.75
            self._bridge_worker = WebBridgeWorker(self, poll_seconds=poll_seconds)
            await self._bridge_worker.start()

        if self._site is not None:
            return
        if not self.bot.config.get("web_api_enabled"):
            if self._bridge_worker is None:
                logger.info("Web inbox is disabled (set WEB_API_ENABLED=true to turn it on).")
            return

        try:
            self._identities = parse_identities(self.bot.config.get("web_api_tokens"))
        except ValueError as exc:
            logger.error("Web inbox not started: %s", exc)
            return
        if not self._identities:
            logger.error(
                "Web inbox not started: WEB_API_ENABLED is true but WEB_API_TOKENS has no token entries. "
                "Generate one with scripts/create_web_token.py."
            )
            return

        host = str(self.bot.config.get("web_api_host") or "127.0.0.1")
        raw_port = self.bot.config.get("web_api_port")
        try:
            port = 8080 if raw_port in (None, "") else int(raw_port)
            if not 0 <= port <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            logger.error("Web inbox not started: WEB_API_PORT must be a number between 0 and 65535.")
            return

        app = create_app(self, self._identities)
        runner = aiohttp_web.AppRunner(app, access_log=None)
        await runner.setup()
        site = aiohttp_web.TCPSite(runner, host, port)
        try:
            await site.start()
        except OSError as exc:
            logger.error("Web inbox could not listen on %s:%s: %s", host, port, exc)
            await runner.cleanup()
            return

        self._runner = runner
        self._site = site
        logger.info(
            "Web inbox listening on http://%s:%s with %d API token(s) configured.",
            host,
            port,
            len(self._identities),
        )

    async def stop(self) -> None:
        if self._bridge_worker is not None:
            await self._bridge_worker.stop()
            self._bridge_worker = None
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None


def _authenticate(request: aiohttp_web.Request, identities: tuple[WebIdentity, ...]) -> WebIdentity:
    header = request.headers.get("Authorization", "")
    scheme, _, supplied = header.partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied:
        raise ApiError(401, "unauthorized", "Provide an agent token as 'Authorization: Bearer <token>'.")

    matched: WebIdentity | None = None
    for identity in identities:
        if hmac.compare_digest(supplied, identity.token):
            matched = identity
    if matched is None:
        raise ApiError(401, "unauthorized", "That agent token is not valid.")
    return matched


def _error_response(error: ApiError) -> aiohttp_web.Response:
    response = aiohttp_web.json_response(
        {"ok": False, "error": {"code": error.code, "message": error.message}},
        status=error.status,
    )
    if error.status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


async def _read_json(request: aiohttp_web.Request) -> dict:
    try:
        raw = await request.text()
    except aiohttp_web.HTTPRequestEntityTooLarge:
        raise ApiError(413, "body_too_large", "Request body is too large.")
    if not raw.strip():
        raise ApiError(400, "invalid_json", "Request body must be a JSON object.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "invalid_json", "Request body must be valid JSON.")
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json", "Request body must be a JSON object.")
    return data


def _serve_static(request: aiohttp_web.Request) -> aiohttp_web.Response:
    filename, content_type = STATIC_FILES[request.path]
    path = WEB_DIR / filename
    try:
        body = path.read_bytes()
    except OSError:
        raise ApiError(404, "not_found", "That page was not found.")
    return aiohttp_web.Response(
        body=body,
        headers={
            "Content-Type": content_type,
            "Cache-Control": "no-cache",
            "Content-Security-Policy": CONTENT_SECURITY_POLICY,
        },
    )


def create_app(inbox: WebInbox, identities: typing.Iterable[WebIdentity]) -> aiohttp_web.Application:
    """Build the aiohttp application. Kept separate from ``start`` for testing."""
    identity_tuple = tuple(identities)

    @aiohttp_web.middleware
    async def middleware(
        request: aiohttp_web.Request, handler: typing.Callable
    ) -> aiohttp_web.StreamResponse:
        try:
            if request.path.startswith("/api/"):
                request["identity"] = _authenticate(request, identity_tuple)
            response = await handler(request)
        except ApiError as exc:
            response = _error_response(exc)
        except aiohttp_web.HTTPException as exc:
            if not request.path.startswith("/api/"):
                raise
            if exc.status == 404:
                response = _error_response(ApiError(404, "not_found", "That API endpoint was not found."))
            elif exc.status == 405:
                response = _error_response(
                    ApiError(405, "method_not_allowed", "That HTTP method is not allowed for this endpoint.")
                )
            else:
                raise
        except Exception:
            logger.exception(
                "Unhandled error in web inbox while handling %s %s.", request.method, request.path
            )
            response = _error_response(ApiError(500, "internal_error", "Something went wrong on the server."))

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.path.startswith("/api/") or request.path == "/healthz":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app = aiohttp_web.Application(middlewares=[middleware], client_max_size=MAX_BODY_BYTES)
    app["inbox"] = inbox

    async def health(_: aiohttp_web.Request) -> aiohttp_web.Response:
        is_ready = getattr(inbox.bot, "is_ready", None)
        ready = bool(is_ready()) if callable(is_ready) else False
        return aiohttp_web.json_response({"ok": True, "status": "ok", "discord_ready": ready})

    async def me(request: aiohttp_web.Request) -> aiohttp_web.Response:
        identity: WebIdentity = request["identity"]
        return aiohttp_web.json_response({"ok": True, "identity": identity.public()})

    async def list_tickets(request: aiohttp_web.Request) -> aiohttp_web.Response:
        result = await inbox.list_tickets(
            status=request.query.get("status", "open"),
            q=request.query.get("q", ""),
            limit=request.query.get("limit"),
            offset=request.query.get("offset"),
        )
        return aiohttp_web.json_response(result)

    async def get_ticket(request: aiohttp_web.Request) -> aiohttp_web.Response:
        result = await inbox.get_ticket(request.match_info["key"])
        return aiohttp_web.json_response(result)

    async def reply(request: aiohttp_web.Request) -> aiohttp_web.Response:
        identity: WebIdentity = request["identity"]
        data = await _read_json(request)
        result = await inbox.send_reply(
            identity,
            request.match_info["key"],
            content=data.get("content"),
            anonymous=_require_bool(data, "anonymous"),
            plain=_require_bool(data, "plain"),
        )
        return aiohttp_web.json_response(result, status=201)

    async def note(request: aiohttp_web.Request) -> aiohttp_web.Response:
        identity: WebIdentity = request["identity"]
        data = await _read_json(request)
        result = await inbox.add_note(
            identity,
            request.match_info["key"],
            content=data.get("content"),
            persistent=_require_bool(data, "persistent"),
        )
        return aiohttp_web.json_response(result, status=201)

    async def close(request: aiohttp_web.Request) -> aiohttp_web.Response:
        identity: WebIdentity = request["identity"]
        data = await _read_json(request)
        result = await inbox.close_ticket(
            identity,
            request.match_info["key"],
            message=data.get("message"),
            silent=_require_bool(data, "silent"),
        )
        return aiohttp_web.json_response(result)

    async def static(request: aiohttp_web.Request) -> aiohttp_web.Response:
        return _serve_static(request)

    app.router.add_get("/healthz", health)
    app.router.add_get("/api/v1/me", me)
    app.router.add_get("/api/v1/tickets", list_tickets)
    app.router.add_get("/api/v1/tickets/{key}", get_ticket)
    app.router.add_post("/api/v1/tickets/{key}/reply", reply)
    app.router.add_post("/api/v1/tickets/{key}/notes", note)
    app.router.add_post("/api/v1/tickets/{key}/close", close)
    for path in STATIC_FILES:
        app.router.add_get(path, static)

    return app
