# Web inbox and agent API

OpenModmail can serve a small website and JSON API from the same process as the Discord bot. Human moderators get a browser inbox, and AI assistants or scripts get a bearer-token API. Both use the same tickets the bot already stores in MongoDB, and every reply, note, or close goes through the bot's normal `Thread` code, so Discord remains the gateway and the source of truth.

- **Browser inbox:** open `http://127.0.0.1:8080/` after enabling the feature. Paste a token to sign in. The token is kept in `sessionStorage`, so it disappears when the tab closes.
- **Agent API:** send `Authorization: Bearer <token>` to `/api/v1/...` and exchange JSON.
- **No extra dependencies or services:** the inbox is built on `aiohttp`, which the bot already uses.

## Quick start

1. Generate a token entry with the helper script (Python 3.12, no extra packages needed):

   ```console
   $ python scripts/create_web_token.py --name triage-agent
   {
     "name": "triage-agent",
     "token": "q1w2e3...long-random-string...",
     "permissions": [
       "reply",
       "note"
     ]
   }
   ```

   For a human moderator who should appear as their Discord self, link their Discord user ID. Add `close` only if they should be able to close tickets from the inbox:

   ```console
   $ python scripts/create_web_token.py --name alice --discord-user-id 123456789012345678 --permissions reply,note,close
   ```

   To add another entry to an existing list and print a ready-to-paste `.env` line:

   ```console
   $ python scripts/create_web_token.py --name alice --discord-user-id 123456789012345678 --permissions reply,note,close --merge '[{"name":"triage-agent","token":"...","permissions":["reply","note"]}]' --env
   WEB_API_TOKENS='[{"name": "triage-agent", ...}, {"name": "alice", ...}]'
   ```

2. Add the settings to `.env` (or your process environment). Keep the JSON list in single quotes so the shell or dotenv does not split it:

   ```dotenv
   WEB_API_ENABLED=true
   WEB_API_HOST=127.0.0.1
   WEB_API_PORT=8080
   WEB_API_TOKENS='[{"name":"triage-agent","token":"q1w2e3...","permissions":["reply","note"]},{"name":"alice","token":"r5t6y7...","discord_user_id":123456789012345678,"permissions":["reply","note","close"]}]'
   ```

3. Restart the bot. On startup the log shows one of:

   ```text
   Web inbox listening on http://127.0.0.1:8080 with 2 API token(s) configured.
   ```

   or a clear error explaining why it did not start (invalid JSON, missing tokens, port in use, and so on). If the inbox fails to start, the Discord bot keeps running normally.

4. Open `http://127.0.0.1:8080/` in a browser and paste one of the tokens.

> [!WARNING]
> The inbox uses plain HTTP by default and binds to `127.0.0.1` only. If you want to reach it from another machine, put it behind an HTTPS reverse proxy (see below) rather than exposing the port directly. Bearer tokens travel with every request.

## Configuration

All four settings are protected: they are read from `.env`, environment variables, or `config.json`, and are never written to MongoDB.

| Setting | Default | Description |
| --- | --- | --- |
| `WEB_API_ENABLED` | `false` | Turns the inbox and API on. |
| `WEB_API_HOST` | `127.0.0.1` | Address to listen on. Use `0.0.0.0` only inside a container with a loopback-only published port, or when a proxy on the same network connects to it. |
| `WEB_API_PORT` | `8080` | TCP port to listen on. |
| `WEB_API_TOKENS` | `[]` | JSON list of token entries, described below. |

### Token entries

```json
{
  "name": "alice",
  "token": "at-least-16-characters-long",
  "discord_user_id": 123456789012345678,
  "permissions": ["reply", "note", "close"]
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `name` | yes | Display name. Must be unique (case-insensitive). |
| `token` | yes | At least 16 characters. The helper script generates 32 random bytes (43 URL-safe characters). |
| `discord_user_id` | no | Links the token to a Discord member of the staff server. Replies and notes then post as that member, and closing logs them as the closer. The member must be in the server, otherwise the API returns `403 member_not_found`. |
| `permissions` | no | Any of `reply`, `note`, `close`. Defaults to `reply` and `note`; `close` must always be listed explicitly. |

A token without `discord_user_id` is treated as a standalone agent. It posts under its `name` with the bot's avatar. In the Discord thread channel, the copy of the reply shows the agent name; in anonymous mode the user sees the bot's configured anonymous name instead.

Tokens are compared in constant time, are never logged or returned by the API, and are redacted from `WebIdentity` repr output.

## Browser inbox

- **Queue filters:** Needs reply, Open, Closed, and All. "Needs reply" means the last user-visible message is from the user; internal notes and staff chat messages do not change that.
- **Search:** matches ticket key, title, recipient name, and message text or author.
- **Ticket view:** shows the full conversation, with distinct styling for user messages, staff replies, internal notes, and staff chat messages. Attachments link to their original Discord URLs; archived S3 attachments are tagged.
- **Composer:** Reply to user (with Anonymous and Plain text options) or Internal note, when the token has the matching permission. `Ctrl+Enter` or `Cmd+Enter` sends. Limit is 2000 characters.
- **Close ticket:** only shown for open, non-snoozed tickets and tokens with the `close` permission. You can add an optional closing message and close silently.
- **Auto-refresh:** the list refreshes every 12 seconds and the open ticket every 6 seconds while the tab is visible. There is also a manual Refresh button.
- **Snoozed tickets:** shown with a Snoozed badge and their history, but replying, noting, and closing from the inbox are disabled. Unsnooze them in Discord first.

## Agent API reference

Base URL: `http://127.0.0.1:8080` (or your proxy URL).

Every `/api/*` request needs a token:

```http
Authorization: Bearer <token>
```

Success responses include `"ok": true`. Errors use:

```json
{
  "ok": false,
  "error": {
    "code": "ticket_closed",
    "message": "This ticket is closed. The user needs to message the bot again to start a new thread."
  }
}
```

There is no CORS support by design. Call the API from a server-side agent or script, not from browser JavaScript on another origin.

### `GET /healthz`

Public health check, no token required.

```json
{"ok": true, "status": "ok", "discord_ready": true}
```

### `GET /api/v1/me`

Returns the token's identity and permissions.

```console
$ curl -s http://127.0.0.1:8080/api/v1/me -H "Authorization: Bearer $TOKEN"
{"ok": true, "identity": {"name": "triage-agent", "discord_user_id": null, "permissions": ["note", "reply"]}}
```

### `GET /api/v1/tickets`

Query parameters:

| Parameter | Default | Notes |
| --- | --- | --- |
| `status` | `open` | `open`, `awaiting_reply`, `closed`, or `all`. |
| `q` | empty | Case-insensitive substring search across key, title, recipient name, message content, and message author. |
| `limit` | `50` | Integer from 1 to 100. |
| `offset` | `0` | Integer, zero or greater. |

Tickets are sorted by most recent activity first. Each entry in `tickets` is a summary:

```json
{
  "key": "a1b2c3",
  "status": "open",
  "state": "awaiting_reply",
  "awaiting_reply": true,
  "snoozed": false,
  "recipient": {"id": "1001", "name": "Pat", "discriminator": "0", "avatar_url": "..."},
  "title": "Missing order",
  "created_at": "2026-12-20T10:00:00+00:00",
  "closed_at": null,
  "last_activity": "2026-12-20T10:06:00+00:00",
  "waiting_since": "2026-12-20T10:05:00+00:00",
  "last_message": {
    "preview": "Still broken",
    "author": "Pat",
    "kind": "user",
    "timestamp": "2026-12-20T10:05:00+00:00",
    "has_attachments": false
  },
  "message_count": 4
}
```

`state` is one of:

| State | Meaning |
| --- | --- |
| `awaiting_reply` | Open ticket whose last user-visible message is from the user. |
| `replied` | Open ticket whose last user-visible message is from staff. |
| `open` | Open ticket with no user-visible messages yet. |
| `snoozed` | Open ticket marked snoozed in Discord. Never returned for `awaiting_reply`. |
| `closed` | Closed ticket. |

Notes and staff chat messages are excluded when deciding `awaiting_reply`, `replied`, and `waiting_since`.

```console
$ curl -s "http://127.0.0.1:8080/api/v1/tickets?status=awaiting_reply&limit=20" -H "Authorization: Bearer $TOKEN"
```

### `GET /api/v1/tickets/{key}`

Returns one ticket with its full message history, `closer`, and `close_message`.

```json
{
  "ok": true,
  "ticket": {
    "key": "a1b2c3",
    "state": "awaiting_reply",
    "messages": [
      {
        "id": "9001",
        "author": {"id": "1001", "name": "Pat", "avatar_url": "...", "staff": false, "role": "user"},
        "content": "Hi, my order never arrived.",
        "timestamp": "2026-12-20T10:01:00+00:00",
        "edited": false,
        "kind": "user",
        "attachments": [
          {
            "id": 1,
            "filename": "receipt.png",
            "url": "https://cdn.discordapp.com/attachments/...",
            "content_type": "image/png",
            "size": 1234,
            "is_image": true,
            "archived": false
          }
        ]
      }
    ]
  }
}
```

`kind` is `user`, `staff`, `note`, or `internal` (staff-only chat in the thread channel). Attachment `url` is `null` if the stored URL is not an `http` or `https` link.

### `POST /api/v1/tickets/{key}/reply`

Sends a reply to the user through the bot. Returns `201`.

| Field | Type | Notes |
| --- | --- | --- |
| `content` | string | Required. Trimmed; 1 to 2000 characters. |
| `anonymous` | boolean | Optional, default `false`. Hides the agent's identity from the user in Discord. |
| `plain` | boolean | Optional, default `false`. Sends plain text instead of an embed. |

```console
$ curl -s -X POST http://127.0.0.1:8080/api/v1/tickets/a1b2c3/reply \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"content": "Hi Pat, your order is on the way.", "anonymous": false, "plain": false}'
{"ok": true, "delivered": true, "message_id": "1234567890", "ticket": {"key": "a1b2c3", "...": "..."}}
```

The ticket's `messages` and `state` in the response are read back from MongoDB after the reply is logged.

| Status | Error codes | When |
| --- | --- | --- |
| 400 | `invalid_json`, `invalid_content`, `empty_content`, `content_too_long`, `invalid_field` | Bad request body. |
| 403 | `permission_denied`, `member_not_found` | Token lacks `reply`, or the linked Discord member is not in the staff server. |
| 404 | `ticket_not_found` | No ticket with that key in this bot's guild. |
| 409 | `ticket_closed`, `ticket_snoozed`, `ticket_unavailable` | Ticket is not open, is snoozed, or has no live thread in the bot (for example, still loading after a restart, or the channel was removed). |
| 502 | `delivery_failed` | Discord rejected the DM or the bot could not confirm delivery. Refresh the ticket before retrying so a message is not sent twice. |
| 413 | `body_too_large` | Request body exceeds 64 KB. |

### `POST /api/v1/tickets/{key}/notes`

Adds an internal note to the thread channel. Notes are never sent to the user and do not change the awaiting state. Returns `201`.

| Field | Type | Notes |
| --- | --- | --- |
| `content` | string | Required. Trimmed; 1 to 2000 characters. |
| `persistent` | boolean | Optional, default `false`. Passes through to the bot's persistent note behavior. |

Response: `{"ok": true, "message_id": "...", "ticket": {...}}`. Error codes match reply, with `permission_denied` for tokens without `note` and `note_failed` for Discord delivery failures. Notes on closed or snoozed tickets return `409`.

### `POST /api/v1/tickets/{key}/close`

Closes the ticket using the bot's normal close flow, including transcript creation, the log channel post, and channel cleanup. Requires the `close` permission. Returns `200`.

| Field | Type | Notes |
| --- | --- | --- |
| `message` | string or null | Optional closing message shown to the user, up to 2000 characters. Leave out or send `null` to use the bot's default closing message. |
| `silent` | boolean | Optional, default `false`. Close without messaging the user. |

```console
$ curl -s -X POST http://127.0.0.1:8080/api/v1/tickets/a1b2c3/close \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"message": "All sorted, have a great day!", "silent": false}'
{"ok": true, "ticket": {"key": "a1b2c3", "status": "closed", "...": "..."}}
```

If the ticket was already marked closed before Discord cleanup failed, the response is still `200` with a `warning` field explaining that the channel cleanup may need a manual check. Other errors: `403 permission_denied`, `409 ticket_closed`, `409 ticket_unavailable`, `502 close_failed`.

## Running behind HTTPS

Keep `WEB_API_HOST=127.0.0.1` and let a reverse proxy terminate TLS.

Caddy:

```caddyfile
inbox.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

nginx:

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name inbox.example.com;

    ssl_certificate     /etc/letsencrypt/live/inbox.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/inbox.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Consider adding proxy-level rate limiting and an IP allowlist for the agent API. The built-in server has no rate limiter of its own.

## Split hosting (hosted bot + local web server)

If your Discord bot host does not expose an inbound HTTP port, run the bot on the host with the MongoDB action bridge enabled and run the web inbox locally on your machine. Both processes connect to the same MongoDB `CONNECTION_URI`.

1. **On the bot host (`.env`):**

   ```dotenv
   TOKEN=your_discord_bot_token
   GUILD_ID=your_server_id
   OWNERS=your_discord_user_id
   CONNECTION_URI=mongodb+srv://...
   DISABLE_AUTOUPDATES=true
   WEB_API_ENABLED=false
   WEB_BRIDGE_ENABLED=true
   WEB_BRIDGE_POLL_SECONDS=0.75
   ```

   Start the bot with `python bootstrap.py` (which installs `requirements.txt` automatically if packages are missing, then runs `bot.py`).

2. **On your local machine (`.env.local`):**

   ```dotenv
   CONNECTION_URI=mongodb+srv://...
   GUILD_ID=your_server_id
   WEB_API_HOST=127.0.0.1
   WEB_API_PORT=8080
   WEB_API_TOKENS='[{"name":"triage-agent","token":"...","permissions":["reply","note","close"]}]'
   ```

   Start the local web inbox:

   ```console
   $ python scripts/run_local_web_inbox.py
   ```

   The local web server reads tickets from `logs`, queues replies/notes/closes in `web_actions` for the hosted bot to execute through the normal `Thread` methods, and tracks the hosted bot's heartbeat in `web_bridge_status`. `WEB_API_TOKENS` never leaves your local machine and is never stored in MongoDB.

## Docker Compose

The included `docker-compose.yml` builds this fork locally, loads `.env`, and publishes the inbox on host loopback only:

```yaml
ports:
  - "127.0.0.1:8080:8080"
environment:
  - CONNECTION_URI=mongodb://mongo
  - WEB_API_HOST=0.0.0.0
```

Inside the container the server listens on all interfaces so Docker can forward the port; the host side is still bound to `127.0.0.1`. If you run the proxy in another container, put both services on a shared Docker network and do not publish the port at all.

## Security notes

- Treat tokens like passwords. Anyone with a token can read every ticket and, depending on permissions, reply as the bot or as the linked staff member.
- Use HTTPS for anything other than localhost. There is no TLS in the built-in server.
- The browser inbox stores the token in `sessionStorage` for the current tab only. It is sent only to the same origin.
- The inbox sets a strict Content Security Policy (`default-src 'self'`, no inline scripts or styles), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`. All ticket content is rendered with `textContent`, never HTML.
- API responses are marked `Cache-Control: no-store`.
- To revoke a token, remove its entry from `WEB_API_TOKENS` and restart the bot. To rotate tokens, generate a new one, update `.env`, and restart.
- Request bodies are limited to 64 KB, message content to 2000 characters, and ticket keys are validated before any database lookup.

## Limitations

- Attachments cannot be uploaded from the web inbox or API yet. Existing attachments are linked by their stored Discord URL, which can expire unless the bot's S3 archival feature is enabled.
- Snoozing, unsnoozing, editing, deleting messages, and staff chat are Discord-only. Snoozed tickets can be read in the inbox but not acted on.
- A ticket can only be replied to, noted, or closed while the bot has its thread loaded. Open tickets from before a bot restart become available once the bot has restored the thread; otherwise the API returns `409 ticket_unavailable`.
- Ticket search is done in Python over the guild's logs. It is fine for typical modmail volumes, but very large log collections will make searches and `awaiting_reply` listings slower.
- There is no WebSocket or push feed. The UI polls, and API clients should poll at a sensible interval (5 seconds or more).
- Automated tests use fake Discord transports plus a real `Thread` integration test. They do not connect to live Discord or MongoDB, so try a reply in a test server before relying on it for real tickets.

## Running the tests

```console
$ .venv/bin/python -m unittest discover -s tests -v
```

The suite covers token parsing, authentication, ticket listing and filtering, message normalization, reply and note validation, permission checks, close handling, static asset headers, server lifecycle, and real `Thread.reply`/`Thread.note` calls with the web message proxy.
