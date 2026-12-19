"""Personal event log: things the user did, kept next to their Garmin data.

Garmin's lifestyle log can only be read through python-garminconnect, so this
keeps the user's own log of events (coffee, meals, alcohol, naps, medication
times, travel, anything) in the server's store (see kvstore.py), where the
assistant can line them up with sleep, stress, heart rate and Body Battery.

Times follow local_time.resolve_local_time: a time without an offset is the
user's wall-clock time in GARMIN_TZ.

Enable with GARMIN_EVENT_LOG=true. The tools are registered only then.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
from typing import Any, Dict, Optional

from mcp.types import ToolAnnotations

from garmin_mcp.local_time import resolve_local_time, user_timezone

COLLECTION = "events"
_MAX_TYPE_LEN = 64
_MAX_NOTE_LEN = 2000
_MAX_RANGE_DAYS = 366
_MAX_EVENTS = 5000
_ID_RE = re.compile(r"^[0-9a-f]{16}$")

store = None  # set by configure()

_TRUE_VALUES = ("1", "true", "yes", "on")
_FALSE_VALUES = ("", "0", "false", "no", "off")


def enabled_from_env() -> bool:
    """Read GARMIN_EVENT_LOG. Raises ValueError on unrecognized input."""
    raw = os.getenv("GARMIN_EVENT_LOG", "").strip().lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid GARMIN_EVENT_LOG {raw!r}; expected true or false")


def configure(event_store) -> None:
    global store
    store = event_store


def _tz() -> datetime.tzinfo:
    return user_timezone() or datetime.timezone.utc


def _epoch_ms(dt: datetime.datetime) -> int:
    return int(dt.timestamp() * 1000)


def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "id": doc["id"],
        "type": doc["type"],
        "at": doc["at_local"],
        "note": doc.get("note", ""),
    }
    if doc.get("duration_minutes") is not None:
        out["duration_minutes"] = doc["duration_minutes"]
    return out


def _clean_type(event_type: str) -> str:
    value = (event_type or "").strip().lower()
    if not value:
        raise ValueError("event_type is required (e.g. 'coffee', 'meal', 'nap')")
    if len(value) > _MAX_TYPE_LEN:
        raise ValueError(f"event_type is longer than {_MAX_TYPE_LEN} characters")
    return value


def _parse_date(value: str, field: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value.strip())
    except (AttributeError, ValueError) as e:
        raise ValueError(f"Invalid {field} {value!r}: expected YYYY-MM-DD") from e


def add_event(
    event_type: str,
    at: Optional[str] = None,
    note: str = "",
    duration_minutes: Optional[float] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Validate and save one event; returns the saved event as shown to users."""
    if store is None:
        raise RuntimeError("event log is not configured")
    kind = _clean_type(event_type)
    note = (note or "").strip()
    if len(note) > _MAX_NOTE_LEN:
        raise ValueError(f"note is longer than {_MAX_NOTE_LEN} characters")
    if duration_minutes is not None and not (0 <= float(duration_minutes) <= 24 * 60):
        raise ValueError("duration_minutes must be between 0 and 1440")

    when = resolve_local_time(at) if at else (now or datetime.datetime.now(_tz()))
    when_local = when.astimezone(_tz())
    created = datetime.datetime.now(datetime.timezone.utc)
    doc = {
        "id": secrets.token_hex(8),
        "type": kind,
        "note": note,
        "at_local": when_local.isoformat(timespec="minutes"),
        "at_utc": when.astimezone(datetime.timezone.utc).isoformat(timespec="seconds"),
        "at_epoch_ms": _epoch_ms(when),
        "duration_minutes": float(duration_minutes) if duration_minutes is not None else None,
        "created_utc": created.isoformat(timespec="seconds"),
    }
    store.put(COLLECTION, doc["id"], doc)
    return _public(doc)


def list_events_between(
    start_date: str,
    end_date: Optional[str] = None,
    event_type: Optional[str] = None,
):
    """Events on local dates start_date..end_date inclusive, oldest first."""
    if store is None:
        raise RuntimeError("event log is not configured")
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date") if end_date else start
    if end < start:
        raise ValueError("end_date is before start_date")
    if (end - start).days >= _MAX_RANGE_DAYS:
        raise ValueError(f"Date range is longer than {_MAX_RANGE_DAYS} days")
    tz = _tz()
    lo = datetime.datetime.combine(start, datetime.time.min, tz)
    hi = datetime.datetime.combine(end + datetime.timedelta(days=1), datetime.time.min, tz)
    docs = store.query_range(
        COLLECTION, "at_epoch_ms", _epoch_ms(lo), _epoch_ms(hi), limit=_MAX_EVENTS
    )
    if len(docs) >= _MAX_EVENTS:
        raise ValueError(
            f"More than {_MAX_EVENTS} events in that range; ask for fewer days"
        )
    kind = _clean_type(event_type) if event_type else None
    return [_public(d) for d in docs if kind is None or d.get("type") == kind]


def register_tools(app):
    """Register the event log tools on the (filtered) FastMCP app."""

    @app.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=False,
            openWorldHint=False,
        )
    )
    async def log_event(
        event_type: str,
        at: Optional[str] = None,
        note: str = "",
        duration_minutes: Optional[float] = None,
    ) -> str:
        """Save something the user did to their personal event log.

        Use this when the user tells you about an event so it can later be lined
        up with their Garmin data (sleep, stress, heart rate, Body Battery).

        Args:
            event_type: Short lowercase kind, e.g. "coffee", "meal", "alcohol",
                "nap", "medication", "workout", "travel".
            at: When it happened: "YYYY-MM-DDTHH:MM" in the user's local time
                (GARMIN_TZ), a timestamp with a UTC offset, or omit for now.
                A date alone ("YYYY-MM-DD") is saved at 12:00 local time;
                ask the user for the time when it matters.
            note: Optional free-text details ("double espresso", "pizza").
            duration_minutes: Optional length of the event in minutes.
        """
        try:
            return json.dumps({"saved": add_event(event_type, at, note, duration_minutes)})
        except ValueError as e:
            return json.dumps({"error": str(e)})

    @app.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, openWorldHint=False,
        )
    )
    async def list_events(
        start_date: str,
        end_date: Optional[str] = None,
        event_type: Optional[str] = None,
    ) -> str:
        """List events from the user's personal event log, oldest first.

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date, YYYY-MM-DD (inclusive); defaults to start_date.
            event_type: Only events of this kind, e.g. "coffee".
        """
        try:
            events = list_events_between(start_date, end_date, event_type)
            return json.dumps({"count": len(events), "events": events})
        except ValueError as e:
            return json.dumps({"error": str(e)})

    @app.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True,
            openWorldHint=False,
        )
    )
    async def delete_event(event_id: str) -> str:
        """Delete one event from the personal event log by its id.

        Args:
            event_id: The id returned by log_event or list_events.
        """
        if store is None:
            return json.dumps({"error": "event log is not configured"})
        event_id = (event_id or "").strip().lower()
        if not _ID_RE.match(event_id):
            return json.dumps({"error": f"Invalid event_id {event_id!r}"})
        deleted = store.delete(COLLECTION, event_id)
        return json.dumps({"deleted": deleted, "id": event_id})

    return app
