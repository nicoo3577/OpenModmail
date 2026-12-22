"""Tests for the MongoDB split-hosting bridge (core.web_bridge)."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from pymongo import ReturnDocument

from core.web_bridge import (
    ACTIONS_COLLECTION,
    STATUS_COLLECTION,
    RemoteWebInbox,
    WebBridgeWorker,
)
from core.web_inbox import ApiError, WebIdentity


def _matches(doc: dict, filt: dict) -> bool:
    for key, expected in filt.items():
        if key not in doc:
            return False
        actual = doc[key]
        if isinstance(expected, dict):
            for op, val in expected.items():
                if op == "$in":
                    if actual not in val:
                        return False
                elif op == "$lt":
                    if actual is None or actual >= val:
                        return False
                else:
                    raise NotImplementedError(op)
        else:
            if actual != expected:
                return False
    return True


class _FakeCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs

    async def to_list(self, _length=None) -> list[dict]:
        return [dict(d) for d in self._docs]


class _FakeCollection:
    def __init__(self, docs: list[dict] | None = None):
        self.docs: list[dict] = list(docs or [])

    def find(self, query: dict) -> _FakeCursor:
        return _FakeCursor([d for d in self.docs if _matches(d, query)])

    async def find_one(self, query: dict) -> dict | None:
        for d in self.docs:
            if _matches(d, query):
                return dict(d)
        return None

    async def insert_one(self, doc: dict) -> None:
        self.docs.append(dict(doc))

    async def update_one(self, query: dict, update: dict, upsert: bool = False) -> None:
        for d in self.docs:
            if _matches(d, query):
                if "$set" in update:
                    d.update(update["$set"])
                return
        if upsert:
            new_doc = dict(query)
            if "$set" in update:
                new_doc.update(update["$set"])
            self.docs.append(new_doc)

    async def find_one_and_update(
        self,
        query: dict,
        update: dict,
        sort=None,
        return_document=None,
    ) -> dict | None:
        candidates = [d for d in self.docs if _matches(d, query)]
        if not candidates:
            return None
        if sort:
            key, direction = sort[0]
            candidates.sort(key=lambda d: d.get(key), reverse=(direction < 0))
        target = candidates[0]
        before = dict(target)
        if "$set" in update:
            target.update(update["$set"])
        return dict(target) if return_document == ReturnDocument.AFTER else before

    async def delete_many(self, query: dict) -> None:
        self.docs = [d for d in self.docs if not _matches(d, query)]


class _FakeDB:
    def __init__(self, logs: list[dict] | None = None):
        self.logs = _FakeCollection(logs)
        self._extra: dict[str, _FakeCollection] = {
            ACTIONS_COLLECTION: _FakeCollection(),
            STATUS_COLLECTION: _FakeCollection(),
        }

    def __getitem__(self, name: str) -> _FakeCollection:
        if name not in self._extra:
            self._extra[name] = _FakeCollection()
        return self._extra[name]


class _FakeLocalInbox:
    def __init__(self, db: _FakeDB, guild_id: str):
        self.calls: list[tuple] = []
        self.fail_with: ApiError | None = None
        self.bot = SimpleNamespace(
            guild_id=int(guild_id),
            api=SimpleNamespace(db=db),
            is_ready=lambda: True,
        )

    async def send_reply(self, identity, key, *, content, anonymous, plain):
        self.calls.append(("reply", identity, key, content, anonymous, plain))
        if self.fail_with:
            raise self.fail_with
        return {"ok": True, "message_id": "101", "ticket": {"key": key}}

    async def add_note(self, identity, key, *, content, persistent):
        self.calls.append(("note", identity, key, content, persistent))
        if self.fail_with:
            raise self.fail_with
        return {"ok": True, "message_id": "102", "ticket": {"key": key}}

    async def close_ticket(self, identity, key, *, message, silent):
        self.calls.append(("close", identity, key, message, silent))
        if self.fail_with:
            raise self.fail_with
        return {"ok": True, "ticket": {"key": key, "open": False}}


SAMPLE_LOG = {
    "key": "abc123",
    "guild_id": "42",
    "channel_id": "999",
    "open": True,
    "created_at": "2026-12-22T01:00:00+00:00",
    "recipient": {"id": "7", "name": "Alice", "avatar_url": ""},
    "messages": [
        {
            "message_id": "1",
            "timestamp": "2026-12-22T01:00:00+00:00",
            "type": "thread_message",
            "content": "Need help please",
            "author": {"id": "7", "name": "Alice", "mod": False},
            "attachments": [],
        }
    ],
}


class WebBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_and_get_ticket_scoped_to_guild(self):
        other = dict(SAMPLE_LOG, key="other1", guild_id="99")
        db = _FakeDB([SAMPLE_LOG, other])
        remote = RemoteWebInbox(db, "42")

        listed = await remote.list_tickets(status="open")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["tickets"][0]["key"], "abc123")

        detail = await remote.get_ticket("abc123")
        self.assertEqual(detail["ticket"]["recipient"]["name"], "Alice")

        with self.assertRaises(ApiError) as ctx:
            await remote.get_ticket("other1")
        self.assertEqual(ctx.exception.code, "ticket_not_found")

    async def test_reply_note_and_close_round_trip(self):
        db = _FakeDB([SAMPLE_LOG])
        local = _FakeLocalInbox(db, "42")
        worker = WebBridgeWorker(local, poll_seconds=0.05)  # type: ignore[arg-type]
        remote = RemoteWebInbox(db, "42", action_timeout=3.0, poll_interval=0.02)
        ident = WebIdentity(
            name="agent",
            token="super-secret-token-value",
            discord_user_id=555,
            permissions=frozenset({"reply", "note", "close"}),
        )

        async def pump():
            for _ in range(3):
                while not await worker.process_one(db, "42"):
                    await asyncio.sleep(0.01)

        task = asyncio.create_task(pump())
        try:
            r1 = await remote.send_reply(ident, "abc123", content="On it!", anonymous=True, plain=False)
            self.assertEqual(r1["message_id"], "101")
            r2 = await remote.add_note(ident, "abc123", content="Checking logs", persistent=True)
            self.assertEqual(r2["message_id"], "102")
            r3 = await remote.close_ticket(ident, "abc123", message="All set", silent=False)
            self.assertFalse(r3["ticket"]["open"])
        finally:
            await task

        # Ensure bearer token is never persisted in MongoDB.
        for action_doc in db[ACTIONS_COLLECTION].docs:
            self.assertNotIn("super-secret-token-value", repr(action_doc))
        self.assertEqual([c[0] for c in local.calls], ["reply", "note", "close"])
        # Identity forwarded cleanly without token.
        self.assertEqual(local.calls[0][1].token, "")
        self.assertEqual(local.calls[0][1].discord_user_id, 555)
        self.assertTrue(local.calls[0][4])  # anonymous=True

    async def test_error_propagates_from_bot(self):
        db = _FakeDB([SAMPLE_LOG])
        local = _FakeLocalInbox(db, "42")
        local.fail_with = ApiError(409, "ticket_closed", "Already closed.")
        worker = WebBridgeWorker(local, poll_seconds=0.05)  # type: ignore[arg-type]
        remote = RemoteWebInbox(db, "42", action_timeout=2.0, poll_interval=0.02)
        ident = WebIdentity(name="agent", token="secret-1234567890", permissions=frozenset({"reply"}))

        async def pump():
            while not await worker.process_one(db, "42"):
                await asyncio.sleep(0.01)

        task = asyncio.create_task(pump())
        try:
            with self.assertRaises(ApiError) as ctx:
                await remote.send_reply(ident, "abc123", content="Hi")
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "ticket_closed")
        finally:
            await task

    async def test_expired_action_is_rejected(self):
        db = _FakeDB([SAMPLE_LOG])
        local = _FakeLocalInbox(db, "42")
        worker = WebBridgeWorker(local, poll_seconds=0.05)  # type: ignore[arg-type]
        await db[ACTIONS_COLLECTION].insert_one(
            {
                "_id": "stale1",
                "guild_id": "42",
                "action": "reply",
                "key": "abc123",
                "identity": {"name": "agent", "discord_user_id": None, "permissions": ["reply"]},
                "payload": {"content": "Too late"},
                "status": "pending",
                "created_at": datetime.now(timezone.utc) - timedelta(seconds=120),
            }
        )
        processed = await worker.process_one(db, "42")
        self.assertTrue(processed)
        self.assertEqual(local.calls, [])
        doc = await db[ACTIONS_COLLECTION].find_one({"_id": "stale1"})
        self.assertEqual(doc["status"], "error")
        self.assertEqual(doc["error"]["code"], "action_expired")

    async def test_heartbeat_freshness(self):
        db = _FakeDB()
        local = _FakeLocalInbox(db, "42")
        worker = WebBridgeWorker(local, poll_seconds=0.05)  # type: ignore[arg-type]
        remote = RemoteWebInbox(db, "42")

        self.assertFalse(await remote.refresh_status())
        await worker._write_heartbeat(db, "42", ready=True)
        self.assertTrue(await remote.refresh_status())

        await db[STATUS_COLLECTION].update_one(
            {"_id": "bot:42"},
            {"$set": {"updated_at": datetime.now(timezone.utc) - timedelta(seconds=60)}},
        )
        self.assertFalse(await remote.refresh_status())

    async def test_permission_checked_locally_before_queueing(self):
        db = _FakeDB([SAMPLE_LOG])
        remote = RemoteWebInbox(db, "42")
        ident = WebIdentity(name="reader", token="secret-1234567890", permissions=frozenset({"note"}))
        with self.assertRaises(ApiError) as ctx:
            await remote.send_reply(ident, "abc123", content="Nope")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(db[ACTIONS_COLLECTION].docs, [])


if __name__ == "__main__":
    unittest.main()
