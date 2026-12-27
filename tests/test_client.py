import base64
import io
import json
import os
from pathlib import Path
from urllib.error import HTTPError
from uuid import UUID

import pytest

import tokenhol_client as client


def credentials(tmp_path):
    path = tmp_path / "private" / "client.json"
    client.write_private_json(path, {
        "server": "https://notify.example", "device_id": "device-1", "token": "s" * 43,
    })
    return path


@pytest.mark.parametrize("server", [
    "http://notify.example", "http://127.0.0.1:8765", "https://user:pass@notify.example",
    "https://notify.example?token=secret", "https://notify.example#secret",
    "https://notify.example:bad", "https://notify.example\\@evil.example",
    "https://notify.example\n", "file:///etc/passwd", "https:///missing-host",
    "https://notify.example/\x00", "https://notify.example\x7f",
    "https://notify.example/?", "https://notify.example/#",
])
def test_server_validation_rejects_insecure_urls(server):
    with pytest.raises(client.ClientError):
        client.validate_server(server)


def test_loopback_requires_explicit_development_opt_in():
    assert client.validate_server("http://127.0.0.1:8765/", True) == "http://127.0.0.1:8765"
    assert client.validate_server("http://[::1]:8765", True) == "http://[::1]:8765"
    with pytest.raises(client.ClientError):
        client.validate_server("http://192.168.1.1:8765", True)


def test_pairing_keeps_credentials_private(tmp_path, monkeypatch, capsys):
    path = tmp_path / "private" / "client.json"
    calls = []

    def post(server, endpoint, payload, token=None):
        calls.append((server, endpoint, payload, token))
        return {"device_id": "device-1", "token": "s" * 43}

    monkeypatch.setattr(client, "post_json", post)
    assert client.main([
        "pair", "--server", "https://notify.example/", "--code", "one-use-code",
        "--label", "My laptop", "--config", str(path),
    ]) == 0
    assert calls == [("https://notify.example", "/v2/pair", {
        "code": "one-use-code", "label": "My laptop",
    }, None)]
    assert client.read_credentials(path)["token"] == "s" * 43
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
    output = capsys.readouterr()
    assert "s" * 43 not in output.out + output.err
    assert "one-use-code" not in output.out + output.err


def test_events_never_read_or_forward_sensitive_hook_input(tmp_path, monkeypatch, capsys):
    path = credentials(tmp_path)
    captured = []

    class UnreadableInput:
        def read(self, *args):
            raise AssertionError("Hook input must never be read")

    monkeypatch.setattr(client.sys, "stdin", UnreadableInput())
    monkeypatch.setattr(client, "post_json", lambda *args: captured.append(args) or {"ok": True})
    for event in ("completed", "permission"):
        assert client.main(["notify", "--event", event, "--config", str(path)]) == 0
    assert capsys.readouterr().out == "{}\n{}\n"
    for event, call in zip(("completed", "permission"), captured, strict=True):
        server, endpoint, payload, token = call
        assert server == "https://notify.example"
        assert endpoint == "/v2/events"
        assert token == "s" * 43
        assert set(payload) == {"event", "event_id"}
        assert payload["event"] == client.EVENTS[event]
        assert UUID(payload["event_id"]).version == 4
    assert captured[0][2]["event_id"] != captured[1][2]["event_id"]


def test_failed_notification_does_not_block_codex_or_echo_details(tmp_path, monkeypatch, capsys):
    def fail(*args):
        raise client.ClientError("SECRET SERVER RESPONSE")

    monkeypatch.setattr(client, "send_notification", fail)
    assert client.main(["notify", "--event", "completed", "--config", str(tmp_path / "x")]) == 0
    output = capsys.readouterr()
    assert output.out == "{}\n"
    assert "SECRET" not in output.err
    assert "failed" in output.err


def test_install_hooks_preserves_existing_handlers_and_is_idempotent(tmp_path):
    config = credentials(tmp_path)
    hooks = tmp_path / "codex" / "hooks.json"
    original = {
        "description": "My hooks", "other": {"keep": True},
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "echo keep"}]}],
            "SessionStart": [{"matcher": "startup", "hooks": []}],
        },
    }
    client.write_private_json(hooks, original)
    client.install_hooks(config, hooks)
    first = hooks.read_text()
    client.install_hooks(config, hooks)
    assert hooks.read_text() == first
    document = json.loads(first)
    assert document["description"] == original["description"]
    assert document["other"] == original["other"]
    assert document["hooks"]["SessionStart"] == original["hooks"]["SessionStart"]
    assert document["hooks"]["Stop"][0] == original["hooks"]["Stop"][0]
    for event in ("Stop", "PermissionRequest"):
        handler = document["hooks"][event][-1]["hooks"][0]
        assert handler["async"] is True
        assert handler["timeout"] == 8
        assert str(Path(client.__file__).resolve()) in handler["command"]
        assert str(config) in handler["command"]
        assert "s" * 43 not in handler["command"]


def test_reinstall_after_client_moves_replaces_generated_handlers(tmp_path, monkeypatch):
    config = credentials(tmp_path)
    hooks = tmp_path / "hooks.json"
    unrelated = {
        "type": "command", "statusMessage": "Tokenhol notification", "command": "echo keep",
    }
    client.write_private_json(hooks, {"hooks": {"Stop": [{"hooks": [unrelated]}]}})
    client.install_hooks(config, hooks)
    original_script = str(Path(client.__file__).resolve())
    relocated = tmp_path / "moved" / "tokenhol_client.py"
    monkeypatch.setattr(client, "__file__", str(relocated))
    client.install_hooks(config, hooks)
    document = json.loads(hooks.read_text())
    assert document["hooks"]["Stop"][0]["hooks"] == [unrelated]
    for event_name in ("Stop", "PermissionRequest"):
        handlers = [
            handler for group in document["hooks"][event_name] for handler in group["hooks"]
        ]
        generated = [handler for handler in handlers if handler != unrelated]
        assert len(generated) == 1
        assert str(relocated) in generated[0]["command"]
        assert original_script not in generated[0]["command"]


@pytest.mark.parametrize("content", ["not-json", '[]', '{"hooks":{"PermissionRequest":{}}}'])
def test_invalid_existing_hooks_remain_untouched(tmp_path, content):
    config = credentials(tmp_path)
    hooks = tmp_path / "hooks.json"
    hooks.write_text(content)
    with pytest.raises(client.ClientError):
        client.install_hooks(config, hooks)
    assert hooks.read_text() == content


def test_http_timeout_and_body_are_bounded_and_redirects_disabled(monkeypatch):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append((request, timeout))
            return io.BytesIO(b'{"ok":true}')

    handlers = []

    def build(*values):
        handlers.extend(values)
        return Opener()

    monkeypatch.setattr(client, "build_opener", build)
    assert client.post_json("https://notify.example", "/v2/events", {"event": "fixed"},
                            "secret") == {"ok": True}
    request, timeout = requests[0]
    assert timeout == 5
    assert request.get_header("Authorization") == "Bearer secret"
    assert json.loads(request.data) == {"event": "fixed"}
    assert any(isinstance(handler, client.NoRedirects) for handler in handlers)
    assert client.NoRedirects().redirect_request(None, None, 302, "", {}, "https://evil") is None


def test_http_error_does_not_expose_server_body(monkeypatch):
    class Opener:
        def open(self, request, timeout):
            raise HTTPError(request.full_url, 401, "SECRET", {}, io.BytesIO(b"SECRET"))

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    with pytest.raises(client.ClientError, match=r"HTTP 401") as raised:
        client.post_json("https://notify.example", "/v2/events", {}, "secret")
    assert "SECRET" not in str(raised.value)


def test_shared_credentials_rejected(tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX permissions")
    path = credentials(tmp_path)
    path.chmod(0o644)
    with pytest.raises(client.ClientError, match="private"):
        client.read_credentials(path)


def test_tilde_hook_path_preserves_existing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = credentials(tmp_path)
    hooks = tmp_path / "hooks.json"
    original = {"description": "Keep this", "hooks": {"SessionStart": []}}
    client.write_private_json(hooks, original)
    client.install_hooks(config, Path("~/hooks.json"))
    document = json.loads(hooks.read_text())
    assert document["description"] == original["description"]
    assert document["hooks"]["SessionStart"] == []
    assert "Stop" in document["hooks"]
    assert client.read_credentials(Path("~/private/client.json"))["token"] == "s" * 43


def test_windows_hook_arguments_are_literals_even_with_shell_metacharacters():
    arguments = [
        r"C:\Python\python.exe", r"C:\a&b\tokenhol_client.py", "notify", "--config",
        r"C:\Users\O'Brien %name% $value `thing`\client.json",
    ]
    command = client.windows_command(arguments)
    prefix = "powershell.exe -NoProfile -NonInteractive -EncodedCommand "
    assert command.startswith(prefix)
    encoded = command.removeprefix(prefix)
    script = base64.b64decode(encoded, validate=True).decode("utf-16-le")
    assert script == (
        "& 'C:\\Python\\python.exe' 'C:\\a&b\\tokenhol_client.py' 'notify' '--config' "
        "'C:\\Users\\O''Brien %name% $value `thing`\\client.json'"
    )


def test_deeply_nested_hooks_fail_without_overwriting(tmp_path):
    config = credentials(tmp_path)
    hooks = tmp_path / "hooks.json"
    original = "[" * 2000 + "0" + "]" * 2000
    hooks.write_text(original)
    with pytest.raises(client.ClientError):
        client.install_hooks(config, hooks)
    assert hooks.read_text() == original


def test_control_characters_in_device_token_rejected(tmp_path):
    path = credentials(tmp_path)
    client.write_private_json(path, {
        "server": "https://notify.example", "token": "s" * 42 + "\x00",
    })
    with pytest.raises(client.ClientError, match="Invalid device token"):
        client.read_credentials(path)


def test_symlink_hooks_and_credentials_are_not_followed(tmp_path):
    config = credentials(tmp_path)
    linked_config = tmp_path / "linked-client.json"
    linked_config.symlink_to(config)
    with pytest.raises(client.ClientError, match="symbolic link"):
        client.read_credentials(linked_config)
    target = tmp_path / "existing-hooks.json"
    target.write_text('{"description":"preserve"}')
    hooks = tmp_path / "hooks.json"
    hooks.symlink_to(target)
    with pytest.raises(client.ClientError, match="symbolic link"):
        client.install_hooks(config, hooks)
    assert target.read_text() == '{"description":"preserve"}'
    assert hooks.is_symlink()
