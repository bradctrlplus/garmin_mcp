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
