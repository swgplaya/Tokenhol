# Tokenhol

> Stay sober until your limits reset.

A lightweight, self-hosted Telegram notifier for OpenAI Codex
usage limit resets.

## Features

- Five-hour and weekly Codex usage limit monitoring.
- Adaptive polling with reset-aware scheduling.
- Notifications after scheduled resets and detected early limit recovery.
- Persistent JSON notification state.
- Official Codex App Server integration.
- Telegram Bot API integration.
- Optional GIF animation after each reset notification.
- Docker Compose deployment.
- Optional shared notification service with Telegram user/device pairing.

The reset monitor stores state in JSON; notification receivers use SQLite.
No Telegram bot framework. No separate OpenAI API key.

For multiple users, see [Shared notifications](docs/multiuser.md).
One Telegram bot and one relay container can handle hooks and
[personal limit alerts](docs/multiuser.md#personal-limit-alerts).
Each user can run `tokenhol-limits` on a paired computer. The relay needs
no OpenAI credentials, single-user monitor, or separate receiver.

On Linux, use the [one-command hook setup](docs/multiuser.md#linux-quick-start)
to receive Telegram notices when Codex finishes a turn or requests approval.
Only the relay needs Docker.

## Requirements

- Docker with Docker Compose v2.
- A ChatGPT account with Codex access.
- A Telegram bot token from BotFather.
- Your Telegram chat ID.
- Network access to OpenAI and Telegram.

## Installation

```bash
git clone https://github.com/swgplaya/Tokenhol.git
cd Tokenhol
cp .env.example .env
chmod 600 .env
nano .env
```

Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.

Optionally, set TELEGRAM_ANIMATION_FILE_ID to send a
Telegram animation after every reset notification.
The animation must be accessible to your bot.

Build the image:

```bash
docker compose build
```

Enable device code authentication in your ChatGPT security
settings and authenticate:

```bash
docker compose run --rm tokenhol codex login --device-auth
```

Check authentication and current limits:

```bash
docker compose run --rm tokenhol codex login status
docker compose run --rm tokenhol python -m tokenhol
```

Send a test notification:

```bash
docker compose run --rm tokenhol python -m tokenhol --telegram-test
```

Start the monitor:

```bash
docker compose up -d
docker compose logs -f tokenhol
```

## Adaptive polling

Tokenhol dynamically adjusts its polling interval according
to the nearest known reset deadline.

With the default configuration:

| Condition | Polling interval |
|---|---|
| Unknown reset time | 5 minutes |
| More than one hour before reset | Up to 30 minutes |
| Within one hour of reset | Up to 5 minutes |
| Imminent reset | At the reset deadline |
| Awaiting reset confirmation | 15 seconds |
| Confirmation delayed over 10 minutes | 5 minutes |
| Codex request failure | Up to 60 seconds |

The shortest applicable interval across all usage windows
is selected automatically.

POLL_INTERVAL_SECONDS controls the base interval.
No additional configuration is required.

Scheduled notifications wait for confirmation. Tokenhol also detects early
recovery when observed usage falls to zero, or when usage decreases and the
next reset timestamp moves by more than 60 seconds. Small timestamp shifts
alone do not trigger early reset alerts.

The last observed usage and timestamps are saved alongside the pending reset
deadlines in the persistent state file. Existing deadline-only state files are
read automatically; the new format is written after the first changed
observation. Early reset detection requires a prior usage observation and is
heuristic: resets between polls can be missed if usage recovers to or exceeds
the previous observed value before the next check. Polling intervals are
unchanged. The scheduler does not submit AI generation requests.


## Management

Stop the monitor:

```bash
docker compose stop
```

Update:

```bash
git pull
docker compose up -d --build
```

## Security

The reset monitor runs as a non-root user and exposes no incoming ports.
Optional notification receivers bind their HTTP ports to host loopback;
external access requires an HTTPS reverse proxy.

Codex credentials and notification state are stored in separate
persistent Docker volumes.

Do not publish your .env file or Codex credentials.
Do not run docker compose down -v unless you intend to delete
the saved authorization and notification state.

Only run this application on infrastructure you trust.

## Development

Python 3.12 or newer:

```bash
python -m pip install -e ".[dev]"
python -m ruff check .
python -m pytest -v
```

## License

MIT

## Task completion notifications (optional)

The receiver runs in a separate container without the Codex credential volume.
It only accepts signed completion events and sends a fixed message to the
configured Telegram chat. The main monitor does not need to be restarted.

From the repository directory on the server, create a separate private key file:

```bash
(umask 077; set -C; printf 'TASK_NOTIFY_KEY=%s\n' "$(openssl rand -hex 32)" > .env.notify)
docker compose -p tokenhol-notify -f compose.notify.yaml up -d --build
```

Keep `.env.notify` private. Do not commit it. The original `.env` supplies the
Telegram token and chat ID. The receiver listens on `127.0.0.1:18765` only.
To connect external clients, configure an HTTPS reverse proxy with request
size limits, connection limits and timeouts; never publish the raw HTTP port.

POST `/v1/events` with a UTF-8 JSON object containing only `event` (the string
`codex.turn.completed`) and `event_id` (a canonical random UUID v4).
Send `X-Tokenhol-Timestamp` (Unix seconds) and `X-Tokenhol-Signature` (lowercase
hex HMAC-SHA256 of timestamp + `.` + exact raw body bytes). Decode the 64-hex
key to 32 bytes before signing. Requests outside a five-minute clock window
are rejected. Accepted IDs are retained for 15 minutes; the same signed
request cannot be used twice in its validity window. At most ten events per
minute are accepted. Each accepted event reserves one delivery attempt before
contacting Telegram: uncertain or failed deliveries are not automatically
retried to avoid duplicates. No task text or project paths are transmitted.

## Notification messages

Reset alerts use Russian one-line messages and the existing optional
`TELEGRAM_ANIMATION_FILE_ID` in `.env`.

For the task notification service, optionally set
`TELEGRAM_TASK_ANIMATION_FILE_ID` in `.env.notify` to a separate Telegram
animation ID for completion alerts and `TELEGRAM_PERMISSION_ANIMATION_FILE_ID`
for permission alerts. Each animation is optional; if omitted, only the text
is sent. The API accepts the signed
`codex.turn.completed` and `codex.permission.requested` event types.
Local Codex hook setup is required to send these events automatically.
A completion alert does not independently verify that all task requirements
were fulfilled. No prompt or tool arguments are transmitted.

## Optional Yandex Station voice notifications

Create fixed spoken-phrase scenarios in the Home with Alice app and obtain a
Yandex OAuth token with `iot:control` (also `iot:view` to discover scenario IDs).
Tokenhol only invokes the configured scenario IDs using the official HTTPS API.

In the server's private `.env`, configure `YANDEX_NOTIFY_ENABLED=true`,
`YANDEX_OAUTH_TOKEN`, `YANDEX_SCENARIO_5H_RESET` and
`YANDEX_SCENARIO_WEEKLY_RESET`. In the separate private `.env.notify`, configure
`YANDEX_NOTIFY_ENABLED=true`, `YANDEX_OAUTH_TOKEN` and
`YANDEX_SCENARIO_TASK_COMPLETED`. Each ID must be the scenario UUID, not its name.
Missing IDs disable the corresponding event. Never commit either credentials file.

Voice is opt-in. Volume and time-based behavior are managed in Home with
Alice, not in Tokenhol. Permission requests are intentionally excluded.

Voice delivery is best effort, after successful Telegram text delivery (and,
for reset events, persisted state). It is attempted even if the optional GIF
fails. Yandex failure does not invalidate Telegram delivery or retry a reset.
The request has a five-second overall timeout and is not automatically retried.
A successful API response means the scenario was accepted, not that audible
playback was confirmed. No prompts, commands, or project paths are sent.

After rebuilding both services, test their voice routing independently:

```bash
docker compose exec -T tokenhol python -m yandex_notify 5h
docker compose exec -T tokenhol python -m yandex_notify weekly
docker compose -p tokenhol-notify -f compose.notify.yaml exec -T task-notify python -m yandex_notify task
```

Existing Telegram tests, polling and hooks are unchanged. No additional public port or container is required.
