"""Personal health log: events and measurements, kept next to Garmin data.

Garmin's lifestyle log can only be read through python-garminconnect, so this
keeps the user's own log in the server's store (see kvstore.py), where the
assistant can line it up with sleep, stress, heart rate and Body Battery.

Two collections:

- ``events``: things that happen at a moment or over a span (a meal, drinks,
  a symptom episode, a blood draw). Schema version 2 adds an end time, the
  time zone, time precision, structured details, a status (open, pending,
  done, cancelled, retracted), links, keyed saves and an edit history.
  Version 1 records (type, at, note, duration) are still read as they are.
- ``measurements``: one value at one moment (a lab result, a temperature,
  a daily severity score), optionally linked to an event.

Privacy: notes, details and values are never printed or logged, and error
messages name the field, not what was sent. Records never carry the
``delete_after`` field that the sign-in collections use for automatic
deletion.

Enable with GARMIN_EVENT_LOG=true. The tools are registered only then.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.types import ToolAnnotations

from garmin_mcp import event_kinds as kinds_guide
from garmin_mcp.local_time import user_timezone

COLLECTION = "events"
MEASUREMENTS = "measurements"
SCHEMA_VERSION = 2

STATUSES = ("open", "pending", "done", "cancelled", "retracted")
PRECISIONS = ("exact", "about", "part_of_day", "day")
_EPISODE_KINDS = ("symptom", "injury", "environment")

_MAX_TYPE_LEN = 64
_MAX_NOTE_LEN = 2000
_MAX_TEXT_LEN = 200
_MAX_DETAILS_BYTES = 20_000
_MAX_LINKS = 20
_MAX_HISTORY = 50
_MAX_RANGE_DAYS = 366
_MAX_EVENTS = 5000
_LOOKBACK_DAYS = 14  # closed spans longer than this are flagged long_span
_DUP_WINDOW_MS = 10 * 60 * 1000
_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_METRIC_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_NUMBER_RE = re.compile(
    r"^\s*(<=|>=|<|>)?\s*([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*$"
)
_MAX_HISTORY_CHARS = 200_000  # keeps an event well under Firestore's 1 MiB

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


def quiet_protocol_logs() -> None:
    """Keep the MCP library's request logging (which includes tool arguments,
    and so the user's notes) off: it is printed only at DEBUG."""
    import logging

    for name in ("mcp", "mcp.server", "mcp.server.lowlevel.server"):
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.INFO:
            logger.setLevel(logging.INFO)


def _need_store():
    if store is None:
        raise RuntimeError("event log is not configured")
    return store


# --- time ------------------------------------------------------------------

def _home_tz() -> datetime.tzinfo:
    return user_timezone() or datetime.timezone.utc


def _tz_name(tz: datetime.tzinfo) -> str:
    return getattr(tz, "key", None) or "UTC"


def _zone(name: str) -> datetime.tzinfo:
    text = (name or "").strip()
    if text.upper() == "UTC":
        return datetime.timezone.utc
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError("Invalid tz: use an IANA zone name such as America/New_York") from e


def _travel_tz() -> Optional[datetime.tzinfo]:
    """The zone of the newest open event that names one (travel), if any."""
    best = None
    for doc in _need_store().query_eq(COLLECTION, "status", "open"):
        name = (doc.get("details") or {}).get("tz")
        if not isinstance(name, str) or not name:
            continue
        if best is None or doc.get("at_epoch_ms", 0) > best.get("at_epoch_ms", 0):
            best = doc
    if best is None:
        return None
    try:
        return _zone(best["details"]["tz"])
    except ValueError:
        return None


def _effective_tz(tz: Optional[str]) -> datetime.tzinfo:
    if tz:
        return _zone(tz)
    return _travel_tz() or _home_tz()


def _epoch_ms(dt: datetime.datetime) -> int:
    return int(dt.timestamp() * 1000)


def resolve_time(
    value: str, tz: datetime.tzinfo, field: str = "time"
) -> Tuple[datetime.datetime, bool]:
    """Parse a user time in tz. Returns (aware datetime, date_only).

    A date alone is that day's local midnight. A wall-clock time that doesn't
    exist, or happens twice, on a clock-change day is refused so the caller can
    ask which one the user means.
    """
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        raise ValueError(f"{field} is empty")
    try:
        if len(text) == 10:
            day = datetime.date.fromisoformat(text)
            naive, date_only = datetime.datetime.combine(day, datetime.time(0, 0)), True
        else:
            naive, date_only = datetime.datetime.fromisoformat(text), False
    except ValueError as e:
        raise ValueError(
            f"Invalid {field}: use YYYY-MM-DD or YYYY-MM-DDTHH:MM "
            "(optionally with a UTC offset)"
        ) from e
    if naive.tzinfo is not None:
        return naive, date_only
    first = naive.replace(tzinfo=tz, fold=0)
    round_trip = first.astimezone(datetime.timezone.utc).astimezone(tz)
    if round_trip.replace(tzinfo=None) != naive:
        raise ValueError(
            f"That {field} doesn't exist on a clock-change day; ask the user "
            "which time they mean and send it with a UTC offset"
        )
    if first.utcoffset() != naive.replace(tzinfo=tz, fold=1).utcoffset():
        raise ValueError(
            f"That {field} happens twice on a clock-change day; ask the user "
            "which one they mean and send it with a UTC offset"
        )
    return first, date_only


def _utc_now_iso() -> str:
    # Microseconds: this value is also the token update_event checks for edits.
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


# --- validation ----------------------------------------------------------------

def _clean_type(event_type: str) -> str:
    value = (event_type or "").strip().lower()
    if not value:
        raise ValueError("event_type is required (e.g. 'food', 'alcohol', 'symptom')")
    if len(value) > _MAX_TYPE_LEN:
        raise ValueError(f"event_type is longer than {_MAX_TYPE_LEN} characters")
    return value


def _clean_note(note: Optional[str]) -> str:
    note = (note or "").strip()
    if len(note) > _MAX_NOTE_LEN:
        raise ValueError(f"note is longer than {_MAX_NOTE_LEN} characters")
    return note


def _clean_text(value: Optional[str], field: str, limit: int = _MAX_TEXT_LEN) -> str:
    value = ("" if value is None else str(value)).strip()
    if len(value) > limit:
        raise ValueError(f"{field} is longer than {limit} characters")
    return value


def _check_value(value: Any, path: str, in_list: bool = False) -> None:
    # Firestore can't store a list directly inside a list.
    if isinstance(value, dict):
        for key, inner in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"{path} keys must be non-empty strings")
            _check_value(inner, path, False)
    elif isinstance(value, list):
        if in_list:
            raise ValueError(f"{path} can't hold a list inside a list")
        for inner in value:
            _check_value(inner, path, True)
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise ValueError(f"{path} values must be text, numbers, true/false, lists or objects")


def _clean_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if details is None:
        return {}
    if not isinstance(details, dict):
        raise ValueError("details must be an object")
    _check_value(details, "details")
    if len(json.dumps(details)) > _MAX_DETAILS_BYTES:
        raise ValueError(f"details is larger than {_MAX_DETAILS_BYTES} bytes")
    return details


def _clean_links(links: Optional[List[str]]) -> List[str]:
    out = []
    for link in links or []:
        link = str(link).strip().lower()
        if not _ID_RE.match(link):
            raise ValueError("links must be record ids from this log")
        out.append(link)
    if len(out) > _MAX_LINKS:
        raise ValueError(f"links can hold at most {_MAX_LINKS} ids")
    return out


def _clean_choice(value: Optional[str], allowed, field: str) -> Optional[str]:
    if value is None or value == "":
        return None
    value = str(value).strip().lower()
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _key_id(prefix: str, client_key: Optional[str]) -> Optional[str]:
    if client_key is None or not str(client_key).strip():
        return None
    key = _clean_text(client_key, "client_key")
    return hashlib.sha256(f"{prefix}:{key}".encode("utf-8")).hexdigest()[:16]


def _check_id(value: str, field: str = "event_id") -> str:
    value = (value or "").strip().lower()
    if not _ID_RE.match(value):
        raise ValueError(f"Invalid {field}; expected the 16-character id this log returned")
    return value


def standard_drinks(details: Dict[str, Any]) -> Optional[float]:
    """US standard drinks (0.6 fl oz of alcohol each), when count, size and ABV are given."""
    try:
        count = float(details["count"])
        size = float(details["size_oz"])
        abv = float(details["abv_percent"])
    except (KeyError, TypeError, ValueError):
        return None
    if count < 0 or size < 0 or not 0 <= abv <= 100:
        return None
    return round(count * size * abv / 100.0 / 0.6, 2)


def _with_drinks(kind: str, details: Dict[str, Any]) -> Dict[str, Any]:
    if kind == "alcohol":
        drinks = standard_drinks(details)
        if drinks is not None:
            details = dict(details, standard_drinks=drinks)
    return details


# --- events --------------------------------------------------------------------

def _normalize(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Read a v1 or v2 record as v2 fields (a v1 record is not rewritten)."""
    if doc.get("schema_version", 1) >= 2:
        return doc
    out = dict(doc)
    start_ms = doc.get("at_epoch_ms")
    minutes = doc.get("duration_minutes")
    end_ms = (start_ms + int(minutes * 60_000)) if (start_ms is not None and minutes) else None
    out.update(
        tz=_tz_name(_home_tz()),
        precision="exact",
        status="done",
        details={},
        links=[],
        source="brad",
        updated_utc=doc.get("created_utc"),
        end_ms=end_ms,
    )
    if end_ms is not None:
        end = datetime.datetime.fromtimestamp(end_ms / 1000, _home_tz())
        out["end_local"] = end.isoformat(timespec="minutes")
    return out


def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    doc = _normalize(doc)
    out = {
        "id": doc["id"],
        "type": doc["type"],
        "at": doc["at_local"],
        "note": doc.get("note", ""),
        "status": doc.get("status", "done"),
        "precision": doc.get("precision", "exact"),
        "tz": doc.get("tz"),
        "updated": doc.get("updated_utc"),
    }
    if doc.get("end_local"):
        out["end"] = doc["end_local"]
    if doc.get("duration_minutes") is not None:
        out["duration_minutes"] = doc["duration_minutes"]
    if doc.get("details"):
        out["details"] = doc["details"]
    if doc.get("links"):
        out["links"] = doc["links"]
    if doc.get("source") and doc.get("source") != "brad":
        out["source"] = doc["source"]
    if doc.get("history"):
        out["edits"] = len(doc["history"])
    return out


def _default_status(kind: str, has_end: bool) -> str:
    if kind == "lab_draw":
        return "pending"
    if kind in _EPISODE_KINDS and not has_end:
        return "open"
    return "done"


def _apply_times(
    doc: Dict[str, Any],
    start: datetime.datetime,
    end: Optional[datetime.datetime],
    tz: datetime.tzinfo,
) -> None:
    if end is not None and end < start:
        raise ValueError("end is before the start")
    doc.update(
        tz=_tz_name(tz),
        at_local=start.astimezone(tz).isoformat(timespec="minutes"),
        at_utc=start.astimezone(datetime.timezone.utc).isoformat(timespec="seconds"),
        at_epoch_ms=_epoch_ms(start),
    )
    if end is None:
        doc.update(end_local=None, end_utc=None, end_ms=None,
                   duration_minutes=None, long_span=False)
    else:
        doc.update(
            end_local=end.astimezone(tz).isoformat(timespec="minutes"),
            end_utc=end.astimezone(datetime.timezone.utc).isoformat(timespec="seconds"),
            end_ms=_epoch_ms(end),
            duration_minutes=round((end - start).total_seconds() / 60.0, 1),
            long_span=(end - start) > datetime.timedelta(days=_LOOKBACK_DAYS),
        )


def save_event(
    event_type: str,
    at: Optional[str] = None,
    note: str = "",
    duration_minutes: Optional[float] = None,
    *,
    end: Optional[str] = None,
    tz: Optional[str] = None,
    precision: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    status: Optional[str] = None,
    links: Optional[List[str]] = None,
    source: str = "brad",
    client_key: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Validate and save one event. Returns {"saved", "duplicate", "warnings"}."""
    db = _need_store()
    kind = _clean_type(event_type)
    note = _clean_note(note)
    details = _with_drinks(kind, dict(_clean_details(details)))
    links = _clean_links(links)
    source = _clean_text(source or "brad", "source", 64) or "brad"
    precision = _clean_choice(precision, PRECISIONS, "precision")
    status = _clean_choice(status, STATUSES, "status")
    if duration_minutes is not None and not (0 <= float(duration_minutes) <= 24 * 60):
        raise ValueError("duration_minutes must be between 0 and 1440")
    if duration_minutes is not None and end:
        raise ValueError("give end or duration_minutes, not both")

    doc_id = _key_id("event", client_key)
    if doc_id:
        existing = db.get(COLLECTION, doc_id)
        if existing:
            return {"saved": _public(existing), "duplicate": True, "warnings": []}

    zone = _effective_tz(tz)
    if at:
        start, date_only = resolve_time(at, zone, "at")
    else:
        start, date_only = (now or datetime.datetime.now(zone)), False
    end_dt = None
    if end:
        end_dt, _ = resolve_time(end, zone, "end")
    elif duration_minutes is not None:
        end_dt = start + datetime.timedelta(minutes=float(duration_minutes))
    if date_only and precision is None:
        precision = "day"

    created = _utc_now_iso()
    doc: Dict[str, Any] = {
        "id": doc_id or secrets.token_hex(8),
        "schema_version": SCHEMA_VERSION,
        "type": kind,
        "note": note,
        "details": details,
        "links": links,
        "source": source,
        "precision": precision or "exact",
        "status": status or _default_status(kind, end_dt is not None),
        "created_utc": created,
        "updated_utc": created,
        "history": [],
    }
    _apply_times(doc, start, end_dt, zone)

    warnings = []
    near = db.query_range(
        COLLECTION, "at_epoch_ms",
        doc["at_epoch_ms"] - _DUP_WINDOW_MS, doc["at_epoch_ms"] + _DUP_WINDOW_MS + 1,
        limit=50,
    )
    if any(d.get("type") == kind for d in near):
        warnings.append(
            "Another event of this kind is within 10 minutes; check it isn't the same one."
        )
    db.put(COLLECTION, doc["id"], doc)
    return {"saved": _public(doc), "duplicate": False, "warnings": warnings}


def add_event(event_type, at=None, note="", duration_minutes=None, now=None, **kwargs):
    """Save one event and return it as shown to users (see save_event)."""
    return save_event(event_type, at, note, duration_minutes, now=now, **kwargs)["saved"]


_EDITABLE = ("type", "note", "details", "status", "links", "precision",
             "at_local", "end_local", "tz", "duration_minutes")


def update_event(
    event_id: str,
    expected_updated: str,
    *,
    event_type: Optional[str] = None,
    at: Optional[str] = None,
    end: Optional[str] = None,
    clear_end: bool = False,
    tz: Optional[str] = None,
    precision: Optional[str] = None,
    note: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    status: Optional[str] = None,
    links: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Change an event; see the update_event tool."""
    db = _need_store()
    event_id = _check_id(event_id)
    raw = db.get(COLLECTION, event_id)
    if not raw:
        raise ValueError("No event with that id")
    doc = dict(_normalize(raw))
    if (expected_updated or "") != (doc.get("updated_utc") or ""):
        raise ValueError("This event changed since you read it; read it again and retry")
    before = {k: doc.get(k) for k in _EDITABLE}

    if event_type is not None:
        doc["type"] = _clean_type(event_type)
    if note is not None:
        doc["note"] = _clean_note(note)
    if details is not None:
        merged = dict(doc.get("details") or {})
        for key, value in _clean_details(details).items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        doc["details"] = _clean_details(_with_drinks(doc["type"], merged))
    if links is not None:
        doc["links"] = _clean_links(links)
    if precision is not None:
        doc["precision"] = _clean_choice(precision, PRECISIONS, "precision") or "exact"
    if status is not None:
        doc["status"] = _clean_choice(status, STATUSES, "status") or doc["status"]
    elif end is not None and doc.get("status") == "open":
        doc["status"] = "done"  # an end time closes an open episode

    if at is not None or end is not None or tz is not None or clear_end:
        zone = _zone(tz) if tz else _zone(doc.get("tz") or _tz_name(_home_tz()))
        if at is not None:
            start, date_only = resolve_time(at, zone, "at")
            if date_only and precision is None:
                doc["precision"] = "day"
        else:
            start = datetime.datetime.fromtimestamp(doc["at_epoch_ms"] / 1000, zone)
        if clear_end:
            end_dt = None
        elif end is not None:
            end_dt, _ = resolve_time(end, zone, "end")
        elif doc.get("end_ms") is not None:
            end_dt = datetime.datetime.fromtimestamp(doc["end_ms"] / 1000, zone)
        else:
            end_dt = None
        _apply_times(doc, start, end_dt, zone)

    changed = {k: v for k, v in before.items() if doc.get(k) != v}
    if not changed:
        return _public(doc)
    history = list(doc.get("history") or [])
    history.append({"at_utc": doc.get("updated_utc"), "previous": changed})
    history = history[-_MAX_HISTORY:]
    while len(history) > 1 and len(json.dumps(history, default=str)) > _MAX_HISTORY_CHARS:
        history.pop(0)
    doc["history"] = history
    doc["schema_version"] = SCHEMA_VERSION
    doc["updated_utc"] = _utc_now_iso()
    db.put(COLLECTION, event_id, doc)
    return _public(doc)


def _parse_date(value: str, field: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value.strip())
    except (AttributeError, ValueError) as e:
        raise ValueError(f"Invalid {field}: expected YYYY-MM-DD") from e


def _date_bounds(start_date: str, end_date: Optional[str]) -> Tuple[int, int]:
    start = _parse_date(start_date, "start_date")
    end = _parse_date(end_date, "end_date") if end_date else start
    if end < start:
        raise ValueError("end_date is before start_date")
    if (end - start).days >= _MAX_RANGE_DAYS:
        raise ValueError(f"Date range is longer than {_MAX_RANGE_DAYS} days")
    tz = _home_tz()
    lo = datetime.datetime.combine(start, datetime.time.min, tz)
    hi = datetime.datetime.combine(end + datetime.timedelta(days=1), datetime.time.min, tz)
    return _epoch_ms(lo), _epoch_ms(hi)


def list_events_between(
    start_date: str,
    end_date: Optional[str] = None,
    event_type: Optional[str] = None,
    status: Optional[str] = None,
):
    """Events that overlap local dates start_date..end_date, oldest first.

    A point event counts on its day; a span counts on every day it touches;
    an open episode counts up to now.
    """
    db = _need_store()
    lo, hi = _date_bounds(start_date, end_date)
    lookback = _LOOKBACK_DAYS * 86_400_000
    docs = db.query_range(COLLECTION, "at_epoch_ms", lo - lookback, hi, limit=_MAX_EVENTS)
    if len(docs) >= _MAX_EVENTS:
        raise ValueError(f"More than {_MAX_EVENTS} events in that range; ask for fewer days")
    by_id = {d["id"]: d for d in docs}
    extras = db.query_eq(COLLECTION, "status", "open") + db.query_eq(COLLECTION, "long_span", True)
    for extra in extras:
        by_id.setdefault(extra["id"], extra)

    kind = _clean_type(event_type) if event_type else None
    status = _clean_choice(status, STATUSES, "status")
    now_ms = _epoch_ms(datetime.datetime.now(datetime.timezone.utc))
    out = []
    for raw in by_id.values():
        doc = _normalize(raw)
        start = doc.get("at_epoch_ms")
        if start is None or start >= hi:
            continue
        end = doc.get("end_ms")
        if end is None:
            end = max(now_ms, start) if doc.get("status") == "open" else start
        if end < lo or (end == lo and end > start):
            continue  # a span ending exactly at midnight belongs to the day before
        if kind and doc.get("type") != kind:
            continue
        if status and doc.get("status") != status:
            continue
        out.append(doc)
    out.sort(key=lambda d: d["at_epoch_ms"])
    return [_public(d) for d in out]


def list_open() -> List[Dict[str, Any]]:
    """Open episodes and pending events (such as lab draws awaiting results)."""
    db = _need_store()
    docs = db.query_eq(COLLECTION, "status", "open") + db.query_eq(COLLECTION, "status", "pending")
    docs.sort(key=lambda d: d.get("at_epoch_ms", 0))
    return [_public(d) for d in docs]


# --- measurements -------------------------------------------------------------

def _clean_metric(metric: str) -> str:
    value = (metric or "").strip().lower().replace(" ", "_")
    if not _METRIC_RE.match(value):
        raise ValueError(
            "metric must be a short name of letters, digits, _ . or - "
            "(e.g. 'temperature', 'ldl_cholesterol')"
        )
    return value


def _parse_number(value_text: str) -> Tuple[Optional[str], Optional[float]]:
    """Comparator and number. Commas are thousands separators ("12,500");
    anything else (such as a decimal comma) leaves the number unset."""
    match = _NUMBER_RE.match(value_text)
    if not match:
        return None, None
    return match.group(1), float(match.group(2).replace(",", ""))


_M_FIELDS = ("id", "metric", "value_text", "value", "comparator", "unit", "at_local",
             "precision", "tz", "event_id", "name_as_printed", "loinc", "ref_low",
             "ref_high", "ref_text", "flag", "report_date", "corrects", "source", "note")


def _m_public(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: doc.get(k) for k in _M_FIELDS if doc.get(k) not in (None, "")}
    out["at"] = out.pop("at_local", None)
    return out


def save_measurement(
    metric: str,
    value_text: str,
    at: Optional[str] = None,
    *,
    unit: str = "",
    value: Optional[float] = None,
    comparator: Optional[str] = None,
    tz: Optional[str] = None,
    precision: Optional[str] = None,
    event_id: Optional[str] = None,
    name_as_printed: str = "",
    loinc: str = "",
    ref_low: Optional[float] = None,
    ref_high: Optional[float] = None,
    ref_text: str = "",
    flag: str = "",
    report_date: str = "",
    corrects: Optional[str] = None,
    source: str = "brad",
    note: str = "",
    client_key: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Validate and save one measurement. Returns {"saved", "duplicate", "warnings"}."""
    db = _need_store()
    metric = _clean_metric(metric)
    value_text = _clean_text(value_text, "value_text", 64)
    if not value_text:
        raise ValueError("value_text is required: the value exactly as printed or said")
    parsed_cmp, parsed = _parse_number(value_text)
    if value is None:
        value = parsed
    if comparator is None:
        comparator = parsed_cmp
    if comparator not in (None, "<", ">", "<=", ">="):
        raise ValueError("comparator must be one of <, >, <=, >=")
    precision = _clean_choice(precision, PRECISIONS, "precision")
    if event_id:
        event_id = _check_id(event_id)
        if not db.get(COLLECTION, event_id):
            raise ValueError("No event with that event_id")
    if corrects:
        corrects = _check_id(corrects, "corrects")
        if not db.get(MEASUREMENTS, corrects):
            raise ValueError("No measurement with that corrects id")

    doc_id = _key_id("measurement", client_key)
    if doc_id:
        existing = db.get(MEASUREMENTS, doc_id)
        if existing:
            return {"saved": _m_public(existing), "duplicate": True, "warnings": []}

    zone = _effective_tz(tz)
    if at:
        when, date_only = resolve_time(at, zone, "at")
    else:
        when, date_only = (now or datetime.datetime.now(zone)), False
    if date_only and precision is None:
        precision = "day"

    doc = {
        "id": doc_id or secrets.token_hex(8),
        "schema_version": SCHEMA_VERSION,
        "metric": metric,
        "value_text": value_text,
        "value": float(value) if value is not None else None,
        "comparator": comparator,
        "unit": _clean_text(unit, "unit", 32),
        "tz": _tz_name(zone),
        "precision": precision or "exact",
        "at_local": when.astimezone(zone).isoformat(timespec="minutes"),
        "at_utc": when.astimezone(datetime.timezone.utc).isoformat(timespec="seconds"),
        "at_epoch_ms": _epoch_ms(when),
        "event_id": event_id or None,
        "name_as_printed": _clean_text(name_as_printed, "name_as_printed"),
        "loinc": _clean_text(loinc, "loinc", 16),
        "ref_low": float(ref_low) if ref_low is not None else None,
        "ref_high": float(ref_high) if ref_high is not None else None,
        "ref_text": _clean_text(ref_text, "ref_text"),
        "flag": _clean_text(flag, "flag", 16),
        "report_date": _clean_text(report_date, "report_date", 32),
        "corrects": corrects or None,
        "source": _clean_text(source or "brad", "source", 64) or "brad",
        "note": _clean_note(note),
        "created_utc": _utc_now_iso(),
    }
    warnings = []
    v, low, high = doc["value"], doc["ref_low"], doc["ref_high"]
    if v is not None and ((high is not None and high > 0 and v > 5 * high)
                          or (low is not None and low > 0 and v < low / 5)):
        warnings.append(
            "This value is more than 5 times outside its reference range; "
            "read it back to the user once more."
        )
    db.put(MEASUREMENTS, doc["id"], doc)
    return {"saved": _m_public(doc), "duplicate": False, "warnings": warnings}


def list_measurements_between(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    metric: Optional[str] = None,
    event_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    db = _need_store()
    if event_id:
        docs = db.query_eq(MEASUREMENTS, "event_id", _check_id(event_id), limit=_MAX_EVENTS)
        if start_date:
            lo, hi = _date_bounds(start_date, end_date)
            docs = [d for d in docs if lo <= d.get("at_epoch_ms", 0) < hi]
    else:
        if not start_date:
            raise ValueError("Give start_date, or event_id")
        lo, hi = _date_bounds(start_date, end_date)
        docs = db.query_range(MEASUREMENTS, "at_epoch_ms", lo, hi, limit=_MAX_EVENTS)
    if metric:
        wanted = _clean_metric(metric)
        docs = [d for d in docs if d.get("metric") == wanted]
    docs.sort(key=lambda d: d.get("at_epoch_ms", 0))
    return [_m_public(d) for d in docs]


# --- tools ---------------------------------------------------------------------

def _ok(payload: Dict[str, Any]) -> str:
    return json.dumps(payload)


def _err(exc: Exception) -> str:
    return json.dumps({"error": str(exc)})


_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                         idempotentHint=False, openWorldHint=False)
_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                          idempotentHint=True, openWorldHint=False)


def register_tools(app):
    """Register the health log tools on the (filtered) FastMCP app."""

    @app.tool(name="event_kinds", annotations=_READ)
    async def event_kinds_tool() -> str:
        """How to log life events for health analysis: the kinds, their detail
        fields, the follow-up questions to ask, and what belongs in Garmin instead.

        Call this once per conversation before logging events or measurements.
        """
        return _ok(kinds_guide.guide())

    @app.tool(name="log_event", annotations=_WRITE)
    async def log_event_tool(
        event_type: str,
        at: Optional[str] = None,
        note: str = "",
        duration_minutes: Optional[float] = None,
        end: Optional[str] = None,
        tz: Optional[str] = None,
        precision: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        links: Optional[List[str]] = None,
        client_key: Optional[str] = None,
    ) -> str:
        """Save something the user did, ate, drank, felt or was exposed to, so it
        can later be lined up with their Garmin data.

        Call event_kinds first for the kinds and the follow-up questions; ask the
        questions together in one message and never guess a field the user skipped.
        Weight, workouts the band missed, water and blood pressure go to Garmin
        with its own tools, not here.

        Args:
            event_type: The kind: food, alcohol, caffeine, substance, supplement,
                medicine, vaccine, sleep, nap, checkin, symptom, injury,
                environment, lab_draw or other. Any other word is kept as given.
            at: Start: "YYYY-MM-DDTHH:MM" local time, a timestamp with a UTC
                offset, a date alone (saved with precision "day"), or omit for now.
            note: The user's own words.
            duration_minutes: Length in minutes (or give end instead).
            end: End time, same formats as at.
            tz: IANA zone for these times; default is an open travel event's zone,
                else the user's home zone.
            precision: exact, about, part_of_day or day.
            details: Structured fields for the kind (see event_kinds).
            status: open (still going on), pending (waiting for results), done,
                cancelled or retracted. Default: lab_draw pending, an episode
                without an end open, else done.
            links: Ids of related events or measurements.
            client_key: Any unique string for this entry; saving again with the
                same key returns the saved event instead of a duplicate.
        """
        try:
            return _ok(save_event(
                event_type, at, note, duration_minutes, end=end, tz=tz,
                precision=precision, details=details, status=status, links=links,
                client_key=client_key,
            ))
        except ValueError as e:
            return _err(e)

    @app.tool(name="update_event", annotations=_WRITE)
    async def update_event_tool(
        event_id: str,
        expected_updated: str,
        event_type: Optional[str] = None,
        at: Optional[str] = None,
        end: Optional[str] = None,
        clear_end: bool = False,
        tz: Optional[str] = None,
        precision: Optional[str] = None,
        note: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        links: Optional[List[str]] = None,
    ) -> str:
        """Change an event, for example to close a symptom episode (end and
        status "done") or to mark a lab draw done once its results are saved.

        Args:
            event_id: The event's id.
            expected_updated: The event's "updated" value as you last read it.
                The change is refused if the event changed since.
            event_type, at, end, tz, precision, note, status, links: New values.
            clear_end: True removes the end time.
            details: Fields to add or change; a field set to null is removed.
        """
        try:
            return _ok({"updated": update_event(
                event_id, expected_updated, event_type=event_type, at=at, end=end,
                clear_end=clear_end, tz=tz, precision=precision, note=note,
                details=details, status=status, links=links,
            )})
        except ValueError as e:
            return _err(e)

    @app.tool(name="list_events", annotations=_READ)
    async def list_events_tool(
        start_date: str,
        end_date: Optional[str] = None,
        event_type: Optional[str] = None,
        status: Optional[str] = None,
    ) -> str:
        """List events that overlap the given local dates, oldest first. Spans
        count on every day they touch, and open episodes up to now.

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date, YYYY-MM-DD (inclusive); defaults to start_date.
            event_type: Only events of this kind, e.g. "alcohol".
            status: Only events with this status.
        """
        try:
            events = list_events_between(start_date, end_date, event_type, status)
            return _ok({"count": len(events), "events": events})
        except ValueError as e:
            return _err(e)

    @app.tool(name="list_open_events", annotations=_READ)
    async def list_open_events_tool() -> str:
        """List open episodes (symptoms, injuries, travel) and pending events
        (lab draws waiting for results)."""
        try:
            events = list_open()
            return _ok({"count": len(events), "events": events})
        except (ValueError, RuntimeError) as e:
            return _err(e)

    @app.tool(name="delete_event", annotations=_DELETE)
    async def delete_event_tool(event_id: str) -> str:
        """Delete one event, with its edit history, by its id.

        Args:
            event_id: The id returned by log_event or list_events.
        """
        try:
            event_id = _check_id(event_id)
            return _ok({"deleted": _need_store().delete(COLLECTION, event_id), "id": event_id})
        except (ValueError, RuntimeError) as e:
            return _err(e)

    @app.tool(name="log_measurement", annotations=_WRITE)
    async def log_measurement_tool(
        metric: str,
        value_text: str,
        at: Optional[str] = None,
        unit: str = "",
        value: Optional[float] = None,
        comparator: Optional[str] = None,
        tz: Optional[str] = None,
        precision: Optional[str] = None,
        event_id: Optional[str] = None,
        name_as_printed: str = "",
        loinc: str = "",
        ref_low: Optional[float] = None,
        ref_high: Optional[float] = None,
        ref_text: str = "",
        flag: str = "",
        report_date: str = "",
        corrects: Optional[str] = None,
        source: str = "brad",
        note: str = "",
        client_key: Optional[str] = None,
    ) -> str:
        """Save one value at one moment: a lab result, a temperature reading, a
        daily symptom severity, or a day flag such as alcohol_free_day.

        For lab results, read every value back to the user before saving, and
        link each to its lab_draw event with event_id.

        Args:
            metric: Short name, e.g. "temperature", "ldl_cholesterol",
                "symptom_severity", "alcohol_free_day".
            value_text: The value exactly as printed or said, e.g. "<0.5" or "101.2".
            at: When it was measured (for labs: when the blood was drawn).
            unit: As printed, e.g. "mg/dL" or "F".
            value: The number, if value_text isn't a plain number.
            comparator: <, >, <= or >= when the value is a bound.
            tz: IANA zone, as for log_event.
            precision: exact, about, part_of_day or day.
            event_id: The event this belongs to (lab draw, symptom episode).
            name_as_printed: The test name exactly as the lab printed it.
            loinc: The LOINC code, when known.
            ref_low: Low end of the lab's reference range.
            ref_high: High end of the lab's reference range.
            ref_text: The reference range as printed.
            flag: The lab's flag, e.g. "H" or "L".
            report_date: The date on the lab report.
            corrects: Id of an earlier measurement this one corrects.
            source: "brad" for what the user said, or the device or lab.
            note: Anything else.
            client_key: Any unique string for this value; a retry with the same
                key returns the saved measurement instead of a duplicate.
        """
        try:
            return _ok(save_measurement(
                metric, value_text, at, unit=unit, value=value, comparator=comparator,
                tz=tz, precision=precision, event_id=event_id,
                name_as_printed=name_as_printed, loinc=loinc, ref_low=ref_low,
                ref_high=ref_high, ref_text=ref_text, flag=flag,
                report_date=report_date, corrects=corrects, source=source, note=note,
                client_key=client_key,
            ))
        except ValueError as e:
            return _err(e)

    @app.tool(name="list_measurements", annotations=_READ)
    async def list_measurements_tool(
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        metric: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> str:
        """List measurements by local dates, by metric, or for one event (such
        as every result of a lab draw), oldest first.

        Args:
            start_date: First local date, YYYY-MM-DD (needed unless event_id is given).
            end_date: Last local date (inclusive); defaults to start_date.
            metric: Only this metric.
            event_id: Only measurements linked to this event.
        """
        try:
            items = list_measurements_between(start_date, end_date, metric, event_id)
            return _ok({"count": len(items), "measurements": items})
        except ValueError as e:
            return _err(e)

    @app.tool(name="delete_measurement", annotations=_DELETE)
    async def delete_measurement_tool(measurement_id: str) -> str:
        """Delete one measurement by its id.

        Args:
            measurement_id: The id returned by log_measurement or list_measurements.
        """
        try:
            measurement_id = _check_id(measurement_id, "measurement_id")
            return _ok({"deleted": _need_store().delete(MEASUREMENTS, measurement_id),
                        "id": measurement_id})
        except (ValueError, RuntimeError) as e:
            return _err(e)

    return app
