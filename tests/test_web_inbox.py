import itertools
import json
import unittest
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from core.web_inbox import (
    WebAuthor,
    WebIdentity,
    WebInbox,
    WebMessage,
    create_app,
    parse_identities,
)

GUILD_ID = 111
BOT_ID = 999
CHANNEL_ID = 555

AGENT_TOKEN = "agent-token-0123456789abcdef"
MOD_TOKEN = "mod-token-0123456789abcdef"
NOTER_TOKEN = "noter-token-0123456789abcdef"
REPLIER_TOKEN = "replier-token-0123456789abcdef"

DEFAULT_IDENTITIES = [
    WebIdentity(name="agent", token=AGENT_TOKEN, permissions=frozenset({"reply", "note"})),
    WebIdentity(
        name="mod",
        token=MOD_TOKEN,
        discord_user_id=501,
        permissions=frozenset({"reply", "note", "close"}),
    ),
    WebIdentity(name="noter", token=NOTER_TOKEN, permissions=frozenset({"note"})),
    WebIdentity(name="replier", token=REPLIER_TOKEN, permissions=frozenset({"reply"})),
]

_counter = itertools.count(1)


def make_msg(
    content,
    *,
    author="Pat",
    author_id="1001",
    mod=False,
    type_="thread_message",
    ts="2026-12-20 10:01:00+00:00",
    message_id=None,
    attachments=None,
    edited=False,
):
    return {
        "timestamp": ts,
        "message_id": message_id or str(next(_counter)),
        "author": {
            "id": author_id,
            "name": author,
            "discriminator": "0",
            "avatar_url": "https://cdn.example/avatar.png",
            "mod": mod,
        },
        "content": content,
        "type": type_,
        "attachments": attachments or [],
        "messageReference": None,
        "messageSnapshots": [],
        "edited": edited,
    }


def make_doc(key, *, open=True, recipient_id="1001", recipient_name="Pat", messages=None, **extra):
    doc = {
        "_id": key,
        "key": key,
        "open": open,
        "created_at": "2026-12-20 10:00:00+00:00",
        "closed_at": None,
        "channel_id": str(CHANNEL_ID),
        "guild_id": str(GUILD_ID),
        "recipient": {
            "id": recipient_id,
            "name": recipient_name,
            "discriminator": "0",
            "avatar_url": None,
            "mod": False,
        },
        "messages": list(messages or []),
    }
    doc.update(extra)
    return doc


class FakeAvatar:
    url = "https://cdn.example/bot-avatar.png"


class FakeUser:
    def __init__(self, user_id, name):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.discriminator = "0"
        self.display_avatar = FakeAvatar()
        self.bot = False

    def __str__(self):
        return self.name


class FakeMember(FakeUser):
    def __init__(self, user_id, name):
        super().__init__(user_id, name)
        self.mention = f"<@{user_id}>"
        self.roles = [SimpleNamespace(position=1, hoist=True, name="Staff")]


class FakeGuild:
    def __init__(self, members):
        self._members = {member.id: member for member in members}

    def get_member(self, user_id):
        return self._members.get(user_id)

    async def fetch_member(self, user_id):
        return self._members.get(user_id)


class FakeChannel:
    def __init__(self, channel_id, guild=None):
        self.id = channel_id
        self.guild = guild


class FakeSentMessage:
    def __init__(self, message_id):
        self.id = message_id


class FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs)


class FakeLogs:
    def __init__(self, docs):
        self.docs = docs

    @staticmethod
    def _matches(doc, query):
        return all(doc.get(key) == value for key, value in query.items())

    def find(self, query):
        return FakeCursor([doc for doc in self.docs if self._matches(doc, query)])

    async def find_one(self, query):
        return next((doc for doc in self.docs if self._matches(doc, query)), None)


class FakeThreadManager:
    def __init__(self, bot):
        self.bot = bot
        self.by_channel = {}
        self.by_recipient = {}
        self.calls = []

    async def find(self, *, recipient=None, channel=None, recipient_id=None):
        self.calls.append({"channel": channel, "recipient_id": recipient_id})
        if channel is not None:
            return self.by_channel.get(channel.id)
        return self.by_recipient.get(recipient_id)


class FakeThread:
    def __init__(self, bot, doc, channel):
        self.bot = bot
        self.doc = doc
        self.channel = channel
        self.snoozed = False
        self.cancelled = False
        self.reply_calls = []
        self.note_calls = []
        self.close_calls = []

    async def reply(self, message, content=None, anonymous=False, plain=False):
        self.reply_calls.append(
            {
                "message": message,
                "content": content,
                "anonymous": anonymous,
                "plain": plain,
            }
        )
        if self.bot.reply_error is not None:
            raise self.bot.reply_error
        if self.bot.reply_returns_none:
            return (None, FakeSentMessage(999))
        message_id = str(1001 + len(self.reply_calls))
        self.doc["messages"].append(
            make_msg(
                message.content,
                author=message.author.name,
                author_id=str(message.author.id),
                mod=True,
                type_="anonymous" if anonymous else "thread_message",
                message_id=message_id,
            )
        )
        return ([FakeSentMessage(1001)], FakeSentMessage(int(message_id)))

    async def note(self, message, persistent=False):
        self.note_calls.append({"message": message, "persistent": persistent})
        if self.bot.note_error is not None:
            raise self.bot.note_error
        message_id = str(2002 + len(self.note_calls))
        self.doc["messages"].append(
            make_msg(
                message.content,
                author=message.author.name,
                author_id=str(message.author.id),
                mod=True,
                type_="note",
                message_id=message_id,
            )
        )
        return FakeSentMessage(int(message_id))

    async def close(
        self, *, closer, after=0, silent=False, delete_channel=True, message=None, auto_close=False
    ):
        self.close_calls.append(
            {
                "closer": closer,
                "after": after,
                "silent": silent,
                "delete_channel": delete_channel,
                "message": message,
            }
        )
        if self.bot.close_error is not None:
            if self.bot.close_error_after_commit:
                self.doc["open"] = False
                self.doc["closed_at"] = "2026-12-20 12:00:00+00:00"
            raise self.bot.close_error
        self.doc["open"] = False
        self.doc["closed_at"] = "2026-12-20 12:00:00+00:00"
        self.doc["closer"] = {
            "id": str(closer.id),
            "name": closer.name,
            "discriminator": "0",
            "avatar_url": closer.display_avatar.url,
            "mod": True,
        }
        self.doc["close_message"] = message


class FakeBot:
    def __init__(self, docs):
        self.guild_id = GUILD_ID
        self.guild = FakeGuild([FakeMember(501, "Alice Mod"), FakeMember(502, "Bob Mod")])
        self.user = FakeUser(BOT_ID, "ModmailBot")
        self.api = SimpleNamespace(logs=FakeLogs(docs))
        self.threads = FakeThreadManager(self)
        self._channels = {}
        self.reply_error = None
        self.note_error = None
        self.close_error = None
        self.close_error_after_commit = False
        self.reply_returns_none = False
        self.config = {}

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    def is_ready(self):
        return True


class WebInboxApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = None
        self.bot = None
        self.inbox = None

    async def asyncTearDown(self):
        if self.client is not None:
            await self.client.close()

    async def start(self, docs, identities=None):
        self.bot = FakeBot(docs)
        identities = list(identities or DEFAULT_IDENTITIES)
        self.inbox = WebInbox(self.bot, identities=identities)
        app = create_app(self.inbox, identities)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    def attach_thread(self, doc, channel_id=None):
        channel = FakeChannel(int(channel_id or doc["channel_id"]), guild=self.bot.guild)
        self.bot._channels[channel.id] = channel
        thread = FakeThread(self.bot, doc, channel)
        self.bot.threads.by_channel[channel.id] = thread
        self.bot.threads.by_recipient[int(doc["recipient"]["id"])] = thread
        return thread

    @staticmethod
    def auth(token):
        return {"Authorization": f"Bearer {token}"}

    async def get(self, path, token=None):
        headers = self.auth(token) if token else {}
        async with self.client.get(path, headers=headers) as response:
            text = await response.text()
            return response, text

    async def post(self, path, token=None, body=None, raw=None):
        headers = self.auth(token) if token else {}
        if body is not None:
            async with self.client.post(path, headers=headers, json=body) as response:
                text = await response.text()
                return response, text
        async with self.client.post(path, headers=headers, data=raw) as response:
            text = await response.text()
            return response, text

    # ---------- auth ----------

    async def test_health_and_auth(self):
        await self.start([make_doc("t1")])

        response, text = await self.get("/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(text)["status"], "ok")

        response, text = await self.get("/api/v1/tickets")
        self.assertEqual(response.status, 401)
        self.assertEqual(response.headers.get("WWW-Authenticate"), "Bearer")
        self.assertEqual(json.loads(text)["error"]["code"], "unauthorized")

        response, text = await self.get("/api/v1/tickets", token="wrong-token-0123456789abcdef")
        self.assertEqual(response.status, 401)

        response, text = await self.get("/api/v1/tickets", token=AGENT_TOKEN)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertTrue(json.loads(text)["ok"])

        response, text = await self.get("/api/v1/me", token=MOD_TOKEN)
        self.assertEqual(response.status, 200)
        identity = json.loads(text)["identity"]
        self.assertEqual(identity["name"], "mod")
        self.assertEqual(identity["discord_user_id"], 501)
        self.assertEqual(identity["permissions"], ["close", "note", "reply"])
        self.assertNotIn(MOD_TOKEN, text)

    # ---------- listing ----------

    async def test_list_states_awaiting_reply_and_notes(self):
        awaiting = make_doc(
            "await1",
            recipient_name="Pat",
            messages=[
                make_msg("Hi there", ts="2026-12-20 10:01:00+00:00"),
                make_msg(
                    "Hello Pat", author="Alice", author_id="501", mod=True, ts="2026-12-20 10:02:00+00:00"
                ),
                make_msg("Still broken", ts="2026-12-20 10:05:00+00:00"),
                make_msg(
                    "Looking into it",
                    author="Alice",
                    author_id="501",
                    mod=True,
                    type_="note",
                    ts="2026-12-20 10:06:00+00:00",
                ),
            ],
        )
        awaiting_internal = make_doc(
            "await2",
            recipient_id="1002",
            recipient_name="Sam",
            messages=[
                make_msg("Anyone there?", author="Sam", author_id="1002", ts="2026-12-20 10:03:00+00:00"),
                make_msg(
                    "I will take this",
                    author="Alice",
                    author_id="501",
                    mod=True,
                    type_="internal",
                    ts="2026-12-20 10:04:00+00:00",
                ),
            ],
        )
        replied = make_doc(
            "replied1",
            recipient_id="1003",
            recipient_name="Lee",
            messages=[
                make_msg("Question", author="Lee", author_id="1003", ts="2026-12-20 09:00:00+00:00"),
                make_msg("Answer", author="Bob", author_id="502", mod=True, ts="2026-12-20 09:30:00+00:00"),
            ],
        )
        snoozed = make_doc(
            "snoozed1",
            recipient_id="1004",
            recipient_name="Noor",
            snoozed=True,
            messages=[make_msg("Waiting", author="Noor", author_id="1004", ts="2026-12-20 08:00:00+00:00")],
        )
        closed = make_doc(
            "closed1",
            recipient_id="1005",
            recipient_name="Kai",
            open=False,
            closed_at="2026-12-19 12:00:00+00:00",
            closer={"id": "501", "name": "Alice Mod", "avatar_url": None, "mod": True},
            messages=[make_msg("Old issue", author="Kai", author_id="1005", ts="2026-12-19 11:00:00+00:00")],
        )
        empty = make_doc("empty1", recipient_id="1006", recipient_name="Empty")
        other_guild = make_doc(
            "other1",
            recipient_id="1007",
            recipient_name="Elsewhere",
            guild_id="222",
            messages=[make_msg("Not ours", author="Elsewhere", author_id="1007")],
        )
        await self.start([awaiting, awaiting_internal, replied, snoozed, closed, empty, other_guild])

        response, text = await self.get("/api/v1/tickets?status=awaiting_reply", token=AGENT_TOKEN)
        self.assertEqual(response.status, 200)
        data = json.loads(text)
        self.assertEqual(data["total"], 2)
        self.assertEqual({ticket["key"] for ticket in data["tickets"]}, {"await1", "await2"})
        first = next(ticket for ticket in data["tickets"] if ticket["key"] == "await1")
        self.assertTrue(first["awaiting_reply"])
        self.assertEqual(first["state"], "awaiting_reply")
        self.assertEqual(first["recipient"]["name"], "Pat")
        self.assertEqual(first["last_message"]["preview"], "Still broken")
        self.assertEqual(first["waiting_since"], "2026-12-20T10:05:00+00:00")
        self.assertEqual(first["last_activity"], "2026-12-20T10:06:00+00:00")
        self.assertNotIn("messages", first)

        response, text = await self.get("/api/v1/tickets?status=open", token=AGENT_TOKEN)
        data = json.loads(text)
        states = {ticket["key"]: ticket["state"] for ticket in data["tickets"]}
        self.assertEqual(
            states,
            {
                "await1": "awaiting_reply",
                "await2": "awaiting_reply",
                "replied1": "replied",
                "snoozed1": "snoozed",
                "empty1": "open",
            },
        )
        self.assertNotIn("closed1", states)
        self.assertNotIn("other1", states)
        # Newest activity first.
        self.assertEqual(data["tickets"][0]["key"], "await1")

        response, text = await self.get("/api/v1/tickets?status=closed", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["closed1"])
        self.assertEqual(data["tickets"][0]["state"], "closed")
        self.assertEqual(data["tickets"][0]["closed_at"], "2026-12-19T12:00:00+00:00")

        response, text = await self.get("/api/v1/tickets?status=all", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual(data["total"], 6)
        self.assertNotIn("other1", {ticket["key"] for ticket in data["tickets"]})

    async def test_search_pagination_and_invalid_parameters(self):
        docs = [
            make_doc(
                "refund1",
                recipient_id="2001",
                recipient_name="Alice Customer",
                messages=[
                    make_msg(
                        "I need a refund for order 42",
                        author="Alice Customer",
                        author_id="2001",
                        ts="2026-12-20 12:00:00+00:00",
                    )
                ],
            ),
            make_doc(
                "billing2",
                recipient_id="2002",
                recipient_name="Bob Customer",
                title="Billing question",
                messages=[
                    make_msg(
                        "Why was I charged twice?",
                        author="Bob Customer",
                        author_id="2002",
                        ts="2026-12-20 11:00:00+00:00",
                    )
                ],
            ),
            make_doc(
                "shipping3",
                recipient_id="2003",
                recipient_name="Chen Customer",
                messages=[
                    make_msg(
                        "Where is my parcel?",
                        author="Chen Customer",
                        author_id="2003",
                        ts="2026-12-20 10:00:00+00:00",
                    )
                ],
            ),
        ]
        await self.start(docs)

        response, text = await self.get("/api/v1/tickets?status=open&q=refund", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["refund1"])

        response, text = await self.get("/api/v1/tickets?status=open&q=alice", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["refund1"])

        response, text = await self.get("/api/v1/tickets?status=open&q=billing", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["billing2"])

        response, text = await self.get("/api/v1/tickets?status=open&q=parcel", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["shipping3"])

        response, text = await self.get("/api/v1/tickets?status=open&limit=2&offset=0", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["refund1", "billing2"])
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["limit"], 2)

        response, text = await self.get("/api/v1/tickets?status=open&limit=2&offset=2", token=AGENT_TOKEN)
        data = json.loads(text)
        self.assertEqual([ticket["key"] for ticket in data["tickets"]], ["shipping3"])

        for query, expected_code in (
            ("status=banana", "invalid_status"),
            ("status=open&limit=0", "invalid_parameter"),
            ("status=open&limit=101", "invalid_parameter"),
            ("status=open&limit=abc", "invalid_parameter"),
            ("status=open&offset=-1", "invalid_parameter"),
        ):
            response, text = await self.get(f"/api/v1/tickets?{query}", token=AGENT_TOKEN)
            self.assertEqual(response.status, 400, query)
            self.assertEqual(json.loads(text)["error"]["code"], expected_code, query)

    # ---------- ticket detail ----------

    async def test_ticket_detail_normalization(self):
        doc = make_doc(
            "detail1",
            recipient_name="Pat",
            title="Refund",
            messages=[
                make_msg(
                    "See attached",
                    ts="2026-12-20 10:01:00+00:00",
                    attachments=[
                        {
                            "id": 7,
                            "filename": "receipt.png",
                            "url": "https://cdn.discordapp.com/attachments/1/2/receipt.png",
                            "content_type": "image/png",
                            "size": 1234,
                            "is_image": True,
                            "s3": {"archived": True},
                        },
                        {
                            "id": 8,
                            "filename": "sneaky.txt",
                            "url": "javascript:alert(1)",
                            "content_type": "text/plain",
                            "size": 5,
                            "is_image": False,
                        },
                    ],
                ),
                make_msg(
                    "We are on it",
                    author="Alice Mod",
                    author_id="501",
                    mod=True,
                    type_="anonymous",
                    ts="2026-12-20T10:02:00Z",
                    edited=True,
                ),
                make_msg(
                    "Internal note",
                    author="Alice Mod",
                    author_id="501",
                    mod=True,
                    type_="note",
                    ts="2026-12-20 10:03:00+00:00",
                ),
                make_msg(
                    "Staff chat",
                    author="Bob Mod",
                    author_id="502",
                    mod=True,
                    type_="internal",
                    ts="2026-12-20 10:04:00+00:00",
                ),
            ],
        )
        await self.start([doc])

        response, text = await self.get("/api/v1/tickets/detail1", token=AGENT_TOKEN)
        self.assertEqual(response.status, 200)
        ticket = json.loads(text)["ticket"]
        self.assertEqual(ticket["key"], "detail1")
        self.assertEqual(ticket["title"], "Refund")
        self.assertEqual(
            [message["kind"] for message in ticket["messages"]], ["user", "staff", "note", "internal"]
        )
        self.assertEqual(
            [message["author"]["role"] for message in ticket["messages"]],
            ["user", "staff", "note", "internal"],
        )
        self.assertEqual(ticket["messages"][1]["author"]["name"], "Alice Mod")
        self.assertTrue(ticket["messages"][1]["author"]["staff"])
        self.assertEqual(ticket["messages"][1]["timestamp"], "2026-12-20T10:02:00+00:00")
        self.assertTrue(ticket["messages"][1]["edited"])
        self.assertEqual(ticket["messages"][0]["timestamp"], "2026-12-20T10:01:00+00:00")
        first_attachment, second_attachment = ticket["messages"][0]["attachments"]
        self.assertEqual(first_attachment["filename"], "receipt.png")
        self.assertEqual(first_attachment["url"], "https://cdn.discordapp.com/attachments/1/2/receipt.png")
        self.assertTrue(first_attachment["archived"])
        self.assertIsNone(second_attachment["url"])
        self.assertFalse(second_attachment["archived"])
        self.assertNotIn(AGENT_TOKEN, text)

        response, text = await self.get("/api/v1/tickets/missing", token=AGENT_TOKEN)
        self.assertEqual(response.status, 404)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_not_found")

        response, text = await self.get("/api/v1/tickets/bad!key", token=AGENT_TOKEN)
        self.assertEqual(response.status, 404)

    # ---------- replies ----------

    async def test_reply_as_linked_member(self):
        doc = make_doc("t1", messages=[make_msg("Help me")])
        await self.start([doc])
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/reply",
            token=MOD_TOKEN,
            body={"content": "  Hello Pat, sorted!  ", "anonymous": False, "plain": True},
        )
        self.assertEqual(response.status, 201, text)
        data = json.loads(text)
        self.assertTrue(data["ok"])
        self.assertTrue(data["delivered"])
        self.assertEqual(data["message_id"], "1002")
        self.assertEqual(len(thread.reply_calls), 1)
        call = thread.reply_calls[0]
        message = call["message"]
        self.assertIsInstance(message, WebMessage)
        self.assertEqual(call["content"], "Hello Pat, sorted!")
        self.assertEqual(call["anonymous"], False)
        self.assertEqual(call["plain"], True)
        self.assertIsInstance(message.author, FakeMember)
        self.assertEqual(message.author.id, 501)
        self.assertIs(message.channel, thread.channel)
        self.assertIsNotNone(message.created_at.tzinfo)
        self.assertEqual(message.attachments, ())
        self.assertEqual(message.embeds, ())
        self.assertEqual(message.stickers, ())
        self.assertEqual(message.message_snapshots, ())
        self.assertIsNone(message.reference)
        self.assertIsNone(await message.delete())

        last = data["ticket"]["messages"][-1]
        self.assertEqual(last["kind"], "staff")
        self.assertEqual(last["author"]["name"], "Alice Mod")
        self.assertEqual(last["content"], "Hello Pat, sorted!")
        self.assertEqual(data["ticket"]["state"], "replied")
        self.assertFalse(data["ticket"]["awaiting_reply"])
        self.assertNotIn(MOD_TOKEN, text)

    async def test_reply_as_unlinked_agent_uses_synthetic_author(self):
        doc = make_doc("t1", messages=[make_msg("Hello?")])
        await self.start([doc])
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/reply",
            token=AGENT_TOKEN,
            body={"content": "Hi, I can help with that.", "anonymous": True},
        )
        self.assertEqual(response.status, 201, text)
        data = json.loads(text)
        call = thread.reply_calls[0]
        message = call["message"]
        self.assertIsInstance(message.author, WebAuthor)
        self.assertEqual(message.author.name, "agent")
        self.assertEqual(message.author.id, BOT_ID)
        self.assertEqual(str(message.author), "agent")
        self.assertEqual(message.author.mention, "**agent**")
        self.assertEqual(message.author.display_avatar.url, "https://cdn.example/bot-avatar.png")
        self.assertTrue(call["anonymous"])
        self.assertFalse(call["plain"])
        self.assertEqual(call["content"], "Hi, I can help with that.")
        last = data["ticket"]["messages"][-1]
        self.assertEqual(last["kind"], "staff")
        self.assertEqual(last["author"]["name"], "agent")
        self.assertEqual(last["content"], "Hi, I can help with that.")

    async def test_reply_requires_permission(self):
        doc = make_doc("t1", messages=[make_msg("Hello?")])
        await self.start([doc])
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/reply",
            token=NOTER_TOKEN,
            body={"content": "Not allowed"},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(text)["error"]["code"], "permission_denied")
        self.assertEqual(thread.reply_calls, [])

    async def test_reply_validation_and_failures(self):
        open_doc = make_doc("open1", recipient_id="1001", channel_id="555", messages=[make_msg("Help")])
        closed_doc = make_doc(
            "closed1", recipient_id="1002", channel_id="556", open=False, messages=[make_msg("Done")]
        )
        snoozed_doc = make_doc(
            "snoozed1", recipient_id="1003", channel_id="557", snoozed=True, messages=[make_msg("Later")]
        )
        await self.start([open_doc, closed_doc, snoozed_doc])
        thread = self.attach_thread(open_doc)
        self.attach_thread(closed_doc)
        snoozed_thread = self.attach_thread(snoozed_doc)
        snoozed_thread.snoozed = True

        cases = [
            ({"content": ""}, 400, "empty_content"),
            ({"content": "   \n "}, 400, "empty_content"),
            ({"content": 123}, 400, "invalid_content"),
            ({"content": "x" * 2001}, 400, "content_too_long"),
            ({"content": "Hi", "anonymous": "yes"}, 400, "invalid_field"),
            ({"content": "Hi", "plain": 1}, 400, "invalid_field"),
        ]
        for body, status, code in cases:
            response, text = await self.post("/api/v1/tickets/open1/reply", token=AGENT_TOKEN, body=body)
            self.assertEqual(response.status, status, (body, text))
            self.assertEqual(json.loads(text)["error"]["code"], code, body)
        self.assertEqual(thread.reply_calls, [])

        response, text = await self.post("/api/v1/tickets/open1/reply", token=AGENT_TOKEN, raw="{not json")
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "invalid_json")

        response, text = await self.post("/api/v1/tickets/open1/reply", token=AGENT_TOKEN, raw="[1, 2]")
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "invalid_json")

        response, text = await self.post(
            "/api/v1/tickets/missing/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 404)

        response, text = await self.post(
            "/api/v1/tickets/closed1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_closed")

        response, text = await self.post(
            "/api/v1/tickets/snoozed1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_snoozed")
        self.assertEqual(snoozed_thread.reply_calls, [])

        # Recipient unreachable / delivery not confirmed.
        self.bot.reply_returns_none = True
        response, text = await self.post(
            "/api/v1/tickets/open1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 502)
        self.assertEqual(json.loads(text)["error"]["code"], "delivery_failed")
        self.bot.reply_returns_none = False

        self.bot.reply_error = RuntimeError("gateway hiccup")
        response, text = await self.post(
            "/api/v1/tickets/open1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 502)
        self.assertEqual(json.loads(text)["error"]["code"], "delivery_failed")
        self.assertEqual(len(thread.reply_calls), 2)
        self.bot.reply_error = None

        # Ticket is open in the database but no live thread is cached.
        self.bot.threads.by_channel.clear()
        self.bot.threads.by_recipient.clear()
        response, text = await self.post(
            "/api/v1/tickets/open1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_unavailable")

    async def test_reply_member_not_in_guild(self):
        doc = make_doc("t1", messages=[make_msg("Hello?")])
        await self.start([doc])
        self.attach_thread(doc)
        identities = [
            WebIdentity(name="ghost", token="ghost-token-0123456789abcdef", discord_user_id=424242),
        ]
        await self.client.close()
        await self.start([doc], identities=identities)
        self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/reply",
            token="ghost-token-0123456789abcdef",
            body={"content": "Hello"},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(text)["error"]["code"], "member_not_found")

    # ---------- notes ----------

    async def test_note_success_and_permission(self):
        doc = make_doc("t1", messages=[make_msg("Help")])
        await self.start([doc])
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/notes",
            token=AGENT_TOKEN,
            body={"content": " Customer is on the Pro plan. ", "persistent": True},
        )
        self.assertEqual(response.status, 201, text)
        data = json.loads(text)
        self.assertTrue(data["ok"])
        self.assertEqual(data["message_id"], "2003")
        self.assertEqual(len(thread.note_calls), 1)
        note_call = thread.note_calls[0]
        self.assertIsInstance(note_call["message"], WebMessage)
        self.assertIsInstance(note_call["message"].author, WebAuthor)
        self.assertTrue(note_call["persistent"])
        self.assertEqual(note_call["message"].content, "Customer is on the Pro plan.")
        last = data["ticket"]["messages"][-1]
        self.assertEqual(last["kind"], "note")
        self.assertEqual(last["content"], "Customer is on the Pro plan.")
        # Notes never change the awaiting state.
        self.assertTrue(data["ticket"]["awaiting_reply"])

        response, text = await self.post(
            "/api/v1/tickets/t1/notes",
            token=REPLIER_TOKEN,
            body={"content": "Should fail"},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(text)["error"]["code"], "permission_denied")

        response, text = await self.post(
            "/api/v1/tickets/t1/notes",
            token=AGENT_TOKEN,
            body={"content": "Bad flag", "persistent": "yes"},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "invalid_field")

        response, text = await self.post("/api/v1/tickets/t1/notes", token=AGENT_TOKEN, body={"content": ""})
        self.assertEqual(response.status, 400)

    async def test_note_on_closed_ticket(self):
        doc = make_doc("closed1", open=False)
        await self.start([doc])
        self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/closed1/notes", token=AGENT_TOKEN, body={"content": "Note"}
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_closed")

    # ---------- closing ----------

    async def test_close_ticket_flow(self):
        doc = make_doc("t1", messages=[make_msg("Help")])
        await self.start([doc])
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token=AGENT_TOKEN,
            body={"message": "All sorted."},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(text)["error"]["code"], "permission_denied")
        self.assertEqual(thread.close_calls, [])

        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token=MOD_TOKEN,
            body={"message": "  All sorted.  ", "silent": True},
        )
        self.assertEqual(response.status, 200, text)
        data = json.loads(text)
        self.assertTrue(data["ok"])
        self.assertEqual(len(thread.close_calls), 1)
        close_call = thread.close_calls[0]
        self.assertIsInstance(close_call["closer"], FakeMember)
        self.assertEqual(close_call["closer"].id, 501)
        self.assertEqual(close_call["message"], "All sorted.")
        self.assertTrue(close_call["silent"])
        self.assertEqual(data["ticket"]["status"], "closed")
        self.assertEqual(data["ticket"]["state"], "closed")
        self.assertEqual(data["ticket"]["closer"]["name"], "Alice Mod")
        self.assertEqual(data["ticket"]["close_message"], "All sorted.")

        response, text = await self.post("/api/v1/tickets/t1/close", token=MOD_TOKEN, body={})
        self.assertEqual(response.status, 409)
        self.assertEqual(json.loads(text)["error"]["code"], "ticket_closed")

    async def test_close_as_unlinked_agent_and_errors(self):
        doc = make_doc("t1", messages=[make_msg("Help")])
        identities = [
            WebIdentity(
                name="supervisor",
                token="supervisor-token-0123456789abcdef",
                permissions=frozenset({"reply", "note", "close"}),
            )
        ]
        await self.start([doc], identities=identities)
        self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={"message": "x" * 2001},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "content_too_long")

        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={"silent": "no"},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(text)["error"]["code"], "invalid_field")

        self.bot.close_error = RuntimeError("cleanup failed")
        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={"message": "Closing now"},
        )
        self.assertEqual(response.status, 502)
        self.assertEqual(json.loads(text)["error"]["code"], "close_failed")
        # The fake raised before changing the log, so the ticket is still open.
        self.assertTrue(doc["open"])

        # If the log was already marked closed before Discord cleanup failed, report
        # success with a warning instead of telling the caller to close it again.
        self.bot.close_error_after_commit = True
        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={},
        )
        self.assertEqual(response.status, 200, text)
        data = json.loads(text)
        self.assertTrue(data["ok"])
        self.assertIn("warning", data)
        self.assertEqual(data["ticket"]["status"], "closed")
        self.bot.close_error = None
        self.bot.close_error_after_commit = False

        # A genuinely closed ticket cannot be closed again.
        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={},
        )
        self.assertEqual(response.status, 409)

    async def test_close_with_unlinked_identity_passes_synthetic_closer(self):
        doc = make_doc("t1", messages=[make_msg("Help")])
        identities = [
            WebIdentity(
                name="supervisor",
                token="supervisor-token-0123456789abcdef",
                permissions=frozenset({"reply", "note", "close"}),
            )
        ]
        await self.start([doc], identities=identities)
        thread = self.attach_thread(doc)

        response, text = await self.post(
            "/api/v1/tickets/t1/close",
            token="supervisor-token-0123456789abcdef",
            body={"message": "Resolved from the web inbox."},
        )
        self.assertEqual(response.status, 200, text)
        closer = thread.close_calls[0]["closer"]
        self.assertIsInstance(closer, WebAuthor)
        self.assertEqual(closer.name, "supervisor")
        self.assertEqual(closer.mention, "**supervisor**")
        self.assertEqual(closer.display_avatar.url, "https://cdn.example/bot-avatar.png")

    # ---------- static UI and security headers ----------

    async def test_unknown_api_routes_and_oversized_body(self):
        doc = make_doc("t1", messages=[make_msg("Help")])
        await self.start([doc])
        self.attach_thread(doc)

        response, text = await self.get("/api/v1/nope", token=AGENT_TOKEN)
        self.assertEqual(response.status, 404)
        self.assertEqual(json.loads(text)["error"]["code"], "not_found")

        response, text = await self.get("/api/v1/nope")
        self.assertEqual(response.status, 401)

        response, text = await self.post(
            "/api/v1/tickets/t1/reply", token=AGENT_TOKEN, raw="x" * (64 * 1024 + 100)
        )
        self.assertEqual(response.status, 413)
        self.assertEqual(json.loads(text)["error"]["code"], "body_too_large")

        response, text = await self.post(
            "/api/v1/tickets/t1/reply", token=AGENT_TOKEN, body={"content": "Hi"}
        )
        self.assertEqual(response.status, 201)

    async def test_static_assets_and_security_headers(self):
        await self.start([])
        for path, content_type in (
            ("/", "text/html"),
            ("/app.js", "text/javascript"),
            ("/style.css", "text/css"),
        ):
            response, text = await self.get(path)
            self.assertEqual(response.status, 200, path)
            self.assertTrue(response.headers.get("Content-Type", "").startswith(content_type), path)
            self.assertIn("default-src 'self'", response.headers.get("Content-Security-Policy", ""))
            self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(response.headers.get("Referrer-Policy"), "no-referrer")
            self.assertNotIn(AGENT_TOKEN, text)

        response, text = await self.get("/")
        self.assertIn("OpenModmail", text)
        self.assertIn("/app.js", text)
        self.assertIn("Agent inbox", text)

        response, text = await self.get("/api/v1/me", token=AGENT_TOKEN)
        self.assertEqual(response.status, 200)
        self.assertIn("default-src 'self'", response.headers.get("Content-Security-Policy", ""))
        self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")


class IdentityParsingTests(unittest.TestCase):
    def test_parse_valid_entries_and_defaults(self):
        raw = json.dumps(
            [
                {"name": "triage", "token": "a" * 32},
                {
                    "name": "support",
                    "token": "b" * 32,
                    "discord_user_id": "123456789012345678",
                    "permissions": ["reply", "note", "close"],
                },
            ]
        )
        identities = parse_identities(raw)
        self.assertEqual(len(identities), 2)
        self.assertEqual(identities[0].permissions, frozenset({"reply", "note"}))
        self.assertIsNone(identities[0].discord_user_id)
        self.assertEqual(identities[1].discord_user_id, 123456789012345678)
        self.assertEqual(identities[1].permissions, frozenset({"reply", "note", "close"}))
        self.assertNotIn("a" * 32, repr(identities[0]))

    def test_parse_mapping_shorthand(self):
        identities = parse_identities({"helper": "c" * 24})
        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0].name, "helper")
        self.assertEqual(identities[0].permissions, frozenset({"reply", "note"}))

    def test_parse_empty_values(self):
        self.assertEqual(parse_identities(None), [])
        self.assertEqual(parse_identities(""), [])
        self.assertEqual(parse_identities([]), [])
        self.assertEqual(parse_identities("[]"), [])

    def test_parse_rejects_bad_configuration(self):
        bad_values = [
            "{not json",
            {"a": "short"},
            [{"name": "", "token": "x" * 24}],
            [{"name": "a", "token": "short"}],
            [{"name": "a", "token": "x" * 24}, {"name": "A", "token": "y" * 24}],
            [{"name": "a", "token": "x" * 24}, {"name": "b", "token": "x" * 24}],
            [{"name": "a", "token": "x" * 24, "permissions": ["reply", "delete-everything"]}],
            [{"name": "a", "token": "x" * 24, "discord_user_id": "not-a-number"}],
            [{"name": "a", "token": "x" * 24, "discord_user_id": True}],
            [{"name": "a", "token": "x" * 24, "permissions": "reply,ban"}],
            "just a string",
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_identities(value)

    def test_parse_accepts_string_permissions(self):
        identities = parse_identities([{"name": "a", "token": "x" * 24, "permissions": "reply, note"}])
        self.assertEqual(identities[0].permissions, frozenset({"reply", "note"}))


class WebInboxLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_disabled_or_misconfigured(self):
        bot = FakeBot([])
        bot.config = {"web_api_enabled": False}
        inbox = WebInbox(bot)
        await inbox.start()
        self.assertFalse(inbox.started)
        await inbox.stop()

        bot.config = {"web_api_enabled": True, "web_api_tokens": []}
        inbox = WebInbox(bot)
        await inbox.start()
        self.assertFalse(inbox.started)

        bot.config = {"web_api_enabled": True, "web_api_tokens": "not-json"}
        inbox = WebInbox(bot)
        await inbox.start()
        self.assertFalse(inbox.started)

    async def test_start_binds_ephemeral_port_and_stops(self):
        bot = FakeBot([make_doc("t1", messages=[make_msg("Hi")])])
        token = "lifecycle-token-0123456789abcdef"
        bot.config = {
            "web_api_enabled": True,
            "web_api_host": "127.0.0.1",
            "web_api_port": 0,
            "web_api_tokens": json.dumps([{"name": "agent", "token": token}]),
        }
        inbox = WebInbox(bot)
        await inbox.start()
        self.assertTrue(inbox.started)
        port = inbox._site._server.sockets[0].getsockname()[1]
        self.assertGreater(port, 0)

        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/healthz") as response:
                self.assertEqual(response.status, 200)
            async with session.get(
                f"http://127.0.0.1:{port}/api/v1/tickets",
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                self.assertEqual(response.status, 200)
                data = await response.json()
                self.assertEqual(data["total"], 1)
        await inbox.stop()
        self.assertFalse(inbox.started)


if __name__ == "__main__":
    unittest.main()
