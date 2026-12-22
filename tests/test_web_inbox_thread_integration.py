"""Integration checks: real Thread.reply/send/note accept the web message proxy."""

import asyncio
import unittest
from types import SimpleNamespace

import discord

from core.models import DMDisabled
from core.thread import Thread
from core.web_inbox import WebAuthor, WebIdentity, WebMessage, _resolve_author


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
        self.id = 111
        self._members = {member.id: member for member in members}

    def get_member(self, user_id):
        return self._members.get(user_id)


class FakeSentMessage:
    def __init__(self, message_id):
        self.id = message_id


class FakeDM(FakeUser):
    def __init__(self, user_id, name):
        super().__init__(user_id, name)
        self.sent = []

    async def typing(self):
        return None

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return FakeSentMessage(1000 + len(self.sent))


class FakeTextChannel(discord.TextChannel):
    def __init__(self, channel_id, guild):
        self.id = channel_id
        self.guild = guild
        self.name = "ticket-pat"
        self.sent = []

    async def typing(self):
        return None

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return FakeSentMessage(2000 + len(self.sent))


class RecordingApi:
    def __init__(self):
        self.append_calls = []

    async def append_log(self, message, *, message_id="", channel_id="", thread_key, type_="thread_message"):
        self.append_calls.append(
            {
                "message": message,
                "message_id": str(message_id),
                "channel_id": str(channel_id),
                "thread_key": thread_key,
                "type_": type_,
            }
        )
        return {}


class ThreadBot:
    def __init__(self, loop):
        self.config = {
            "snooze_behavior": "delete",
            "show_timestamp": True,
            "anon_username": "Support Team",
            "anon_avatar_url": "https://cdn.example/anon.png",
            "anon_tag": "Response",
            "mod_tag": None,
            "use_hoisted_top_role": True,
            "dm_disabled": DMDisabled.NONE,
            "error_color": 0xFF0000,
        }
        self.mod_color = 0x00C853
        self.error_color = 0xFF0000
        self.loop = loop
        self.user = FakeUser(999, "ModmailBot")
        self.guild = FakeGuild([FakeMember(501, "Alice Mod")])
        self.guilds = [self.guild]
        self.recipient = FakeDM(1001, "Pat")
        self.api = RecordingApi()
        self.dispatched = []

    async def get_or_fetch_member(self, guild, user_id):
        if user_id == self.recipient.id:
            return self.recipient
        return None

    def dispatch(self, event, *args, **kwargs):
        self.dispatched.append((event, args))


class RealThreadWebMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = ThreadBot(asyncio.get_running_loop())
        self.channel = FakeTextChannel(555, self.bot.guild)
        self.thread = Thread(SimpleNamespace(bot=self.bot), self.bot.recipient, channel=self.channel)
        self.thread._key = "t1"
        self.thread.ready = True
        self.thread.auto_close_cancelled = True
        self.identity = WebIdentity(name="agent", token="agent-token-0123456789abcdef")

    def make_message(self, content):
        now = discord.utils.utcnow()
        return WebMessage(
            author=WebAuthor("agent", user_id=self.bot.user.id, avatar_url=self.bot.user.display_avatar.url),
            channel=self.channel,
            content=content,
            created_at=now,
            message_id=discord.utils.time_snowflake(now),
        )

    async def test_thread_reply_sends_to_user_and_channel_and_logs(self):
        message = self.make_message("Hello from the web")
        sent_to_user, thread_copy = await self.thread.reply(message, "Hello from the web")

        self.assertEqual(len(sent_to_user), 1)
        self.assertEqual(len(self.bot.recipient.sent), 1)
        args, kwargs = self.bot.recipient.sent[0]
        embed = kwargs["embed"]
        self.assertEqual(embed.description, "Hello from the web")
        self.assertEqual(embed.author.name, "agent")
        self.assertEqual(embed.footer.text, "agent")
        self.assertEqual(embed.color.value, self.bot.mod_color)
        self.assertIsNotNone(embed.timestamp)

        self.assertEqual(len(self.channel.sent), 1)
        channel_args, channel_kwargs = self.channel.sent[0]
        self.assertIsNone(channel_args[0])
        channel_embed = channel_kwargs["embed"]
        self.assertEqual(channel_embed.description, "Hello from the web")
        self.assertEqual(channel_embed.author.name, "agent")
        self.assertEqual(channel_embed.footer.text, "agent")

        self.assertEqual(len(self.bot.api.append_calls), 1)
        logged = self.bot.api.append_calls[0]
        self.assertIs(logged["message"], message)
        self.assertEqual(logged["message_id"], str(thread_copy.id))
        self.assertEqual(logged["channel_id"], str(self.channel.id))
        self.assertEqual(logged["thread_key"], "t1")
        self.assertEqual(logged["type_"], "thread_message")

        self.assertEqual(self.bot.dispatched[-1][0], "thread_reply")
        self.assertIsInstance(thread_copy, FakeSentMessage)
        self.assertEqual(thread_copy.id, 2001)

    async def test_thread_reply_anonymous(self):
        message = self.make_message("From the team")
        sent_to_user, thread_copy = await self.thread.reply(message, "From the team", anonymous=True)

        embed = self.bot.recipient.sent[0][1]["embed"]
        self.assertEqual(embed.author.name, "Support Team")
        self.assertEqual(embed.author.icon_url, "https://cdn.example/anon.png")
        self.assertEqual(embed.footer.text, "Response")
        channel_embed = self.channel.sent[0][1]["embed"]
        self.assertEqual(channel_embed.author.name, "agent")
        self.assertEqual(channel_embed.footer.text, "Anonymous Reply")
        self.assertEqual(self.bot.api.append_calls[0]["type_"], "anonymous")
        self.assertEqual(len(sent_to_user), 1)
        self.assertIsNotNone(thread_copy)

    async def test_thread_reply_plain(self):
        self.bot.config["mod_tag"] = "Staff"
        message = self.make_message("Plain hello")
        sent_to_user, thread_copy = await self.thread.reply(message, "Plain hello", plain=True)

        self.assertEqual(len(sent_to_user), 1)
        args, kwargs = self.bot.recipient.sent[0]
        self.assertEqual(args[0], "**Staff agent:** Plain hello")
        self.assertIsNone(kwargs.get("files"))
        self.assertNotIn("embed", kwargs)

        channel_embed = self.channel.sent[0][1]["embed"]
        self.assertEqual(channel_embed.footer.text, "[PLAIN] Staff")
        self.assertIsNotNone(thread_copy)
        self.assertEqual(self.bot.api.append_calls[0]["type_"], "thread_message")

    async def test_thread_note_uses_note_style_and_logs(self):
        message = self.make_message("Internal context")
        note_message = await self.thread.note(message, persistent=False)
        await asyncio.sleep(0)

        self.assertIsNotNone(note_message)
        self.assertEqual(len(self.channel.sent), 1)
        embed = self.channel.sent[0][1]["embed"]
        self.assertEqual(embed.description, "Internal context")
        self.assertEqual(embed.author.name, "📝 Note (agent)")
        self.assertEqual(embed.footer.text, "Internal Note")
        self.assertEqual(embed.color.value, 0x5865F2)
        self.assertEqual(len(self.bot.recipient.sent), 0)

        self.assertEqual(len(self.bot.api.append_calls), 1)
        logged = self.bot.api.append_calls[0]
        self.assertEqual(logged["type_"], "note")
        self.assertEqual(logged["message_id"], str(note_message.id))
        self.assertIs(logged["message"], message)

    async def test_resolve_author_prefers_linked_member(self):
        identity = WebIdentity(
            name="mod",
            token="mod-token-0123456789abcdef",
            discord_user_id=501,
            permissions=frozenset({"reply", "note", "close"}),
        )
        author = await _resolve_author(self.bot, identity)
        self.assertIsInstance(author, FakeMember)
        self.assertEqual(author.id, 501)

        unlinked = await _resolve_author(self.bot, self.identity)
        self.assertIsInstance(unlinked, WebAuthor)
        self.assertEqual(unlinked.name, "agent")
        self.assertEqual(unlinked.id, self.bot.user.id)


if __name__ == "__main__":
    unittest.main()
