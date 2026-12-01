import pytest

from tokenhol import (
    RateLimit,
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
    state = {"300": 2000, "10080": 3000}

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
