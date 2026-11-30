import pytest

from tokenhol import __version__, format_reset, parse_rate_limits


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
