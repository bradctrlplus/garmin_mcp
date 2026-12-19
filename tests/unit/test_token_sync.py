"""GARMIN_TOKEN_SYNC=store keeps refreshed Garmin tokens across restarts."""

import os

import pytest

from garmin_mcp import token_sync
from garmin_mcp.kvstore import MemoryStore


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def test_seed_then_refresh_then_restart(tmp_path):
    store = MemoryStore()
    seed = tmp_path / "seed.json"
    _write(seed, '{"di_token": "a", "di_refresh_token": "r1"}')

    work = token_sync.prepare(store, str(seed), str(tmp_path / "w1"))
    token_file = os.path.join(work, token_sync.TOKEN_FILE)
    assert open(token_file).read() == '{"di_token": "a", "di_refresh_token": "r1"}'
    assert oct(os.stat(token_file).st_mode & 0o777) == "0o600"

    # garminconnect rewrites the file after a refresh; the sync saves it.
    _write(token_file, '{"di_token": "b", "di_refresh_token": "r2"}')
    last = token_sync.sync_once(store, work, None)
    assert "r2" in last

    # A new instance with the same (old) seed starts from the refreshed tokens.
    work2 = token_sync.prepare(store, str(seed), str(tmp_path / "w2"))
    assert "r2" in open(os.path.join(work2, token_sync.TOKEN_FILE)).read()


def test_new_seed_replaces_stored_tokens(tmp_path):
    store = MemoryStore()
    seed = tmp_path / "seed.json"
    _write(seed, '{"di_refresh_token": "old"}')
    token_sync.prepare(store, str(seed), str(tmp_path / "w1"))
    _write(seed, '{"di_refresh_token": "new-sign-in"}')
    work = token_sync.prepare(store, str(seed), str(tmp_path / "w2"))
    assert "new-sign-in" in open(os.path.join(work, token_sync.TOKEN_FILE)).read()


def test_nothing_to_load(tmp_path):
    assert token_sync.prepare(MemoryStore(), str(tmp_path / "missing.json")) is None


def test_enabled_from_env(monkeypatch):
    monkeypatch.setenv("GARMIN_TOKEN_SYNC", "store")
    assert token_sync.enabled_from_env() is True
    monkeypatch.setenv("GARMIN_TOKEN_SYNC", "yes")
    with pytest.raises(ValueError):
        token_sync.enabled_from_env()


def test_invalid_files_are_not_used_or_stored(tmp_path):
    store = MemoryStore()
    seed = tmp_path / "seed.json"
    _write(seed, "not json")
    assert token_sync.prepare(store, str(seed)) is None
    _write(seed, '{"di_refresh_token": "r1"}')
    work = token_sync.prepare(store, str(seed), str(tmp_path / "w"))
    _write(os.path.join(work, token_sync.TOKEN_FILE), '{"half":')
    assert token_sync.sync_once(store, work, None) is None
    assert "r1" in store.get(token_sync.COLLECTION, token_sync.KEY)["tokens"]


def test_stale_instance_does_not_overwrite_newer_sign_in(tmp_path):
    store = MemoryStore()
    seed = tmp_path / "seed.json"
    _write(seed, '{"di_refresh_token": "first"}')
    old_work = token_sync.prepare(store, str(seed), str(tmp_path / "old"))
    old_sha = store.get(token_sync.COLLECTION, token_sync.KEY)["seed_sha"]

    _write(seed, '{"di_refresh_token": "second"}')
    token_sync.prepare(store, str(seed), str(tmp_path / "new"))

    _write(os.path.join(old_work, token_sync.TOKEN_FILE), '{"di_refresh_token": "first-refreshed"}')
    token_sync.sync_once(store, old_work, None, seed_sha=old_sha)
    assert "second" in store.get(token_sync.COLLECTION, token_sync.KEY)["tokens"]


def test_flush_after_start(tmp_path, monkeypatch):
    monkeypatch.setattr(token_sync, "_active", {})
    store = MemoryStore()
    seed = tmp_path / "seed.json"
    _write(seed, '{"di_refresh_token": "r1"}')
    work = token_sync.prepare(store, str(seed), str(tmp_path / "w"))
    stop = token_sync.start(store, work, interval=3600)
    try:
        _write(os.path.join(work, token_sync.TOKEN_FILE), '{"di_refresh_token": "r2"}')
        token_sync.flush()
        assert "r2" in store.get(token_sync.COLLECTION, token_sync.KEY)["tokens"]
    finally:
        stop.set()
