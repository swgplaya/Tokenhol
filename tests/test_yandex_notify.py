import asyncio
from uuid import UUID

import httpx
import pytest

from yandex_notify import SCENARIOS, notify_yandex

SCENARIO = str(UUID(int=1))


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("YANDEX_NOTIFY_ENABLED", "true")
    monkeypatch.setenv("YANDEX_OAUTH_TOKEN", "test-token")
    for key in SCENARIOS.values():
        monkeypatch.setenv(key, SCENARIO)


def run(event, handler, **kwargs):
    async def execute():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await notify_yandex(event, client=client, **kwargs)

    return asyncio.run(execute())


def no_request(request):
    pytest.fail("Unexpected network request")


@pytest.mark.parametrize("event", ["5h", "weekly", "task"])
def test_routing(monkeypatch, event):
    scenario = str(UUID(int=2))
    monkeypatch.setenv(SCENARIOS[event], scenario)

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == f"https://api.iot.yandex.net/v1.0/scenarios/{scenario}/actions"
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(200, json={"status": "ok", "request_id": "test-id"})

    assert run(event, handler) == "sent"


def test_disabled(monkeypatch):
    monkeypatch.delenv("YANDEX_NOTIFY_ENABLED")
    assert run("task", no_request) == "disabled"


def test_permission_not_supported():
    assert run("permission", no_request) == "unsupported"


def test_missing_scenario(monkeypatch):
    monkeypatch.delenv(SCENARIOS["task"])
    assert run("task", no_request) == "unconfigured"


@pytest.mark.parametrize(("key", "value"), [
    ("YANDEX_NOTIFY_ENABLED", "typo"),
    ("YANDEX_OAUTH_TOKEN", ""),
    ("YANDEX_SCENARIO_TASK_COMPLETED", "bad-id"),
])
def test_bad_configuration(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert run("task", no_request) == "failed"


@pytest.mark.parametrize("status", [301, 401, 404, 429, 500])
def test_http_failure_no_retry(status, capsys):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://example.com"})

    assert run("task", handler) == "failed"
    assert len(calls) == 1
    assert "test-token" not in capsys.readouterr().out


def test_api_failure():
    assert run("task", lambda _: httpx.Response(200, json={"status": "error"})) == "failed"


def test_network_failure(capsys):
    def handler(request):
        raise httpx.ConnectError("test-token", request=request)

    assert run("task", handler) == "failed"
    assert "test-token" not in capsys.readouterr().out
