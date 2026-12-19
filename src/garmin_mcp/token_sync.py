"""Keep Garmin login tokens in the server's store on hosts with no lasting disk.

On Cloud Run the filesystem is wiped whenever an instance stops, and a secret
mounted from Secret Manager is read-only. garminconnect refreshes its tokens
and writes them back to the token directory; without somewhere lasting to
write them, each new instance would start again from the original tokens,
which stop working once Garmin rotates them.

With GARMIN_TOKEN_SYNC=store this module:

1. Seeds the store from GARMIN_TOKENS_SEED_FILE (the garmin_tokens.json that
   garmin-mcp-auth wrote, mounted from Secret Manager) the first time, and
   again whenever that file changes (after you sign in to Garmin again).
2. Writes the stored tokens to a private working directory and points
   GARMINTOKENS at it before login.
3. Copies the file back to the store whenever garminconnect rewrites it.

The token JSON is kept in the store as is, so restrict who can read the store
(on Firestore: only the service's own service account).
"""

from __future__ import annotations

import datetime
import hashlib
import os
import sys
import tempfile
import threading
from typing import Optional

COLLECTION = "garmin_tokens"
KEY = "default"
TOKEN_FILE = "garmin_tokens.json"

_TRUE = ("store",)
_FALSE = ("", "off", "none", "false", "0")


def enabled_from_env() -> bool:
    raw = os.getenv("GARMIN_TOKEN_SYNC", "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"Invalid GARMIN_TOKEN_SYNC {raw!r}; expected store or off")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        return text or None
    except FileNotFoundError:
        return None


def prepare(store, seed_file: Optional[str], work_dir: Optional[str] = None) -> Optional[str]:
    """Write the current tokens to a private directory and return its path.

    Returns None when neither the store nor the seed file has tokens.
    """
    seed = _read(seed_file) if seed_file else None
    doc = store.get(COLLECTION, KEY)
    if seed and (not doc or doc.get("seed_sha") != _sha(seed)):
        doc = {"tokens": seed, "seed_sha": _sha(seed), "updated": _now(), "source": "seed"}
        store.put(COLLECTION, KEY, doc)
        print("Garmin tokens: loaded new sign-in from the seed file.", file=sys.stderr)
    if not doc or not doc.get("tokens"):
        return None

    work_dir = work_dir or tempfile.mkdtemp(prefix="garminconnect-")
    os.makedirs(work_dir, mode=0o700, exist_ok=True)
    path = os.path.join(work_dir, TOKEN_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(doc["tokens"])
    return work_dir


def sync_once(store, work_dir: str, last: Optional[str]) -> Optional[str]:
    """Copy the token file to the store if it changed. Returns what is stored now."""
    current = _read(os.path.join(work_dir, TOKEN_FILE))
    if current and current != last:
        doc = store.get(COLLECTION, KEY) or {}
        doc.update({"tokens": current, "updated": _now(), "source": "refresh"})
        store.put(COLLECTION, KEY, doc)
        return current
    return last


def start(store, work_dir: str, interval: float = 60.0) -> threading.Event:
    """Run sync_once every `interval` seconds on a daemon thread. Set the event to stop."""
    stop = threading.Event()
    last = _read(os.path.join(work_dir, TOKEN_FILE))

    def loop():
        nonlocal last
        while not stop.wait(interval):
            try:
                last = sync_once(store, work_dir, last)
            except Exception as exc:  # keep syncing after a transient store error
                print(f"Garmin tokens: could not save refreshed tokens ({exc})", file=sys.stderr)

    threading.Thread(target=loop, name="garmin-token-sync", daemon=True).start()
    return stop
