import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from tokenhol_service import EVENT_MESSAGES, STATE, Service, create_app
from tokenhol_store import Store


def event():
    return {"event": "codex.turn.completed", "event_id": str(uuid4())}


def credentials(store, user_id, now=1000):
    store.ensure_user(user_id, user_id)
    code = store.create_pairing(user_id, now)
    return store.pair(code, "laptop", now)


def test_user_routing_replay_revocation_and_off(tmp_path):
    store = Store(tmp_path / "state.db")
    first, second = credentials(store, 11), credentials(store, 22)
    calls = []

    def telegram(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as outbound:
            app = create_app(store, "test", client=outbound, polling=False)
            async with TestClient(TestServer(app)) as client:
                body = event()
                for item, expected_chat in [(first, 11), (second, 22)]:
                    headers = {"Authorization": f"Bearer {item['token']}"}
                    response = await client.post("/v2/events", json=body, headers=headers)
                    assert response.status == 200
                    assert calls[-1]["chat_id"] == expected_chat
                    response = await client.post("/v2/events", json=body, headers=headers)
                    assert response.status == 409
                store.set_enabled(11, False)
                response = await client.post("/v2/events", json=event(), headers={
                    "Authorization": f"Bearer {first['token']}",
                })
                assert response.status == 401
                store.set_enabled(11, True)
                assert not store.revoke_device(22, first["device_id"])
                assert store.revoke_device(11, first["device_id"])
                response = await client.post("/v2/events", json=event(), headers={
                    "Authorization": f"Bearer {first['token']}",
                })
                assert response.status == 401
        assert len(calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize("case,status", [
    ("missing_auth", 401), ("wrong_auth", 401), ("extra", 400), ("array", 400),
    ("event_array", 400), ("unknown", 400), ("uuid1", 400), ("bad_json", 400),
    ("too_large", 413), ("encoding", 415), ("content_type", 415), ("deep_array", 400),
])
def test_strict_event_validation(tmp_path, case, status):
    store = Store(tmp_path / "state.db")
    device = credentials(store, 11)
    sent = []

    async def run():
        app = create_app(store, "test", polling=False)

        async def deliver(*args):
            sent.append(args)

        app[STATE].deliver = deliver
        headers = {"Authorization": f"Bearer {device['token']}",
                   "Content-Type": "application/json"}
        payload = event()
        if case == "missing_auth":
            headers.pop("Authorization")
        elif case == "wrong_auth":
            headers["Authorization"] = "Bearer " + "a" * 43
        elif case == "extra":
            payload["chat_id"] = 22
        elif case == "array":
            payload = []
        elif case == "event_array":
            payload["event"] = []
        elif case == "unknown":
            payload["event"] = "unknown"
        elif case == "uuid1":
            payload["event_id"] = "00000000-0000-1000-8000-000000000001"
        elif case == "too_large":
            payload["extra"] = "a" * 2000
        elif case == "encoding":
            headers["Content-Encoding"] = "gzip"
        elif case == "content_type":
            headers["Content-Type"] = "text/plain"
        body = b"{" if case == "bad_json" else json.dumps(payload).encode()
        if case == "deep_array":
            body = b"[" * 1000
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v2/events", data=body, headers=headers)
            assert response.status == status
        assert not sent

    asyncio.run(run())


def test_pair_single_use_and_throttle(tmp_path):
    store = Store(tmp_path / "state.db")
    store.ensure_user(11, 11)

    async def run():
        import time

        code = store.create_pairing(11, int(time.time()))
        app = create_app(store, "test", polling=False)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v2/pair", json={"code": code, "label": "work"})
            assert response.status == 200
            body = await response.json()
            assert body["device_id"]
            assert store.authenticate(body["token"])["chat_id"] == 11
            assert response.headers["Cache-Control"] == "no-store"
            response = await client.post("/v2/pair", json={"code": code, "label": "work"})
            assert response.status == 401
            for _ in range(28):
                response = await client.post("/v2/pair", json={"code": "x" * 32, "label": "x"})
                assert response.status == 401
            response = await client.post("/v2/pair", json={"code": "x" * 32, "label": "x"})
            assert response.status == 429

    asyncio.run(run())


def test_failed_delivery_not_retried(tmp_path):
    store = Store(tmp_path / "state.db")
    device = credentials(store, 11)
    calls = []

    async def run():
        app = create_app(store, "test", polling=False)

        async def fail(*args):
            calls.append(args)
            raise RuntimeError("network uncertainty")

        app[STATE].deliver = fail
        async with TestClient(TestServer(app)) as client:
            body = event()
            headers = {"Authorization": f"Bearer {device['token']}"}
            assert (await client.post("/v2/events", json=body, headers=headers)).status == 502
            assert (await client.post("/v2/events", json=body, headers=headers)).status == 409
        assert len(calls) == 1

    asyncio.run(run())


def update(user_id=11, chat_id=11, chat_type="private", text="/pair", is_bot=False):
    return {"update_id": 1, "message": {
        "from": {"id": user_id, "is_bot": is_bot},
        "chat": {"id": chat_id, "type": chat_type}, "text": text,
    }}


def test_telegram_private_identity_and_commands(tmp_path):
    store = Store(tmp_path / "state.db")
    calls = []

    def telegram(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
            service = Service(store, "test", client)
            for invalid in [update(chat_type="group"), update(chat_id=22),
                            update(is_bot=True), update(user_id=True, chat_id=True)]:
                await service.command(invalid)
            assert not calls
            await service.command(update())
            code = calls[-1]["text"].splitlines()[-1]
            device = store.pair(code, "laptop", __import__("time").time())
            assert device is not None
            await service.command(update(text="/devices"))
            assert device["device_id"] in calls[-1]["text"]
            await service.command(update(user_id=22, chat_id=22,
                                         text=f"/revoke {device['device_id']}"))
            assert store.authenticate(device["token"]) is not None
            await service.command(update(text="/off"))
            assert store.authenticate(device["token"]) is None
            await service.command(update(text="/on"))
            assert store.authenticate(device["token"]) is not None
            await service.command(update(text=f"/revoke {device['device_id']}"))
            assert store.authenticate(device["token"]) is None

    asyncio.run(run())


def test_poll_persists_offset_before_uncertain_command(tmp_path):
    store = Store(tmp_path / "state.db")
    store.set_poll_offset(9)

    async def run():
        received_second = asyncio.Event()
        requests = []

        async def telegram(request):
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                assert body["offset"] == 9
                first = update()
                first["update_id"] = 9
                return httpx.Response(200, json={"ok": True, "result": [first]})
            assert body["offset"] == 10
            assert Store(store.path).get_poll_offset() == 10
            received_second.set()
            await asyncio.Event().wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
            service = Service(store, "test", client)

            async def fail_command(_update):
                raise RuntimeError("delivery uncertain")

            service.command = fail_command
            task = asyncio.create_task(service.poll())
            await asyncio.wait_for(received_second.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_animation_routing_preserves_text_and_recipient(tmp_path, monkeypatch):
    reset, task, permission = (str(uuid4()) for _ in range(3))
    monkeypatch.setenv("TELEGRAM_ANIMATION_FILE_ID", reset)
    monkeypatch.setenv("TELEGRAM_TASK_ANIMATION_FILE_ID", task)
    monkeypatch.setenv("TELEGRAM_PERMISSION_ANIMATION_FILE_ID", permission)
    expected = {
        "codex.limits.reset_5h": reset,
        "codex.limits.reset_weekly": reset,
        "codex.turn.completed": task,
        "codex.permission.requested": permission,
    }
    calls = []

    def telegram(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
            service = Service(Store(tmp_path / "state.db"), "test", client)
            for chat_id, (event_type, text) in enumerate(EVENT_MESSAGES.items(), start=11):
                calls.clear()
                await service.deliver(chat_id, event_type)
                messages = [("sendMessage", {"chat_id": chat_id, "text": text})]
                if event_type in expected:
                    messages.append(("sendAnimation", {
                        "chat_id": chat_id, "animation": expected[event_type],
                    }))
                assert calls == messages

    asyncio.run(run())


@pytest.mark.parametrize(("event_type", "env"), [
    ("codex.turn.completed", "TELEGRAM_TASK_ANIMATION_FILE_ID"),
    ("codex.permission.requested", "TELEGRAM_PERMISSION_ANIMATION_FILE_ID"),
    ("codex.limits.reset_5h", "TELEGRAM_ANIMATION_FILE_ID"),
    ("codex.limits.reset_weekly", "TELEGRAM_ANIMATION_FILE_ID"),
])
def test_animation_failure_does_not_repeat_delivered_text(tmp_path, monkeypatch, event_type, env):
    monkeypatch.setenv(env, str(uuid4()))
    calls = []

    def telegram(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        if calls[-1] == "sendAnimation":
            return httpx.Response(500, json={"ok": False})
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
            service = Service(Store(tmp_path / "state.db"), "test", client)
            await service.deliver(11, event_type)
        assert calls == ["sendMessage", "sendAnimation"]

    asyncio.run(run())
