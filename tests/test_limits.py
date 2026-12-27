import asyncio
import json
import sqlite3
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

import tokenhol
import tokenhol_limits as watcher
from tokenhol_client import ClientError
from tokenhol_service import LIMIT_MESSAGES, STATE, create_app
from tokenhol_store import Store


def paired(store, user):
    store.ensure_user(user, user)
    return store.pair(store.create_pairing(user, 1000), "PC", 1000)


def test_v1_migration_keeps_pairing_and_requires_explicit_opt_in(tmp_path):
    path = tmp_path / "relay.db"
    with sqlite3.connect(path) as db:
        Store._migrate_v1(db)
        db.execute("PRAGMA user_version = 1")
        db.execute("INSERT INTO users VALUES (11, 11, 1)")
        db.execute("INSERT INTO devices VALUES ('pc', 11, 'Home', 'existing', 0)")
    store = Store(path)
    assert store.list_devices(11) == [{"id": "pc", "label": "Home"}]
    assert store.limit_source(11) is None
    assert store.claim_event("pc", "x", 1, require_limits=True) == "unauthorized"
    assert store.claim_event("pc", "x", 1) == "accepted"
    assert store.select_limit_source(11, "pc")
    assert Store(path).limit_source(11)["id"] == "pc"
    store.revoke_device(11, "pc")
    assert store.limit_source(11) is None
    assert not store.select_limit_source(11, "pc")


def test_private_selection_switch_and_disable_preserve_other_users_and_hooks(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_ANIMATION_FILE_ID", raising=False)
    store = Store(tmp_path / "relay.db")
    a, b, other = paired(store, 11), paired(store, 11), paired(store, 22)
    sent = []

    def telegram(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as outbound:
            app = create_app(store, "test", client=outbound, polling=False)

            async def select(user, target):
                await app[STATE].command({"message": {
                    "from": {"id": user, "is_bot": False},
                    "chat": {"id": user, "type": "private"},
                    "text": f"/limits {target}",
                }})

            async with TestClient(TestServer(app)) as client:
                async def send(device, event="codex.limits.reset_5h", **extra):
                    response = await client.post("/v2/events", headers={
                        "Authorization": "Bearer " + device["token"],
                    }, json={"event": event, "event_id": str(uuid4()), **extra})
                    return response.status

                assert await send(a) == 401
                await select(11, a["device_id"])
                await select(22, other["device_id"])
                await select(11, other["device_id"])
                assert store.limit_source(11)["id"] == a["device_id"]
                sent.clear()
                assert await send(b, "codex.limits.login_started") == 401
                assert await send(a, "codex.limits.login_started", code="PRIVATE") == 400
                assert await send(a, "codex.limits.login_started", url="example") == 400
                assert not sent
                assert await send(a) == 200
                assert await send(other, "codex.limits.reset_weekly") == 200
                assert sent == [
                    {"chat_id": 11, "text": LIMIT_MESSAGES["codex.limits.reset_5h"]},
                    {"chat_id": 22, "text": LIMIT_MESSAGES["codex.limits.reset_weekly"]},
                ]
                await select(11, b["device_id"])
                assert await send(a) == 401
                assert await send(b) == 200
                await select(11, "off")
                assert await send(b) == 401
                assert await send(b, "codex.turn.completed") == 200
                assert await send(other) == 200

    asyncio.run(run())


def test_local_sign_in_and_real_rpc_flow_only_send_fixed_events(tmp_path, monkeypatch, capfd):
    # Substitute a local CLI process. Both its terminal and RPC output contain private data.
    cli = tmp_path / "fake_cli.py"
    cli.write_text("""
import json, sys
if sys.argv[1:] == ["login", "status"]:
    sys.exit(1)
if sys.argv[1:] == ["login", "--device-auth"]:
    print("PRIVATE TERMINAL CODE")
    sys.exit(0)
assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "account/rateLimits/read":
        result = {"private": "PRIVATE RPC", "rateLimits": {
            "primary": {"windowDurationMins": 300, "usedPercent": 0, "resetsAt": None},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 0, "resetsAt": None}
        }}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")

    def command(*args):
        return [sys.executable, str(cli), *args]

    monkeypatch.setattr(tokenhol, "codex_cli", command)
    monkeypatch.setattr(watcher, "codex_cli", command)
    store = Store(tmp_path / "relay.db")
    device = paired(store, 11)
    store.select_limit_source(11, device["device_id"])
    path = watcher.state_path(tmp_path / "client.json", device)
    tokenhol.save_state(path, {
        "300": tokenhol.WindowState(1000, 1000, 42),
        "10080": tokenhol.WindowState(2000, 2000, 88),
    })
    messages = []

    def telegram(request):
        body = json.loads(request.content)
        assert body["chat_id"] == 11
        messages.append(body["text"])
        return httpx.Response(200, json={"ok": True})

    async def stop_after_poll(_delay):
        raise asyncio.CancelledError

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as outbound:
            app = create_app(store, "test", client=outbound, polling=False)
            async with TestServer(app) as server:
                device["server"] = str(server.make_url("/")).rstrip("/")
                assert await asyncio.to_thread(watcher.login, device)
                for _ in range(2):
                    with monkeypatch.context() as scoped:
                        scoped.setattr(watcher, "wait_for_poll", stop_after_poll)
                        with pytest.raises(asyncio.CancelledError):
                            await watcher.monitor(device, path)

    asyncio.run(run())
    assert "PRIVATE TERMINAL CODE" in capfd.readouterr().out
    assert messages == [LIMIT_MESSAGES[f"codex.limits.{event}"] for event in (
        "login_started", "ready", "reset_5h", "reset_weekly", "ready",
    )]
    assert "PRIVATE" not in str(messages)
    assert "PRIVATE" not in path.read_text()


@pytest.mark.parametrize("signed_in", [True, False])
def test_existing_session_or_failed_login(monkeypatch, signed_in):
    events = []
    monkeypatch.setattr(watcher, "codex_cli", lambda *args: list(args))
    monkeypatch.setattr(watcher, "post_event", lambda _, event: events.append(event))

    def run(args, **kwargs):
        if args == ["login", "status"]:
            return subprocess.CompletedProcess(args, 0 if signed_in else 1)
        assert not signed_in
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(subprocess, "run", run)
    if signed_in:
        assert watcher.login({}) is False
        assert events == []
    else:
        with pytest.raises(ClientError):
            watcher.login({})
        assert events == ["codex.limits.login_started", "codex.limits.login_failed"]


def test_read_outage_and_recovery_only_announce_transitions(monkeypatch, tmp_path, capsys):
    observations = iter([False, False, True, False, True, False, False, False, False, True])
    events = []

    async def read():
        if not next(observations):
            raise RuntimeError("PRIVATE RPC ERROR")
        return [tokenhol.RateLimit(300, 10, None)]

    delays = []

    async def wait(delay):
        delays.append(delay)
        if len(delays) == 10:
            raise asyncio.CancelledError

    monkeypatch.setattr(watcher, "read_rate_limits", read)
    monkeypatch.setattr(watcher, "wait_for_poll", wait)
    monkeypatch.setattr(watcher, "post_event", lambda _, event: events.append(event))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watcher.monitor({}, tmp_path / "state.json"))
    assert events == ["codex.limits.unavailable", "codex.limits.ready"] * 2
    assert "PRIVATE" not in capsys.readouterr().err
    assert delays[0] == 60
