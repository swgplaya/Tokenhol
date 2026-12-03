"""Optional, best-effort voice alerts via Yandex Smart Home scenarios."""

import argparse
import asyncio
import os
import re
from uuid import UUID

import httpx

SCENARIOS = {
    "5h": "YANDEX_SCENARIO_5H_RESET",
    "weekly": "YANDEX_SCENARIO_WEEKLY_RESET",
    "task": "YANDEX_SCENARIO_TASK_COMPLETED",
}


def _flag(name: str, default: str) -> bool:
    value = os.getenv(name, default).strip().lower()
    if value not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"Invalid {name}")
    return value in {"true", "1", "yes"}


async def notify_yandex(
    event: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Return a delivery status; never retry an uncertain voice delivery."""
    if event not in SCENARIOS:
        return "unsupported"
    try:
        if not _flag("YANDEX_NOTIFY_ENABLED", "false"):
            return "disabled"
        scenario = os.getenv(SCENARIOS[event], "").strip()
        if not scenario:
            return "unconfigured"
        scenario = str(UUID(scenario))
        token = os.getenv("YANDEX_OAUTH_TOKEN", "").strip()
        if not token:
            raise ValueError("Missing OAuth token")
        url = f"https://api.iot.yandex.net/v1.0/scenarios/{scenario}/actions"
        headers = {"Authorization": f"Bearer {token}"}
        async with asyncio.timeout(5):
            if client is None:
                async with httpx.AsyncClient(timeout=5, trust_env=False) as direct:
                    response = await direct.post(url, headers=headers, follow_redirects=False)
            else:
                response = await client.post(url, headers=headers, follow_redirects=False)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise ValueError("Scenario launch rejected")
        request_id = result.get("request_id", "")
        if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", request_id):
            print(f"[YANDEX] {event}: accepted; request_id={request_id}", flush=True)
        else:
            print(f"[YANDEX] {event}: accepted", flush=True)
        return "sent"
    except httpx.HTTPStatusError as exc:
        print(f"[WARN] Yandex {event}: HTTP {exc.response.status_code}", flush=True)
    except (httpx.RequestError, TimeoutError, ValueError):
        # Do not log headers, tokens, response bodies, or exception messages.
        print(f"[WARN] Yandex {event}: request or configuration failed", flush=True)
    return "failed"


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a test Yandex scenario notification")
    parser.add_argument("event", choices=SCENARIOS)
    args = parser.parse_args()
    status = asyncio.run(notify_yandex(args.event))
    print(f"Yandex test: {status}")
    if status != "sent":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
