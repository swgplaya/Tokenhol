"""Watch a local Codex session and send fixed status and reset events to Tokenhol."""

import argparse
import asyncio
import subprocess
import sys
import time
from asyncio import sleep as wait_for_poll
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from tokenhol import (
    STATE_VERSION,
    WindowState,
    codex_cli,
    load_state,
    next_poll_delay,
    observe_window,
    pending_deadlines,
    read_rate_limits,
)
from tokenhol_client import (
    ClientError,
    default_config,
    post_event,
    read_credentials,
    write_private_json,
)

RESET_EVENTS = {300: "codex.limits.reset_5h", 10080: "codex.limits.reset_weekly"}


def login(credentials: dict) -> bool:
    """Keep the CLI's entire sign-in exchange on the user's own terminal."""
    status = subprocess.run(
        codex_cli("login", "status"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=30, check=False,
    )
    if status.returncode == 0:
        return False
    command = codex_cli("login", "--device-auth")
    post_event(credentials, "codex.limits.login_started")
    # Inherit the terminal. Never capture, parse, or relay the device code.
    if subprocess.run(command, check=False).returncode:
        post_event(credentials, "codex.limits.login_failed")
        raise ClientError("Codex sign-in did not complete")
    return True


def state_path(config: Path, credentials: dict) -> Path:
    # A new pairing must never reuse another device's observations.
    try:
        device_id = UUID(str(credentials.get("device_id")))
    except ValueError:
        raise ClientError("Missing or invalid device ID. Pair again.") from None
    return config.expanduser().parent / f"limits-{device_id}.json"


async def monitor(credentials: dict, path: Path) -> None:
    state = load_state(path)
    available = None
    failures = 0
    while True:
        events = []
        try:
            limits = await read_rate_limits()
        except (RuntimeError, OSError, TimeoutError):
            failures += 1
            # Report a failed first connection or a sustained outage, never raw RPC errors.
            if available is None or (available and failures >= 3):
                events.append("codex.limits.unavailable")
                available = False
                print("Check Codex login and connectivity. Retrying locally.", file=sys.stderr)
        else:
            failures = 0
            if not available:
                events.append("codex.limits.ready")
                available = True
            now = int(time.time())
            updated = state.copy()
            for limit in limits:
                key = str(limit.duration_minutes)
                previous = state.get(key, WindowState())
                updated[key], due = observe_window(previous, limit, now)
                if due:
                    events.append(RESET_EVENTS[limit.duration_minutes])
            if updated != state:
                # Persist before delivery so a restart can't repeat an uncertain send.
                write_private_json(path, {
                    "version": STATE_VERSION,
                    "windows": {k: asdict(v) for k, v in updated.items()},
                })
                state = updated

        for event in events:
            try:
                await asyncio.to_thread(post_event, credentials, event)
            except ClientError as error:
                print(f"{error}. Check /limits and /on in Telegram.", file=sys.stderr)
        delay = next_poll_delay(pending_deadlines(state), time.time(), 300, failed=failures > 0)
        await wait_for_poll(delay)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=default_config())
    parser.add_argument("--login", action="store_true", help="Sign in locally if not logged in")
    args = parser.parse_args(argv)
    try:
        credentials = read_credentials(args.config)
        path = state_path(args.config, credentials)
        if not args.login:
            codex_cli("app-server")  # Fail fast if the local CLI is missing.
        if args.login and login(credentials):
            # A fresh sign-in may have selected a different account.
            path.unlink(missing_ok=True)
        print("Monitoring local Codex limits. Press Ctrl+C to stop.", flush=True)
        asyncio.run(monitor(credentials, path))
    except KeyboardInterrupt:
        return 0
    except ClientError as error:
        print(f"{error}. Check pairing and /limits in Telegram.", file=sys.stderr)
        return 1
    except (RuntimeError, OSError, subprocess.SubprocessError):
        print("Check the local Codex CLI and Tokenhol state directory.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
