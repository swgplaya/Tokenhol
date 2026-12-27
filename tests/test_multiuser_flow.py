"""Exercise the local client against real HTTP while Telegram stays mocked."""

import asyncio
import json

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tokenhol_client import (
    ClientError,
    install_hooks,
    pair_device,
    read_credentials,
    send_notification,
)
from tokenhol_service import EVENT_MESSAGES, STATE, create_app
from tokenhol_store import Store


def private_command(user_id, text):
    return {"message": {
        "from": {"id": user_id, "is_bot": False},
        "chat": {"id": user_id, "type": "private"},
        "text": text,
    }}


def test_real_client_pair_hooks_routing_and_persistent_access(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_TASK_ANIMATION_FILE_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_PERMISSION_ANIMATION_FILE_ID", raising=False)
    database = tmp_path / "relay.sqlite3"
    configs = {11: tmp_path / "first" / "client.json", 22: tmp_path / "second" / "client.json"}
    messages = []
    event_bodies = []

    def telegram(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.path.endswith("/sendMessage")
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    @web.middleware
    async def observe_events(request, handler):
        if request.path == "/v2/events":
            event_bodies.append(await request.json())
        return await handler(request)

    def app_for(store, outbound):
        app = create_app(store, "test-bot", client=outbound, polling=False)
        app.middlewares.append(observe_events)
        return app

    def notices():
        return [message for message in messages if message["text"] in EVENT_MESSAGES.values()]

    async def run():
        store = Store(database)
        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as outbound:
            app = app_for(store, outbound)
            async with TestServer(app) as server:
                base_url = str(server.make_url("/")).rstrip("/")
                port = server.port
                service = app[STATE]
                for user_id in configs:
                    await service.command(private_command(user_id, "/start"))
                    await service.command(private_command(user_id, "/pair"))
                    code = messages[-1]["text"].splitlines()[-1]
                    assert messages[-1]["chat_id"] == user_id
                    await asyncio.to_thread(
                        pair_device, configs[user_id], base_url, code, f"Laptop {user_id}", True,
                    )
                    with pytest.raises(ClientError, match="HTTP 401"):
                        await asyncio.to_thread(
                            pair_device, tmp_path / "replay.json", base_url, code, "Replay", True,
                        )

                first = read_credentials(configs[11])
                second = read_credentials(configs[22])
                assert first["device_id"] != second["device_id"]
                assert first["token"] != second["token"]

                hooks_path = tmp_path / "codex" / "hooks.json"
                hooks_path.parent.mkdir()
                existing = {
                    "description": "User-managed settings",
                    "hooks": {
                        "Stop": [{"hooks": [{"type": "command", "command": "echo '{}'"}]}],
                        "SessionStart": [{"hooks": [{"type": "command", "command": "echo ready"}]}],
                    },
                }
                hooks_path.write_text(json.dumps(existing), encoding="utf-8")
                await asyncio.to_thread(install_hooks, configs[11], hooks_path)
                installed = json.loads(hooks_path.read_text(encoding="utf-8"))
                assert installed["description"] == existing["description"]
                assert installed["hooks"]["SessionStart"] == existing["hooks"]["SessionStart"]
                assert installed["hooks"]["Stop"][0] == existing["hooks"]["Stop"][0]
                await asyncio.to_thread(install_hooks, configs[11], hooks_path)
                assert json.loads(hooks_path.read_text(encoding="utf-8")) == installed

                # Execute the installed commands, including private hook input that must stay local.
                for hook_event in ("Stop", "PermissionRequest"):
                    handler = installed["hooks"][hook_event][-1]["hooks"][0]
                    assert handler["async"] is True
                    process = await asyncio.create_subprocess_shell(
                        handler["command"], stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(process.communicate(
                        b'{"prompt":"PRIVATE PROMPT","cwd":"/private/project",'
                        b'"tool_input":{"command":"PRIVATE COMMAND"}}',
                    ), timeout=10)
                    assert process.returncode == 0
                    assert json.loads(stdout) == {}
                    assert stderr == b""
                await asyncio.to_thread(send_notification, configs[22], "completed")
                assert [(message["chat_id"], message["text"]) for message in notices()] == [
                    (11, EVENT_MESSAGES["codex.turn.completed"]),
                    (11, EVENT_MESSAGES["codex.permission.requested"]),
                    (22, EVENT_MESSAGES["codex.turn.completed"]),
                ]
                assert len(event_bodies) == 3
                for body in event_bodies:
                    assert set(body) == {"event", "event_id"}
                    assert "PRIVATE" not in json.dumps(body)

                # Another user's management command cannot revoke this computer.
                await service.command(private_command(22, f"/revoke {first['device_id']}"))
                await asyncio.to_thread(send_notification, configs[11], "completed")
                await service.command(private_command(11, "/off"))
                before = len(notices())
                with pytest.raises(ClientError, match="HTTP 401"):
                    await asyncio.to_thread(send_notification, configs[11], "permission")
                assert len(notices()) == before
                await asyncio.to_thread(send_notification, configs[22], "permission")

            # A fresh application and Store on the same address retain credentials and /off state.
            restarted = app_for(Store(database), outbound)
            async with TestServer(restarted, port=port):
                with pytest.raises(ClientError, match="HTTP 401"):
                    await asyncio.to_thread(send_notification, configs[11], "completed")
                service = restarted[STATE]
                await service.command(private_command(11, "/on"))
                await asyncio.to_thread(send_notification, configs[11], "permission")
                assert notices()[-1]["chat_id"] == 11
                await service.command(private_command(11, f"/revoke {first['device_id']}"))
                before = len(notices())
                with pytest.raises(ClientError, match="HTTP 401"):
                    await asyncio.to_thread(send_notification, configs[11], "completed")
                assert len(notices()) == before
                await asyncio.to_thread(send_notification, configs[22], "completed")
                assert notices()[-1]["chat_id"] == 22
                assert read_credentials(configs[22]) == second

    asyncio.run(run())
