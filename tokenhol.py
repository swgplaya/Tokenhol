"""Tokenhol - Codex limit reset notifier."""

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from yandex_notify import notify_yandex

__version__ = "0.1.0"

WINDOW_NAMES = {
    300: "5-hour",
    10080: "Weekly",
}

RPC_TIMEOUT = 30
RESET_TIMESTAMP_TOLERANCE = 60
STATE_VERSION = 2


@dataclass(frozen=True)
class RateLimit:
    duration_minutes: int
    used_percent: int
    resets_at: int | None

    @property
    def name(self) -> str:
        return WINDOW_NAMES[self.duration_minutes]


def parse_rate_limits(result: dict) -> list[RateLimit]:
    """Extract supported Codex usage windows."""

    buckets = result.get("rateLimitsByLimitId") or {}
    snapshot = buckets.get("codex") or result.get("rateLimits") or {}

    if snapshot.get("limitId") not in (None, "codex"):
        raise RuntimeError("Codex usage bucket not found")

    limits = {}

    for key in ("primary", "secondary"):
        window = snapshot.get(key)

        if not isinstance(window, dict):
            continue

        duration = window.get("windowDurationMins")
        used = window.get("usedPercent")
        resets_at = window.get("resetsAt")

        if duration not in WINDOW_NAMES:
            continue

        if type(used) is not int or used < 0:
            raise RuntimeError("Invalid usage percentage")

        if resets_at is not None and type(resets_at) is not int:
            raise RuntimeError("Invalid reset timestamp")

        if resets_at is not None and resets_at <= 0:
            resets_at = None

        limits[duration] = RateLimit(
            duration_minutes=duration,
            used_percent=used,
            resets_at=resets_at,
        )

    if not limits:
        raise RuntimeError("No supported Codex usage windows found")

    return sorted(
        limits.values(),
        key=lambda limit: limit.duration_minutes,
    )


def codex_cli(*args: str) -> list[str]:
    """Resolve Codex CLI on Windows and Linux."""

    executable = os.getenv("CODEX_EXECUTABLE", "codex")
    resolved = shutil.which(executable)

    if resolved is None:
        raise RuntimeError(
            "Codex CLI not found. Install Codex and check PATH."
        )

    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/c",
            resolved,
            *args,
        ]

    return [resolved, *args]


def codex_command() -> list[str]:
    return codex_cli("app-server", "--listen", "stdio://")


async def send_rpc(
    process: asyncio.subprocess.Process,
    message: dict,
) -> None:
    """Send a newline-delimited JSON-RPC message."""

    if process.stdin is None:
        raise RuntimeError("Codex stdin is unavailable")

    payload = json.dumps(message) + "\n"

    process.stdin.write(payload.encode("utf-8"))
    await process.stdin.drain()


async def receive_rpc(
    process: asyncio.subprocess.Process,
    request_id: int,
) -> dict:
    """Read the response matching a request ID."""

    if process.stdout is None:
        raise RuntimeError("Codex stdout is unavailable")

    while True:
        line = await process.stdout.readline()

        if not line:
            raise RuntimeError(
                "Codex App Server closed the connection"
            )

        try:
            message = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("Invalid Codex RPC response") from exc

        if not isinstance(message, dict):
            continue

        # Ignore unsolicited notifications.
        if message.get("id") != request_id:
            continue

        if "error" in message:
            error = message["error"]
            code = error.get("code", "unknown")
            raise RuntimeError(f"Codex RPC error: {code}")

        result = message.get("result")

        if not isinstance(result, dict):
            raise RuntimeError("Invalid Codex RPC result")

        return result


async def read_rate_limits() -> list[RateLimit]:
    """Read account limits using the authenticated Codex CLI."""

    process = await asyncio.create_subprocess_exec(
        *codex_command(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    try:
        async with asyncio.timeout(RPC_TIMEOUT):
            await send_rpc(
                process,
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "tokenhol",
                            "version": __version__,
                        }
                    },
                },
            )

            await receive_rpc(process, 1)

            await send_rpc(
                process,
                {"method": "initialized"},
            )

            await send_rpc(
                process,
                {
                    "id": 2,
                    "method": "account/rateLimits/read",
                    "params": {},
                },
            )

            result = await receive_rpc(process, 2)

            return parse_rate_limits(result)

    finally:
        if process.stdin is not None:
            process.stdin.close()

        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()

            await asyncio.wait_for(process.wait(), timeout=3)


def format_reset(timestamp: int | None) -> str:
    """Display reset time in the local timezone."""

    if timestamp is None:
        return "Unavailable"

    return (
        datetime.fromtimestamp(timestamp, tz=UTC)
        .astimezone()
        .strftime("%Y-%m-%d %H:%M:%S %Z")
    )


def load_env() -> None:
    """Load simple KEY=VALUE settings from .env."""

    path = Path(".env")

    if not path.is_file():
        return

    allowed = {
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "CODEX_EXECUTABLE",
        "POLL_INTERVAL_SECONDS",
        "STATE_FILE",
        "TELEGRAM_ANIMATION_FILE_ID",
    }

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        key, separator, value = line.partition("=")
        key = key.strip()

        if separator and key in allowed:
            value = value.strip()

            if len(value) >= 2 and value[0] == value[-1] in ("'", '"'):
                value = value[1:-1]

            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class WindowState:
    pending_reset: int | None = None
    observed_reset: int | None = None
    used_percent: int | None = None


def load_state(path: Path) -> dict[str, WindowState]:
    """Load persisted observations, including legacy deadline-only files."""

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}

    try:
        payload = json.loads(raw)
    except ValueError:
        raise RuntimeError("Invalid state file") from None

    if not isinstance(payload, dict):
        raise RuntimeError("Invalid state file")

    legacy = "version" not in payload
    if legacy:
        windows = payload
    else:
        if type(payload["version"]) is not int or payload["version"] != STATE_VERSION:
            raise RuntimeError("Unsupported state version")
        windows = payload.get("windows")
        if not isinstance(windows, dict):
            raise RuntimeError("Invalid state windows")

    state = {}
    for key, value in windows.items():
        if key not in {str(duration) for duration in WINDOW_NAMES}:
            raise RuntimeError("Invalid state window")

        if legacy:
            if type(value) is not int or value <= 0:
                raise RuntimeError("Invalid state timestamp")
            state[key] = WindowState(pending_reset=value)
            continue

        if not isinstance(value, dict) or set(value) != {
            "pending_reset", "observed_reset", "used_percent"
        }:
            raise RuntimeError("Invalid window state")

        for field in ("pending_reset", "observed_reset"):
            timestamp = value[field]
            if timestamp is not None and (type(timestamp) is not int or timestamp <= 0):
                raise RuntimeError("Invalid state timestamp")

        used = value["used_percent"]
        if used is not None and (type(used) is not int or used < 0):
            raise RuntimeError("Invalid state usage percentage")

        state[key] = WindowState(**value)

    return state


def save_state(path: Path, state: dict[str, WindowState]) -> None:
    """Persist deadlines and observations together using atomic replacement."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    payload = {
        "version": STATE_VERSION,
        "windows": {key: asdict(value) for key, value in state.items()},
    }
    temporary.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def pending_deadlines(state: dict[str, WindowState]) -> dict[str, int]:
    """Project persisted state onto the existing adaptive scheduler."""

    return {
        key: window.pending_reset
        for key, window in state.items()
        if window.pending_reset is not None
    }


def plan_reset(
    previous: int | None,
    limit: RateLimit,
    now: int,
    *,
    previous_used: int | None = None,
    previous_observed_reset: int | None = None,
) -> tuple[int | None, bool]:
    """Detect scheduled resets and early recovery from observed usage."""

    current = limit.resets_at
    due = previous is not None and previous <= now
    reference = previous_observed_reset if previous_observed_reset is not None else previous
    usage_decreased = previous_used is not None and limit.used_percent < previous_used
    window_changed = (
        reference is not None
        and current is not None
        and current > now
        and abs(current - reference) > RESET_TIMESTAMP_TOLERANCE
    )
    recovered = usage_decreased and (limit.used_percent == 0 or window_changed)

    if due or recovered:
        confirmed = recovered or limit.used_percent == 0 or (
            previous is not None
            and previous <= now
            and current is not None
            and current > now
            and current > previous + RESET_TIMESTAMP_TOLERANCE
        )

        if not confirmed:
            return previous, False

        if (
            current is not None
            and current > now
            and limit.used_percent > 0
        ):
            return current, True

        return None, True

    if (
        current is not None
        and current > now
        and limit.used_percent > 0
    ):
        return current, False

    if current is None and limit.used_percent > 0:
        return previous, False

    return None, False


def observe_window(previous: WindowState, limit: RateLimit, now: int) -> tuple[WindowState, bool]:
    next_reset, due = plan_reset(
        previous.pending_reset, limit, now, previous_used=previous.used_percent,
        previous_observed_reset=previous.observed_reset,
    )
    return WindowState(next_reset, limit.resets_at, limit.used_percent), due


def reset_message(limit: RateLimit) -> str:
    """Format a reset notification in Russian."""
    return {
        300: "5-часовой лимит Codex сброшен!",
        10080: "Недельный лимит Codex сброшен!",
    }[limit.duration_minutes]


async def send_telegram(
    client: httpx.AsyncClient,
    token: str,
    chat_id: int,
    message: str,
) -> None:
    """Send a Telegram notification without exposing credentials."""

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    try:
        response = await client.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
            },
        )

        response.raise_for_status()
        result = response.json()

    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise RuntimeError(f"Telegram HTTP error: {status}") from None

    except (httpx.RequestError, ValueError):
        raise RuntimeError("Telegram request failed") from None

    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Telegram rejected the message")


async def send_animation(
    client: httpx.AsyncClient,
    token: str,
    chat_id: int,
    *,
    env_name: str = "TELEGRAM_ANIMATION_FILE_ID",
) -> bool:
    """Send an optional Telegram animation by file ID."""

    file_id = os.getenv(env_name, "").strip()

    if not file_id:
        return False

    url = f"https://api.telegram.org/bot{token}/sendAnimation"

    try:
        response = await client.post(
            url,
            json={
                "chat_id": chat_id,
                "animation": file_id,
            },
        )

        response.raise_for_status()
        result = response.json()

    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise RuntimeError(
            f"Telegram animation HTTP error: {status}"
        ) from None

    except (httpx.RequestError, ValueError):
        raise RuntimeError(
            "Telegram animation request failed"
        ) from None

    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Telegram rejected the animation")

    return True


async def telegram_test() -> None:
    """Test Telegram Bot API connectivity."""

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    try:
        chat_id = int(os.getenv("TELEGRAM_CHAT_ID", "0"))
    except ValueError:
        raise RuntimeError("Invalid TELEGRAM_CHAT_ID") from None

    if not token or chat_id == 0:
        raise RuntimeError("Telegram token and chat ID are required")

    async with httpx.AsyncClient(timeout=15.0) as client:
        await send_telegram(
            client,
            token,
            chat_id,
            "Tokenhol is alive!\n\n"
            "Stay sober until your limits reset.",
        )

        if await send_animation(client, token, chat_id):
            print("Test animation sent successfully.", flush=True)

    print("Test notification sent successfully.", flush=True)


def next_poll_delay(
    state: dict[str, int],
    now: float,
    interval: int,
    *,
    failed: bool = False,
) -> float:
    """Calculate the next polling delay from known reset times."""

    delays: list[float] = []

    for duration in WINDOW_NAMES:
        timestamp = state.get(str(duration))

        # Discover missing or inactive windows at the base interval.
        if timestamp is None:
            delays.append(interval)
            continue

        remaining = timestamp - now

        if remaining <= 0:
            # Retry frequently for ten minutes after the deadline.
            delays.append(15 if remaining >= -600 else interval)

        elif remaining <= 3600:
            # Wake up at the exact reset time when possible.
            delays.append(min(interval, remaining))

        else:
            # Poll less often, but wake up at the one-hour boundary.
            delays.append(
                min(max(1800, interval), remaining - 3600)
            )

    if failed:
        # Recover promptly from network and RPC failures.
        delays.append(min(interval, 60))

    # Prevent a busy loop.
    return max(1.0, min(delays))


async def monitor() -> None:
    """Monitor Codex usage and reset timestamps; notify Telegram."""

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")

    try:
        chat_id = int(os.getenv("TELEGRAM_CHAT_ID", "0"))
        interval = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))
    except ValueError:
        raise RuntimeError("Invalid monitor configuration") from None

    if chat_id == 0:
        raise RuntimeError("TELEGRAM_CHAT_ID is required")

    if interval < 15:
        raise RuntimeError("Polling interval must be at least 15 seconds")

    state_path = Path(os.getenv("STATE_FILE", "data/state.json"))
    state = load_state(state_path)

    print("Tokenhol monitor started.", flush=True)
    print("Polling mode: adaptive", flush=True)
    print(f"Base polling interval: {interval}s", flush=True)

    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            try:
                limits = await read_rate_limits()
            except (RuntimeError, OSError, TimeoutError) as exc:
                print(
                    f"[WARN] Codex request failed: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                delay = next_poll_delay(
                    pending_deadlines(state),
                    time.time(),
                    interval,
                    failed=True,
                )

                print(
                    f"[RETRY] Next check in {delay:.1f}s",
                    flush=True,
                )

                await asyncio.sleep(delay)
                continue

            now = int(time.time())

            for limit in limits:
                key = str(limit.duration_minutes)
                previous = state.get(key, WindowState())
                snapshot, due = observe_window(previous, limit, now)
                next_reset = snapshot.pending_reset

                if (
                    previous.observed_reset != limit.resets_at
                    or previous.used_percent != limit.used_percent
                ):
                    print(
                        f"[OBSERVED] {limit.name}: used={limit.used_percent}%, "
                        f"resetsAt={format_reset(limit.resets_at)}",
                        flush=True,
                    )

                if due:
                    try:
                        await send_telegram(
                            client,
                            token,
                            chat_id,
                            reset_message(limit),
                        )
                    except RuntimeError as exc:
                        print(
                            f"[WARN] {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        continue

                    print(
                        f"[SENT] {limit.name} reset notification",
                        flush=True,
                    )

                if snapshot != previous:
                    state[key] = snapshot
                    save_state(state_path, state)

                    if next_reset is not None and next_reset != previous.pending_reset:
                        print(
                            f"[TRACKING] {limit.name}: "
                            f"{format_reset(next_reset)}",
                            flush=True,
                        )

                if due:
                    try:
                        if await send_animation(client, token, chat_id):
                            print(
                                f"[SENT] {limit.name} reset animation",
                                flush=True,
                            )
                    except RuntimeError as exc:
                        print(
                            f"[WARN] {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

                    await notify_yandex(
                        "5h" if limit.duration_minutes == 300 else "weekly"
                    )
            delay = next_poll_delay(
                pending_deadlines(state),
                time.time(),
                interval,
            )

            print(
                f"[POLL] Next check in {delay:.1f}s",
                flush=True,
            )

            await asyncio.sleep(delay)


def print_limits() -> None:
    print(f"Tokenhol v{__version__}")
    print("Stay sober until your limits reset.")
    print()

    try:
        limits = asyncio.run(read_rate_limits())
    except (RuntimeError, OSError, TimeoutError) as exc:
        print(
            f"Error: {exc or 'Codex request timed out'}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    for limit in limits:
        print(f"[{limit.name} limit]")
        print(f"  Used:      {limit.used_percent}%")
        print(f"  Remaining: {max(0, 100 - limit.used_percent)}%")
        print(f"  Resets at: {format_reset(limit.resets_at)}")
        print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Tokenhol - Codex reset notifier"
    )

    parser.add_argument(
        "--monitor",
        action="store_true",
        help="Run continuous monitoring",
    )

    parser.add_argument(
        "--telegram-test",
        action="store_true",
        help="Send a test Telegram notification",
    )

    args = parser.parse_args()

    if args.monitor and args.telegram_test:
        parser.error("Choose either --monitor or --telegram-test")

    try:
        load_env()

        if args.telegram_test:
            asyncio.run(telegram_test())
        elif args.monitor:
            asyncio.run(monitor())
        else:
            print_limits()

    except KeyboardInterrupt:
        print("\nTokenhol stopped.")

    except (RuntimeError, OSError, TimeoutError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
