"""Exercise the standalone Linux installer and the exact commands given to Codex."""

import asyncio
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import tokenhol_client as client

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux installer")


def test_linux_setup_and_hook_delivery_after_removing_checkout(tmp_path):
    home = tmp_path / "Sam's home"
    home.mkdir()
    data = home / "user data"
    codex = home / "Codex $test"
    codex.mkdir()
    hooks = codex / "hooks.json"
    hooks.write_text('{"hooks":{"SessionStart":[]}}')
    config = home / ".config/tokenhol/client.json"
    script = data / "tokenhol/tokenhol_client.py"
    download = tmp_path / "download.py"
    shutil.copyfile(client.__file__, download)
    env = {"HOME": str(home), "CODEX_HOME": str(codex), "XDG_DATA_HOME": str(data), "PATH": ""}
    token = "s" * 43
    code = "-one-use-code"
    events = []
    pairs = []

    async def pair(request):
        pairs.append(await request.json())
        return web.json_response({"token": token, "device_id": "device-1"})

    async def event(request):
        assert request.headers["Authorization"] == f"Bearer {token}"
        events.append(await request.json())
        return web.json_response({"ok": True})

    async def execute(*args, stdin=b""):
        result = await asyncio.to_thread(
            subprocess.run, args, input=stdin, cwd=home, env=env, capture_output=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == b""
        assert token.encode() not in result.stdout and code.encode() not in result.stdout
        return result.stdout

    async def run():
        app = web.Application()
        app.router.add_post("/v2/pair", pair)
        app.router.add_post("/v2/events", event)
        async with TestServer(app) as server:
            await execute(
                sys.executable, "-I", download, "setup-linux",
                "--server", str(server.make_url("/")),
                "--allow-local-http", "--label", "Linux laptop", stdin=(code + "\n").encode(),
            )
            download.unlink()
            original = hooks.read_text()
            await execute(sys.executable, "-I", script, "setup-linux")
            assert hooks.read_text() == original
            assert token not in original and code not in original
            assert pairs == [{"code": code, "label": "Linux laptop"}]
            assert config.stat().st_mode & 0o777 == script.stat().st_mode & 0o777 == 0o600
            installed = json.loads(original)["hooks"]
            assert installed["SessionStart"] == []

            # A project's Python modules must not run with the device credentials.
            (home / "json.py").write_text("raise RuntimeError('project import')")
            env["PYTHONPATH"] = str(home)
            for name in ("Stop", "PermissionRequest"):
                [group] = installed[name]
                [handler] = group["hooks"]
                assert handler["async"] is (name == "PermissionRequest")
                assert shlex.split(handler["command"])[:3] == [
                    str(Path(sys.executable).resolve()), "-I", str(script),
                ]
                payload = {"hook_event_name": name, "prompt": "PRIVATE" * 65536}
                out = await execute(
                    "/bin/sh", "-c", handler["command"], stdin=json.dumps(payload).encode(),
                )
                assert json.loads(out) == {}
            assert [e["event"] for e in events] == list(client.EVENTS.values())
            assert all(set(e) == {"event", "event_id"} for e in events)
            assert all(UUID(e["event_id"]).version == 4 for e in events)

    asyncio.run(run())


def test_linux_upgrade_preserves_pairing_and_replaces_old_handlers(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", "relative")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    config = client.default_config()
    hooks = client.default_hooks()
    client.write_private_json(config, {"server": "https://relay.example", "token": "s" * 43})
    client.install_hooks(config, hooks)
    before = hooks.read_bytes()
    assert client.main(["setup-linux", "--server", "https://other.example"]) == 1
    assert hooks.read_bytes() == before
    assert client.main(["setup-linux"]) == 0
    assert (tmp_path / ".local/share/tokenhol/tokenhol_client.py").is_file()
    for groups in json.loads(hooks.read_bytes())["hooks"].values():
        [group] = groups
        [handler] = group["hooks"]
        assert "-I" in shlex.split(handler["command"])
    assert client.read_credentials(config)["server"] == "https://relay.example"


def test_linux_preflight_protects_files_and_pair_code(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(client, "pair_device", lambda *args: pytest.fail("unexpected pairing"))
    hooks = client.default_hooks()
    script = tmp_path / "tokenhol/tokenhol_client.py"
    setup = ["setup-linux", "--server", "https://relay.example"]
    hooks.write_text("invalid json")
    assert client.main(setup) == 1
    assert hooks.read_text() == "invalid json"
    assert not script.exists()
    hooks.write_text("{}")
    assert client.main([*setup, "--config", str(hooks)]) == 1
    script.parent.mkdir()
    script.symlink_to(tmp_path / "another_file")
    assert client.main(setup) == 1
    assert script.is_symlink()
    assert hooks.read_text() == "{}"
