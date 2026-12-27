import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from tokenhol_store import Store


def device(store, user_id=123, now=1000):
    store.ensure_user(user_id, user_id)
    return store.pair(store.create_pairing(user_id, now), "laptop", now)


def test_private_chats_only(tmp_path):
    store = Store(tmp_path / "state.db")
    for user_id, chat_id in [(123, -1), (123, 456), (0, 0), (-1, -1)]:
        with pytest.raises(ValueError):
            store.ensure_user(user_id, chat_id)


def test_pairing_expires_replaces_and_is_one_time(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.ensure_user(123, 123)
    stale = store.create_pairing(123, 1000)
    code = store.create_pairing(123, 1000)
    assert store.pair(stale, "laptop", 1001) is None
    assert store.pair(code, "laptop", 1600) is None
    code = store.create_pairing(123, 2000)
    paired = store.pair(code, "laptop", 2001)
    assert paired
    assert Store(path).pair(code, "other laptop", 2001) is None
    assert Store(path).authenticate(paired["token"]) == {
        "device_id": paired["device_id"], "user_id": 123, "chat_id": 123,
    }
    with sqlite3.connect(path) as db:
        stored = db.execute("SELECT token_hash FROM devices").fetchone()[0]
        assert stored != paired["token"]
        assert not db.execute("SELECT * FROM pairing_codes").fetchall()


def test_concurrent_pairing_has_single_winner(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.ensure_user(123, 123)
    code = store.create_pairing(123, 1000)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.pair(code, "laptop", 1001), range(4)))
    assert sum(result is not None for result in results) == 1
    assert len(store.list_devices(123)) == 1


def test_device_ownership_disable_and_revoke(tmp_path):
    store = Store(tmp_path / "state.db")
    first = device(store)
    second = device(store, 456)
    assert store.list_devices(123) == [{"id": first["device_id"], "label": "laptop"}]
    assert not store.revoke_device(456, first["device_id"])
    assert store.authenticate(first["token"])
    code = store.create_pairing(123, 1000)
    store.set_enabled(123, False)
    store.ensure_user(123, 123)
    assert store.authenticate(first["token"]) is None
    assert store.pair(code, "laptop", 1001) is None
    assert store.authenticate(second["token"])
    store.set_enabled(123, True)
    assert store.authenticate(first["token"])
    assert store.revoke_device(123, first["device_id"])
    assert store.authenticate(first["token"]) is None
    assert store.list_devices(123) == []
    assert store.claim_event(first["device_id"], str(uuid4()), 1000) == "unauthorized"


def test_limits_shared_per_user_but_replay_scoped_per_device(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    first, second, unrelated = device(store), device(store), device(store, 456)
    event_id = str(uuid4())
    assert store.claim_event(first["device_id"], event_id, 1000) == "accepted"
    store.record_delivery(first["device_id"], event_id, "failed")
    assert Store(path).claim_event(first["device_id"], event_id, 1001) == "duplicate"
    assert store.claim_event(second["device_id"], event_id, 1001) == "accepted"
    for _ in range(8):
        assert store.claim_event(first["device_id"], str(uuid4()), 1001) == "accepted"
    assert store.claim_event(second["device_id"], str(uuid4()), 1002) == "rate_limited"
    assert store.claim_event(unrelated["device_id"], event_id, 1002) == "accepted"
    assert store.claim_event(second["device_id"], str(uuid4()), 1062) == "accepted"
    assert store.claim_event(first["device_id"], event_id, 1901) == "accepted"


def test_migration_preserves_legacy_events_and_rejects_future_schema(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, received INTEGER NOT NULL)")
        db.execute("INSERT INTO events VALUES ('legacy', 1000)")
    Store(path)
    Store(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM events").fetchall() == [("legacy", 1000)]
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(sqlite3.DatabaseError):
        Store(path)


def test_telegram_offset_is_persistent_and_monotonic(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    assert store.get_poll_offset() == 0
    store.set_poll_offset(123)
    store.set_poll_offset(122)
    assert Store(path).get_poll_offset() == 123
    with pytest.raises(ValueError):
        store.set_poll_offset(-1)
