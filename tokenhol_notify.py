"""Authenticated receiver for local Codex completion events."""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

import httpx
from aiohttp import web

from tokenhol import send_animation, send_telegram
from yandex_notify import notify_yandex

EVENT_MESSAGES = {
    "codex.turn.completed": "Codex завершил выполнение задачи!",
    "codex.permission.requested": "Codex запрашивает разрешение!",
}

MAX_SKEW = 300
REPLAY_TTL = 900
RATE_LIMIT = 10
MAX_BODY = 1024
KEY = web.AppKey("key", bytes)
STORE = web.AppKey("store", Path)
SENDER = web.AppKey("sender", object)


def claim_event(path: Path, event_id: str, now: int) -> str:
    """Reserve one delivery attempt per event, including across restarts."""
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, received INTEGER NOT NULL)"
        )
        db.execute("DELETE FROM events WHERE received < ?", (now - REPLAY_TTL,))
        if db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone():
            return "duplicate"
        count = db.execute(
            "SELECT COUNT(*) FROM events WHERE received > ?", (now - 60,)
        ).fetchone()[0]
        if count >= RATE_LIMIT:
            return "rate_limited"
        db.execute("INSERT INTO events VALUES (?, ?)", (event_id, now))
    return "accepted"


async def receive_event(request: web.Request) -> web.Response:
    stamp = request.headers.get("X-Tokenhol-Timestamp", "")
    signature = request.headers.get("X-Tokenhol-Signature", "")
    now = int(time.time())
    if not re.fullmatch(r"[0-9]{1,12}", stamp) or not re.fullmatch(r"[a-f0-9]{64}", signature):
        return web.json_response({"error": "unauthorized"}, status=401)
    if abs(now - int(stamp)) > MAX_SKEW:
        return web.json_response({"error": "unauthorized"}, status=401)
    if request.content_type != "application/json" or request.headers.get("Content-Encoding"):
        return web.json_response({"error": "unsupported content"}, status=415)
    body = await request.read()
    expected = hmac.new(request.app[KEY], stamp.encode() + b"." + body, hashlib.sha256)
    if not hmac.compare_digest(expected.hexdigest(), signature):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        event = json.loads(body)
        if not isinstance(event, dict) or set(event) != {"event", "event_id"}:
            raise ValueError
        event_type = event["event"]
        if not isinstance(event_type, str) or event_type not in EVENT_MESSAGES:
            raise ValueError
        event_id = event["event_id"]
        if not isinstance(event_id, str) or str(UUID(event_id, version=4)) != event_id:
            raise ValueError
    except (ValueError, TypeError, UnicodeError):
        return web.json_response({"error": "invalid event"}, status=400)
    try:
        result = claim_event(request.app[STORE], event_id, now)
    except sqlite3.Error:
        return web.json_response({"error": "state unavailable"}, status=503)
    if result == "duplicate":
        return web.json_response({"error": "already reserved"}, status=409)
    if result == "rate_limited":
        return web.json_response({"error": "rate limited"}, status=429)
    try:
        await request.app[SENDER](event_type)
    except (RuntimeError, httpx.HTTPError, TimeoutError):
        print("[WARN] Task notification delivery failed", flush=True)
        return web.json_response({"error": "delivery failed"}, status=502)
    print(f"[SENT] {event_type}", flush=True)
    return web.json_response({"ok": True})


def create_app(key: bytes, path: Path, sender) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY, handler_args={"auto_decompress": False})
    app[KEY] = key
    app[STORE] = path
    app[SENDER] = sender
    app.router.add_post("/v1/events", receive_event)
    return app


async def deliver_event(
    client: httpx.AsyncClient, token: str, chat_id: int, event_type: str,
) -> None:
    """Send fixed server-side text and the matching optional animation."""
    await send_telegram(client, token, chat_id, EVENT_MESSAGES[event_type])
    env_name = {
        "codex.turn.completed": "TELEGRAM_TASK_ANIMATION_FILE_ID",
        "codex.permission.requested": "TELEGRAM_PERMISSION_ANIMATION_FILE_ID",
    }[event_type]
    try:
        await send_animation(client, token, chat_id, env_name=env_name)
    except RuntimeError:
        # Text already delivered. Do not retry the whole event.
        print(f"[WARN] Animation delivery failed for {event_type}", flush=True)
    if event_type == "codex.turn.completed":
        await notify_yandex("task")


def main() -> None:
    key = os.environ.get("TASK_NOTIFY_KEY", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    try:
        chat_id = int(os.environ.get("TELEGRAM_CHAT_ID", "0"))
    except ValueError:
        raise SystemExit("Invalid Telegram chat ID") from None
    if not re.fullmatch(r"[a-f0-9]{64}", key) or not token or chat_id == 0:
        raise SystemExit("Notification credentials missing or invalid")
    path = Path("/app/data/events.sqlite3")
    os.umask(0o077)

    async def sender(event_type):
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            await deliver_event(client, token, chat_id, event_type)

    web.run_app(create_app(bytes.fromhex(key), path, sender), host="0.0.0.0",
                port=8765, access_log=None, print=None, shutdown_timeout=15)


if __name__ == "__main__":
    main()
