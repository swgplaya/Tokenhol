import pytest

from tokenhol import (
    RateLimit,
    WindowState,
    __version__,
    format_reset,
    load_state,
    parse_rate_limits,
    plan_reset,
    save_state,
)


def make_window(duration, used=50, resets_at=1800000000):
    return {
        "windowDurationMins": duration,
        "usedPercent": used,
        "resetsAt": resets_at,
    }


def test_version():
    assert __version__ == "0.1.0"


def test_parse_both_windows():
    result = {
        "rateLimits": {
            "primary": make_window(300, 75),
            "secondary": make_window(10080, 20),
        }
    }

    limits = parse_rate_limits(result)

    assert len(limits) == 2
    assert limits[0].name == "5-hour"
    assert limits[0].used_percent == 75
    assert limits[1].name == "Weekly"
    assert limits[1].used_percent == 20


def test_weekly_only():
    result = {
        "rateLimits": {
            "primary": make_window(10080),
            "secondary": None,
        }
    }

    limits = parse_rate_limits(result)

    assert len(limits) == 1
    assert limits[0].name == "Weekly"


def test_multi_bucket_response():
    result = {
        "rateLimits": {
            "primary": make_window(300, 10),
        },
        "rateLimitsByLimitId": {
            "codex": {
                "primary": make_window(300, 90),
            }
        },
    }

    limits = parse_rate_limits(result)

    assert limits[0].used_percent == 90


def test_missing_reset_timestamp():
    result = {
        "rateLimits": {
            "primary": make_window(300, resets_at=None),
        }
    }

    limits = parse_rate_limits(result)

    assert limits[0].resets_at is None
    assert format_reset(None) == "Unavailable"


def test_missing_limits():
    with pytest.raises(RuntimeError):
        parse_rate_limits({})


def test_invalid_percentage():
    result = {
        "rateLimits": {
            "primary": make_window(300, used=-1),
        }
    }

    with pytest.raises(RuntimeError):
        parse_rate_limits(result)


def test_unsupported_window():
    result = {
        "rateLimits": {
            "primary": make_window(60),
        }
    }

    with pytest.raises(RuntimeError):
        parse_rate_limits(result)


def test_track_future_reset():
    limit = RateLimit(300, 100, 2000)
    assert plan_reset(None, limit, 1000) == (2000, False)


def test_reset_notification():
    limit = RateLimit(300, 0, None)
    assert plan_reset(2000, limit, 2000) == (None, True)


def test_new_window_after_reset():
    limit = RateLimit(300, 10, 3000)
    assert plan_reset(2000, limit, 2100) == (3000, True)


def test_ignore_expired_window_on_first_run():
    limit = RateLimit(300, 100, 1000)
    assert plan_reset(None, limit, 2000) == (None, False)


def test_reset_not_repeated():
    limit = RateLimit(300, 0, None)
    next_reset, due = plan_reset(1000, limit, 1000)

    assert due
    assert next_reset is None
    assert plan_reset(next_reset, limit, 1001) == (None, False)


def test_rescheduled_reset():
    limit = RateLimit(300, 80, 3000)
    assert plan_reset(2000, limit, 1000) == (3000, False)


def test_unused_window():
    limit = RateLimit(300, 0, 2000)
    assert plan_reset(None, limit, 1000) == (None, False)


def test_state_roundtrip(tmp_path):
    path = tmp_path / "data" / "state.json"
    state = {
        "300": WindowState(2000, 2000, 75),
        "10080": WindowState(None, None, 0),
    }

    assert load_state(path) == {}

    save_state(path, state)

    assert load_state(path) == state


def test_corrupt_state(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("invalid json", encoding="utf-8")

    with pytest.raises(RuntimeError):
        load_state(path)


def test_wait_for_confirmed_reset():
    limit = RateLimit(300, 100, 1000)

    assert plan_reset(1000, limit, 1001) == (1000, False)


def test_confirmed_reset_after_delay():
    stale = RateLimit(300, 100, 1000)
    fresh = RateLimit(300, 0, None)

    pending, notify = plan_reset(1000, stale, 1001)

    assert pending == 1000
    assert not notify
    assert plan_reset(pending, fresh, 1010) == (None, True)


def test_missing_timestamp_after_deadline():
    limit = RateLimit(300, 80, None)

    assert plan_reset(1000, limit, 1001) == (1000, False)


def test_confirmed_new_window():
    limit = RateLimit(300, 15, 3000)

    assert plan_reset(1000, limit, 1500) == (3000, True)


def test_confirmed_reset_not_repeated():
    limit = RateLimit(300, 15, 3000)

    pending, notify = plan_reset(1000, limit, 1500)

    assert notify
    assert plan_reset(pending, limit, 1501) == (3000, False)


def test_animation_disabled(monkeypatch):
    import asyncio

    import httpx

    from tokenhol import send_animation

    monkeypatch.delenv("TELEGRAM_ANIMATION_FILE_ID", raising=False)

    def handler(request):
        pytest.fail("No request expected")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            assert not await send_animation(client, "test-token", 123)

    asyncio.run(run())


def test_send_animation(monkeypatch):
    import asyncio
    import json

    import httpx

    from tokenhol import send_animation

    monkeypatch.setenv(
        "TELEGRAM_ANIMATION_FILE_ID", "test-animation-id"
    )

    def handler(request):
        assert request.method == "POST"
        assert request.url.path.endswith("/sendAnimation")

        assert json.loads(request.content) == {
            "chat_id": 123,
            "animation": "test-animation-id",
        }

        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            assert await send_animation(client, "test-token", 123)

    asyncio.run(run())


def test_animation_failure(monkeypatch):
    import asyncio

    import httpx

    from tokenhol import send_animation

    monkeypatch.setenv(
        "TELEGRAM_ANIMATION_FILE_ID", "invalid-animation-id"
    )

    def handler(request):
        return httpx.Response(400, json={"ok": False})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
        ) as client:
            with pytest.raises(RuntimeError, match="animation HTTP error"):
                await send_animation(client, "test-token", 123)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("state", "interval", "failed", "expected"),
    [
        # Unknown reset times.
        ({}, 300, False, 300),

        # Both resets are far away.
        (
            {"300": 8200, "10080": 600000},
            300, False, 1800,
        ),

        # Wake up at the one-hour boundary.
        (
            {"300": 4700, "10080": 600000},
            300, False, 100,
        ),

        # Exactly one hour before reset.
        (
            {"300": 4600, "10080": 600000},
            300, False, 300,
        ),

        # Wake up at the reset deadline.
        (
            {"300": 1120, "10080": 600000},
            300, False, 120,
        ),

        # Reset deadline reached.
        (
            {"300": 1000, "10080": 600000},
            300, False, 15,
        ),

        # Ten-minute confirmation grace period.
        (
            {"300": 400, "10080": 600000},
            300, False, 15,
        ),

        # Return to normal polling after the grace period.
        (
            {"300": 399, "10080": 600000},
            300, False, 300,
        ),

        # One usage window is unknown.
        ({"300": 8200}, 300, False, 300),

        # Weekly limit resets first.
        (
            {"300": 8200, "10080": 1005},
            300, False, 5,
        ),

        # Network failure during slow polling.
        (
            {"300": 8200, "10080": 600000},
            300, True, 60,
        ),

        # Network failure at the reset deadline.
        (
            {"300": 1000, "10080": 600000},
            300, True, 15,
        ),

        # Custom base interval.
        (
            {"300": 1500, "10080": 600000},
            120, False, 120,
        ),

        # Respect another imminent deadline.
        (
            {"300": 1000, "10080": 1001},
            300, False, 1,
        ),
    ],
)
def test_adaptive_polling(state, interval, failed, expected):
    from tokenhol import next_poll_delay

    assert next_poll_delay(
        state,
        now=1000,
        interval=interval,
        failed=failed,
    ) == expected


@pytest.mark.parametrize("duration", [300, 10080])
@pytest.mark.parametrize("current", [None, 2000, 3000])
def test_early_full_reset(duration, current):
    limit = RateLimit(duration, 0, current)
    assert plan_reset(
        2000, limit, 1000, previous_used=90, previous_observed_reset=2000,
    ) == (None, True)


@pytest.mark.parametrize("duration", [300, 10080])
def test_early_reset_after_new_usage(duration):
    limit = RateLimit(duration, 5, 3000)
    assert plan_reset(
        2000, limit, 1000, previous_used=90, previous_observed_reset=2000,
    ) == (3000, True)


def test_early_reset_without_pending_deadline():
    limit = RateLimit(300, 5, 3000)
    assert plan_reset(
        None, limit, 1000, previous_used=90, previous_observed_reset=2000,
    ) == (3000, True)


@pytest.mark.parametrize("used, current", [(90, 3000), (89, 2001), (89, None)])
def test_early_reset_requires_usage_recovery_and_new_window(used, current):
    limit = RateLimit(300, used, current)
    assert not plan_reset(
        2000, limit, 1000, previous_used=90, previous_observed_reset=2000,
    )[1]


def test_small_deadline_drift_after_deadline():
    limit = RateLimit(300, 90, 2001)
    assert plan_reset(
        2000, limit, 2000, previous_used=90, previous_observed_reset=2000,
    ) == (2000, False)


def test_legacy_state_migration(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"300": 2000, "10080": 3000}', encoding="utf-8")
    state = load_state(path)
    assert state == {
        "300": WindowState(pending_reset=2000),
        "10080": WindowState(pending_reset=3000),
    }
    save_state(path, state)
    assert load_state(path) == state


@pytest.mark.parametrize("data", [
    '{"version": 3, "windows": {}}',
    '{"version": 2, "windows": {"300": {"pending_reset": true, '
    '"observed_reset": null, "used_percent": 20}}}',
    '{"version": 2, "windows": {"300": {"pending_reset": null, '
    '"observed_reset": null, "used_percent": -1}}}',
])
def test_invalid_versioned_state(tmp_path, data):
    path = tmp_path / "state.json"
    path.write_text(data, encoding="utf-8")
    with pytest.raises(RuntimeError):
        load_state(path)


def test_monitor_persists_observations_and_detects_both_resets(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import tokenhol

    path = tmp_path / "state.json"
    monkeypatch.setenv("STATE_FILE", str(path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("POLL_INTERVAL_SECONDS", "300")
    monkeypatch.setattr(tokenhol, "time", SimpleNamespace(time=lambda: 1000))
    messages = []
    animations = []

    class EndPoll(Exception):
        pass

    async def end_poll(delay):
        raise EndPoll

    async def send(client, token, chat_id, message):
        messages.append(message)

    async def animation(client, token, chat_id):
        animations.append(chat_id)
        return True

    monkeypatch.setattr(tokenhol.asyncio, "sleep", end_poll)
    monkeypatch.setattr(tokenhol, "send_telegram", send)
    monkeypatch.setattr(tokenhol, "send_animation", animation)

    def poll(limits):
        async def read():
            return limits

        monkeypatch.setattr(tokenhol, "read_rate_limits", read)
        with pytest.raises(EndPoll):
            asyncio.run(tokenhol.monitor())

    # First observation must not notify. A later invocation reloads from disk.
    poll([RateLimit(300, 90, 2000), RateLimit(10080, 80, 5000)])
    assert not messages
    assert load_state(path)["300"].used_percent == 90
    fresh = [RateLimit(300, 3, 3000), RateLimit(10080, 0, None)]
    poll(fresh)
    assert len(messages) == 2
    assert "5-часовой лимит Codex сброшен!" in messages[0]
    assert "Недельный лимит Codex сброшен!" in messages[1]
    assert animations == [123, 123]
    assert load_state(path)["10080"].used_percent == 0
    poll(fresh)
    assert len(messages) == 2
    assert len(animations) == 2


@pytest.mark.parametrize("timestamp", [0, -1])
def test_nonpositive_reset_timestamp_is_unknown(timestamp):
    result = {"rateLimits": {"primary": make_window(300, resets_at=timestamp)}}
    assert parse_rate_limits(result)[0].resets_at is None
