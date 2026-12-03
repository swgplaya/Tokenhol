import asyncio
import hashlib
import hmac
import json
import time
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from tokenhol_notify import claim_event, create_app

KEY = bytes.fromhex("a" * 64)


def signed(event=None, *, stamp=None, key=KEY):
    body = json.dumps(event or {"event": "codex.turn.completed", "event_id": str(uuid4())}).encode()
    timestamp = str(int(time.time()) if stamp is None else stamp)
    signature = hmac.new(key, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {
        "Content-Type": "application/json",
        "X-Tokenhol-Timestamp": timestamp,
        "X-Tokenhol-Signature": signature,
    }


@pytest.mark.parametrize("case, status", [
    ("valid", 200), ("wrong_key", 401), ("expired", 401), ("future", 401),
    ("tampered", 401), ("extra", 400), ("wrong_event", 400), ("bad_id", 400),
    ("missing", 401), ("large", 413), ("failure", 502),
])
def test_endpoint(tmp_path, case, status):
    calls = []

    async def sender(event_type):
        calls.append(event_type)
        if case == "failure":
            raise RuntimeError("network")

    async def run():
        body, headers = signed()
        if case == "wrong_key":
            body, headers = signed(key=b"wrong")
        elif case == "expired":
            body, headers = signed(stamp=int(time.time()) - 301)
        elif case == "future":
            body, headers = signed(stamp=int(time.time()) + 301)
        elif case == "tampered":
            body += b" "
        elif case in {"extra", "wrong_event", "bad_id", "large"}:
            event = {"event": "codex.turn.completed", "event_id": str(uuid4())}
            if case == "extra":
                event["chat_id"] = 123
            elif case == "wrong_event":
                event["event"] = "other"
            elif case == "bad_id":
                event["event_id"] = "not-a-uuid"
            else:
                event["extra"] = "x" * 2048
            body, headers = signed(event)
        elif case == "missing":
            headers.pop("X-Tokenhol-Signature")
        app = create_app(KEY, tmp_path / "events.db", sender)
        async with TestClient(TestServer(app)) as client:
            async with client.post("/v1/events", data=body, headers=headers) as response:
                assert response.status == status
            if case in {"valid", "failure"}:
                async with client.post("/v1/events", data=body, headers=headers) as response:
                    assert response.status == 409
        assert calls == (["codex.turn.completed"] if case in {"valid", "failure"} else [])

    asyncio.run(run())


def test_persistent_replay_and_rate_limit(tmp_path):
    path = tmp_path / "events.db"
    event_id = str(uuid4())
    assert claim_event(path, event_id, 1000) == "accepted"
    assert claim_event(path, event_id, 1001) == "duplicate"
    for _ in range(9):
        assert claim_event(path, str(uuid4()), 1001) == "accepted"
    assert claim_event(path, str(uuid4()), 1001) == "rate_limited"
    assert claim_event(path, str(uuid4()), 1062) == "accepted"
    assert claim_event(path, event_id, 1901) == "accepted"



def test_permission_event(tmp_path):
    calls = []

    async def sender(event_type):
        calls.append(event_type)

    async def run():
        body, headers = signed({
            "event": "codex.permission.requested", "event_id": str(uuid4()),
        })
        app = create_app(KEY, tmp_path / "events.db", sender)
        async with (
            TestClient(TestServer(app)) as client,
            client.post("/v1/events", data=body, headers=headers) as response,
        ):
            assert response.status == 200
        assert calls == ["codex.permission.requested"]

    asyncio.run(run())


@pytest.mark.parametrize(("event_type", "file_id", "gif_error", "expected"), [
    ("codex.turn.completed", "task-gif", False, ["sendMessage", "sendAnimation"]),
    ("codex.turn.completed", "", False, ["sendMessage"]),
    ("codex.turn.completed", "task-gif", True, ["sendMessage", "sendAnimation"]),
    ("codex.permission.requested", "permission-gif", False, ["sendMessage", "sendAnimation"]),
    ("codex.permission.requested", "", False, ["sendMessage"]),
    ("codex.permission.requested", "permission-gif", True, ["sendMessage", "sendAnimation"]),
])
def test_event_delivery(monkeypatch, event_type, file_id, gif_error, expected):
    import httpx

    from tokenhol_notify import deliver_event

    monkeypatch.setenv("TELEGRAM_ANIMATION_FILE_ID", "reset-gif")
    monkeypatch.setenv("TELEGRAM_TASK_ANIMATION_FILE_ID", "other-task-gif")
    monkeypatch.setenv("TELEGRAM_PERMISSION_ANIMATION_FILE_ID", "other-permission-gif")
    env_name = {
        "codex.turn.completed": "TELEGRAM_TASK_ANIMATION_FILE_ID",
        "codex.permission.requested": "TELEGRAM_PERMISSION_ANIMATION_FILE_ID",
    }[event_type]
    monkeypatch.setenv(env_name, file_id)
    calls = []

    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        calls.append(method)
        assert payload["chat_id"] == 123
        if method == "sendMessage":
            assert payload["text"] == {
                "codex.turn.completed": "Codex завершил выполнение задачи!",
                "codex.permission.requested": "Codex запрашивает разрешение!",
            }[event_type]
        else:
            assert payload["animation"] == file_id
            if gif_error:
                return httpx.Response(400, json={"ok": False})
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await deliver_event(client, "fake-token", 123, event_type)

    asyncio.run(run())
    assert calls == expected


@pytest.mark.parametrize(("duration", "message"), [
    (300, "5-часовой лимит Codex сброшен!"),
    (10080, "Недельный лимит Codex сброшен!"),
])
def test_reset_message_russian(duration, message):
    from tokenhol import RateLimit, reset_message

    assert reset_message(RateLimit(duration, 0, None)) == message
