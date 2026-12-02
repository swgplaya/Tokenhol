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

No database. No Telegram bot framework. No separate OpenAI API key.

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

Tokenhol runs as a non-root user and exposes no incoming ports.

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
