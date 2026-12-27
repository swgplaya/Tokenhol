import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from tokenhol_service import STATE, Service, create_app
from tokenhol_store import Store


def pair_device(store, user_id=11):
    store.ensure_user(user_id, user_id)
    code = store.create_pairing(user_id, 1000)
    return store.pair(code, "laptop", 1000)


def test_concurrent_claims_enforce_user_quota_and_single_delivery(tmp_path):
    store = Store(tmp_path / "state.db")
    devices = [pair_device(store), pair_device(store)]
    same_event = str(uuid4())
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: store.claim_event(devices[0]["device_id"], same_event, 1000), range(8),
        ))
    assert results.count("accepted") == 1
    assert results.count("duplicate") == 7
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda i: store.claim_event(devices[i % 2]["device_id"], str(uuid4()), 1000),
            range(20),
        ))
    assert results.count("accepted") == 9
    assert results.count("rate_limited") == 11
    other_user = pair_device(store, 22)
    assert store.claim_event(other_user["device_id"], str(uuid4()), 1000) == "accepted"


def test_revocation_between_authentication_and_reservation_prevents_delivery(tmp_path):
    store = Store(tmp_path / "state.db")
    device = pair_device(store)
    original_authenticate = store.authenticate

    def authenticate_and_revoke(token):
        identity = original_authenticate(token)
        store.revoke_device(11, device["device_id"])
        return identity

    store.authenticate = authenticate_and_revoke
    sent = []

    async def run():
        app = create_app(store, "test", polling=False)

        async def deliver(*args):
            sent.append(args)

        app[STATE].deliver = deliver
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v2/events", json={
                "event": "codex.turn.completed", "event_id": str(uuid4()),
            }, headers={"Authorization": f"Bearer {device['token']}"})
            assert response.status == 401
        assert not sent

    asyncio.run(run())


def test_poll_retries_database_locks_without_skipping_unhandled_update(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    store.set_poll_offset(9)
    get_offset, set_offset = store.get_poll_offset, store.set_poll_offset
    reads = writes = 0

    def read_once_locked():
        nonlocal reads
        reads += 1
        if reads == 1:
            raise sqlite3.OperationalError("locked")
        return get_offset()

    def write_once_locked(value):
        nonlocal writes
        writes += 1
        if writes == 1:
            raise sqlite3.OperationalError("locked")
        set_offset(value)

    store.get_poll_offset = read_once_locked
    store.set_poll_offset = write_once_locked

    async def no_wait(_delay):
        return None

    monkeypatch.setattr("tokenhol_service.asyncio.sleep", no_wait)

    async def run():
        complete = asyncio.Event()
        offsets, handled = [], []

        async def telegram(request):
            offset = json.loads(request.content)["offset"]
            offsets.append(offset)
            if offset == 10:
                complete.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 9}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
            service = Service(store, "test", client)

            async def command(update):
                handled.append(update["update_id"])

            service.command = command
            task = asyncio.create_task(service.poll())
            try:
                await asyncio.wait_for(complete.wait(), timeout=3)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert offsets == [9, 9, 10]
        assert handled == [9]
        assert get_offset() == 10

    asyncio.run(run())
