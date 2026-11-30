"""Tokenhol - Codex limit reset notifier."""

import asyncio
import json
import os
import shutil
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

__version__ = "0.1.0"

WINDOW_NAMES = {
    300: "5-hour",
    10080: "Weekly",
}

RPC_TIMEOUT = 30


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


def codex_command() -> list[str]:
    """Resolve Codex CLI on Windows and Linux."""

    executable = os.getenv("CODEX_EXECUTABLE", "codex")
    resolved = shutil.which(executable)

    if resolved is None:
        raise RuntimeError(
            "Codex CLI not found. Install Codex and check PATH."
        )

    args = ["app-server", "--listen", "stdio://"]

    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/c",
            resolved,
            *args,
        ]

    return [resolved, *args]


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


def main() -> None:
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


if __name__ == "__main__":
    main()
