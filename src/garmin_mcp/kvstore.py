"""Small document store for the health log, the nightly Garmin copy and the OAuth sign-in layer.

Two backends:

- ``memory`` (default): a dict in this process. Good for tests and local runs;
  everything is lost when the process stops.
- ``firestore``: Google Cloud Firestore in Native mode. Used on Cloud Run,
  where instances come and go, so logged events and sign-in state survive a
  restart. Needs the optional ``cloudrun`` extra (google-cloud-firestore) and
  credentials from the environment (the Cloud Run service account).

Select with GARMIN_MCP_STORE=memory|firestore. GARMIN_MCP_FIRESTORE_PREFIX
(default "garmin_mcp_") is put in front of every collection name and
GARMIN_MCP_FIRESTORE_DATABASE picks a database other than "(default)".
"""

from __future__ import annotations

import copy
import os
import threading
from typing import Any, Dict, List, Optional

_VALID_BACKENDS = ("memory", "firestore")


class MemoryStore:
    """Thread-safe in-process store with the same interface as FirestoreStore."""

    def __init__(self) -> None:
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def get(self, collection: str, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            value = self._data.get(collection, {}).get(key)
            return copy.deepcopy(value) if value is not None else None

    def put(self, collection: str, key: str, value: Dict[str, Any]) -> None:
        with self._lock:
            self._data.setdefault(collection, {})[key] = copy.deepcopy(value)

    def delete(self, collection: str, key: str) -> bool:
        with self._lock:
            return self._data.get(collection, {}).pop(key, None) is not None

    def pop(self, collection: str, key: str) -> Optional[Dict[str, Any]]:
        """Remove and return a document in one step (single-use codes)."""
        with self._lock:
            return self._data.get(collection, {}).pop(key, None)

    def query_range(
        self,
        collection: str,
        field: str,
        start: Any,
        end: Any,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Documents with start <= doc[field] < end, ordered by field."""
        with self._lock:
            docs = [
                copy.deepcopy(doc)
                for doc in self._data.get(collection, {}).values()
                if field in doc and start <= doc[field] < end
            ]
        docs.sort(key=lambda doc: doc[field])
        return docs[:limit]

    def query_eq(
        self, collection: str, field: str, value: Any, limit: int = 500
    ) -> List[Dict[str, Any]]:
        """Documents whose top-level field equals value (unordered)."""
        with self._lock:
            docs = [
                copy.deepcopy(doc)
                for doc in self._data.get(collection, {}).values()
                if doc.get(field) == value
            ]
        return docs[:limit]


class FirestoreStore:
    """Firestore-backed store. Each collection name gets the configured prefix."""

    def __init__(self, prefix: str = "garmin_mcp_", database: Optional[str] = None):
        try:
            from google.cloud import firestore  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on install
            raise ValueError(
                "GARMIN_MCP_STORE=firestore needs google-cloud-firestore; "
                "install the 'cloudrun' extra (pip install 'garmin-mcp[cloudrun]')"
            ) from exc
        self._firestore = firestore
        kwargs = {"database": database} if database else {}
        self._client = firestore.Client(**kwargs)
        self._prefix = prefix

    def _col(self, collection: str):
        return self._client.collection(self._prefix + collection)

    def get(self, collection: str, key: str) -> Optional[Dict[str, Any]]:
        snap = self._col(collection).document(key).get()
        return snap.to_dict() if snap.exists else None

    def put(self, collection: str, key: str, value: Dict[str, Any]) -> None:
        self._col(collection).document(key).set(value)

    def delete(self, collection: str, key: str) -> bool:
        ref = self._col(collection).document(key)
        if not ref.get().exists:
            return False
        ref.delete()
        return True

    def pop(self, collection: str, key: str) -> Optional[Dict[str, Any]]:
        ref = self._col(collection).document(key)
        transaction = self._client.transaction()

        @self._firestore.transactional
        def _take(txn):
            snap = ref.get(transaction=txn)
            if not snap.exists:
                return None
            txn.delete(ref)
            return snap.to_dict()

        return _take(transaction)

    def query_range(
        self,
        collection: str,
        field: str,
        start: Any,
        end: Any,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        from google.cloud.firestore_v1.base_query import FieldFilter  # type: ignore

        query = (
            self._col(collection)
            .where(filter=FieldFilter(field, ">=", start))
            .where(filter=FieldFilter(field, "<", end))
            .order_by(field)
            .limit(limit)
        )
        return [snap.to_dict() for snap in query.stream()]

    def query_eq(
        self, collection: str, field: str, value: Any, limit: int = 500
    ) -> List[Dict[str, Any]]:
        from google.cloud.firestore_v1.base_query import FieldFilter  # type: ignore

        query = (
            self._col(collection)
            .where(filter=FieldFilter(field, "==", value))
            .limit(limit)
        )
        return [snap.to_dict() for snap in query.stream()]


def store_from_env() -> "MemoryStore | FirestoreStore":
    """Build the store named by GARMIN_MCP_STORE. Raises ValueError on bad input."""
    backend = os.getenv("GARMIN_MCP_STORE", "memory").strip().lower() or "memory"
    if backend not in _VALID_BACKENDS:
        raise ValueError(
            f"Invalid GARMIN_MCP_STORE {backend!r}; expected one of "
            + ", ".join(_VALID_BACKENDS)
        )
    if backend == "memory":
        return MemoryStore()
    prefix = os.getenv("GARMIN_MCP_FIRESTORE_PREFIX", "garmin_mcp_")
    database = (os.getenv("GARMIN_MCP_FIRESTORE_DATABASE") or "").strip() or None
    return FirestoreStore(prefix=prefix, database=database)
