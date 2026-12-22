<div align="center">
  <br>
  <strong><i>Fork² of a feature-rich Modmail bot for Discord written in Python.</i></strong>
  <br>
  <br>
<img src='https://github.com/raidensakura/modmail/assets/38610216/106e8fa3-6f8e-4b00-9968-f5c2f3108da0' align='center' width=500>
</div>

> [!NOTE]
> This is a  *hard* fork of modmail by khakers based on [raidensakura](https://github.com/raidensakura)'s fork
> of modmail.
> This fork is not affiliated with the original modmail project.
>
> It was done to add features that were not being added to the original modmail project due slow PR merges and to
> better align with what I wanted for modmail-viewer (and now modmail-view-ts).
> You probably shouldn't use this, but if you for some reason do, it does have some extra features, fixes, and bugs.
> I try to fix issues that I've caused as quickly as is reasonable, but my time is very limited.

I am the developer of [modmail-viewer](https://github.com/khakers/modmail-viewer) and [modmail-viewer-ts](https://github.com/khakers/modmail-viewer-ts), which are the recommended way to view
logs for this fork.

## Features

* **Highly Customisable:**
  * Bot activity, prefix, category, log channel, etc.
  * Command permission system.
  * Interface elements (color, responses, reactions, etc.).
  * Snippets and *command aliases*.
  * Minimum duration for accounts to be created before allowed to contact Modmail (`account_age`).
  * Minimum length for members to be in the guild before allowed to contact Modmail (`guild_age`). 

* **Advanced Logging Functionality:**
  * When you close a thread, Modmail will generate a log link and post it to your log channel.
  * Native Discord dark-mode feel.
  * Markdown/formatting support.
  * Login via Discord to protect your logs (optional feature).
  * See past logs of a user with `?logs`.
  * Searchable by text queries using `?logs search`.
  * **S3 Attachment Archival:** Archive message attachments to durable S3 storage to preserve access beyond Discord's URL expiration (~7 days). Supports AWS S3 and S3-compatible services.

* **Built-in Web Inbox and Agent API:**
  * Browser inbox for human moderators and a bearer-token JSON API for AI assistants or scripts.
  * Reads the bot's existing ticket logs and sends replies, notes, and closes through the normal Discord bot flow.
  * Disabled by default and binds to `127.0.0.1`. See [WEB_INBOX.md](WEB_INBOX.md).

* **Robust implementation:**
  * Schedule tasks in human time, e.g. `?close in 2 hours silently`.
  * Editing and deleting messages are synced.
  * Support for a diverse range of message contents (multiple images, files).
  * Paginated commands interfaces via reactions.


## Installation

### Running the Docker Image

This guide assume you already have Docker or Docker Compose installed.

- Running with docker:
  ```console
  $ docker run --env-file=.env --name=modmail ghcr.io/khakers/openmodmail:latest
  ```
- Running with Docker Compose:
    ```console
    $ docker compose up -d
    ```
> [!NOTE]
> You should always view the docker compose file to understand the services that it runs and modify it to your wishes.
>
> I always recommend using a specific tagged release or commit as your image ( i.e. ghcr.io/khakers/openmodmail:sha-32asfd7 or an immutable sha256 hash)
    
  
### Docker image tags

To pin to a specific version, use either the sha256 hash of the image or the commit sha. ex: `ghcr.io/khakers/openmodmail:sha-24286a`.
For most users, the latest tag is recommended and will be updated to point to stable releases when they become available.
> [!WARNING]
> The latest tag currently points to development releases, but will change in the future.

### Image tag variants

Images with '-supportutils' include a fixed version of the supportutils package, used by a number of plugins.
Images with '-pip' include pip installed into the virtual environment, which is required for some plugins. It is not currently included by default
    
## Web inbox and agent API

This fork includes an optional web inbox served by the bot itself. Agents can read tickets, reply to users, add internal notes, and (with explicit permission) close tickets from a browser or over a small JSON API. Discord stays the gateway: every action runs through the bot's existing `Thread` code and is logged like a normal staff action.

Enable it in `.env`:

```dotenv
WEB_API_ENABLED=true
WEB_API_HOST=127.0.0.1
WEB_API_PORT=8080
WEB_API_TOKENS='[{"name":"triage-agent","token":"<generated-token>","permissions":["reply","note"]}]'
```

Generate tokens with `python scripts/create_web_token.py --name triage-agent`. Then open `http://127.0.0.1:8080/` or call the API with `Authorization: Bearer <token>`.

See [WEB_INBOX.md](WEB_INBOX.md) for the full setup guide, token options, API reference, HTTPS reverse proxy examples, and limitations.

## Plugins

Modmail supports the use of third-party plugins to extend or add functionalities to the bot.
Plugins allow niche features as well as anything else outside the scope of core Modmail functionality. 

## Support & Issues

Issues with the bot can be opened through [GitHub Issues](https://github.com/khakers/openmodmail/issues/new/choose).

## Contributing

Check out the [contributing guidelines](https://github.com/khakers/modmail/blob/stable/.github/CONTRIBUTING.md) before you get started.

The Develop branch is deprecated. Features are created on seperate branches and then merged into main

This project has included pre-commit script that automatically runs black and ruff linter on every commit.

1. Install development dependencies inside pdm
    ```console
    $ pdm sync -d
    ```
2. Install the pre-commit hook
    ```console
    $ pdm install --plugins
    ```
   The pre-commit hook should be automatically installed
    
Alternatively, you can also lint the codebase manually

```console
$ black .
$ ruff .
```
