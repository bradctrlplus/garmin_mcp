"""Nightly copy of the user's Garmin data into the server's own store.

Reading Garmin goes through its unofficial sign-in, one day or one activity
per call, so analysing months of data through the connector is slow. This
module copies a window of days (today and the few days before, since Garmin
fills in late data) into the store each night, so analysis can read it all at
once. It is also a backup if Garmin's sign-in ever changes.

Run it as ``garmin-mcp-sync`` (a Cloud Run job started by Cloud Scheduler; see
deploy/cloudrun). It uses the same stored Garmin tokens as the server
(GARMIN_TOKEN_SYNC=store) and saves refreshed tokens back. No model runs in
it. It prints only counts and item names, never health values.

Collections (all prefixed like the rest of the store):

- ``garmin_days``: one document per local date with the main numbers.
- ``garmin_raw``: Garmin's full answer per date and item, as JSON text
  (Firestore can't store Garmin's nested lists directly).
- ``garmin_activities``, ``garmin_weigh_ins``, ``garmin_blood_pressure``:
  one document per activity, weigh-in or reading.
- ``garmin_sync_runs``: one document per run with counts and failures.

The read tools registered here (list_garmin_days and friends) read only the
copy, never Garmin.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from mcp.types import ToolAnnotations

from garmin_mcp.local_time import user_timezone

DAYS = "garmin_days"
RAW = "garmin_raw"
ACTIVITIES = "garmin_activities"
WEIGH_INS = "garmin_weigh_ins"
BLOOD_PRESSURE = "garmin_blood_pressure"
RUNS = "garmin_sync_runs"

# item name -> garminconnect method taking one date (YYYY-MM-DD)
DAILY_ITEMS = {
    "summary": "get_user_summary",
    "sleep": "get_sleep_data",
    "hrv": "get_hrv_data",
    "rhr": "get_rhr_day",
    "stress": "get_stress_data",
    "respiration": "get_respiration_data",
    "spo2": "get_spo2_data",
    "training_readiness": "get_training_readiness",
    "hydration": "get_hydration_data",
    "lifestyle": "get_lifestyle_logging_data",
}

DEFAULT_DAYS = 4  # today and the 3 days before
MAX_DAYS = 366
_MAX_RAW_CHARS = 900_000  # Firestore documents are capped at 1 MiB
_MAX_DAYS_PER_READ = 92

store = None  # set by configure()


def configure(sync_store) -> None:
    global store
    store = sync_store


def _need_store():
    if store is None:
        raise RuntimeError("the Garmin copy is not configured")
    return store


def _tz() -> datetime.tzinfo:
    return user_timezone() or datetime.timezone.utc


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _dig(obj: Any, *path: Any) -> Any:
    for key in path:
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list) and isinstance(key, int) and -len(obj) <= key < len(obj):
            obj = obj[key]
        else:
            return None
    return obj


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def summarize(raw: Dict[str, Any]) -> Dict[str, Any]:
    """The main numbers for one day, from Garmin's answers. Missing ones are left out."""
    s, sleep, hrv = raw.get("summary"), raw.get("sleep"), raw.get("hrv")
    readiness = raw.get("training_readiness")
    if isinstance(readiness, list):
        readiness = readiness[0] if readiness else None
    bb = raw.get("body_battery")
    out = {
        "steps": _dig(s, "totalSteps"),
        "resting_hr": _first(_dig(s, "restingHeartRate"),
                             _dig(raw.get("rhr"), "allMetrics", "metricsMap",
                                  "WELLNESS_RESTING_HEART_RATE", 0, "value")),
        "min_hr": _dig(s, "minHeartRate"),
        "max_hr": _dig(s, "maxHeartRate"),
        "stress_avg": _dig(s, "averageStressLevel"),
        "stress_max": _dig(s, "maxStressLevel"),
        "body_battery_high": _dig(s, "bodyBatteryHighestValue"),
        "body_battery_low": _dig(s, "bodyBatteryLowestValue"),
        "body_battery_charged": _first(_dig(s, "bodyBatteryChargedValue"), _dig(bb, "charged")),
        "body_battery_drained": _first(_dig(s, "bodyBatteryDrainedValue"), _dig(bb, "drained")),
        "calories_total": _dig(s, "totalKilocalories"),
        "calories_active": _dig(s, "activeKilocalories"),
        "intensity_min_moderate": _dig(s, "moderateIntensityMinutes"),
        "intensity_min_vigorous": _dig(s, "vigorousIntensityMinutes"),
        "floors_up": _dig(s, "floorsAscended"),
        "spo2_avg": _first(_dig(s, "averageSpo2"), _dig(raw.get("spo2"), "averageSpO2")),
        "spo2_low": _first(_dig(s, "lowestSpo2"), _dig(raw.get("spo2"), "lowestSpO2")),
        "respiration_waking_avg": _first(_dig(s, "avgWakingRespirationValue"),
                                         _dig(raw.get("respiration"), "avgWakingRespirationValue")),
        "respiration_sleep_avg": _dig(raw.get("respiration"), "avgSleepRespirationValue"),
        "sleep_seconds": _dig(sleep, "dailySleepDTO", "sleepTimeSeconds"),
        "sleep_deep_seconds": _dig(sleep, "dailySleepDTO", "deepSleepSeconds"),
        "sleep_light_seconds": _dig(sleep, "dailySleepDTO", "lightSleepSeconds"),
        "sleep_rem_seconds": _dig(sleep, "dailySleepDTO", "remSleepSeconds"),
        "sleep_awake_seconds": _dig(sleep, "dailySleepDTO", "awakeSleepSeconds"),
        "sleep_start_ms": _dig(sleep, "dailySleepDTO", "sleepStartTimestampGMT"),
        "sleep_end_ms": _dig(sleep, "dailySleepDTO", "sleepEndTimestampGMT"),
        "sleep_score": _dig(sleep, "dailySleepDTO", "sleepScores", "overall", "value"),
        "hrv_last_night_avg": _first(_dig(hrv, "hrvSummary", "lastNightAvg"),
                                     _dig(sleep, "avgOvernightHrv")),
        "hrv_weekly_avg": _dig(hrv, "hrvSummary", "weeklyAvg"),
        "hrv_status": _first(_dig(hrv, "hrvSummary", "status"), _dig(sleep, "hrvStatus")),
        "training_readiness": _dig(readiness, "score"),
        "training_readiness_level": _dig(readiness, "level"),
        "hydration_ml": _dig(raw.get("hydration"), "valueInML"),
    }
    return {k: v for k, v in out.items() if v is not None}


def _raw_doc(date: str, item: str, data: Any) -> Dict[str, Any]:
    text = json.dumps(data, default=str, separators=(",", ":"))
    doc = {"date": date, "item": item, "synced_utc": _utc_now_iso()}
    if len(text) > _MAX_RAW_CHARS:
        doc.update(too_large=True, chars=len(text))
    else:
        doc["data_json"] = text
    return doc


def _error(item: str, date: str, exc: Exception) -> Dict[str, str]:
    # Only the exception type: messages can repeat request details.
    return {"item": item, "date": date, "error": type(exc).__name__}


def _dates(start: datetime.date, end: datetime.date) -> List[str]:
    return [(start + datetime.timedelta(days=i)).isoformat()
            for i in range((end - start).days + 1)]


def _ms(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_gmt(text: Any) -> Optional[int]:
    """Garmin's "YYYY-MM-DD HH:MM:SS" GMT strings to epoch ms."""
    if not isinstance(text, str) or not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(text.replace(" ", "T").replace("Z", ""))
    except ValueError:
        return None
    return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)


def _activity_doc(a: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    activity_id = a.get("activityId")
    if activity_id is None:
        return None
    start_ms = _first(_ms(a.get("beginTimestamp")), _parse_gmt(a.get("startTimeGMT")))
    doc = {
        "id": str(activity_id),
        "activity_id": activity_id,
        "name": a.get("activityName"),
        "type": _dig(a, "activityType", "typeKey"),
        "start_local": a.get("startTimeLocal"),
        "start_gmt": a.get("startTimeGMT"),
        "at_epoch_ms": start_ms,
        "duration_s": a.get("duration"),
        "distance_m": a.get("distance"),
        "avg_hr": a.get("averageHR"),
        "max_hr": a.get("maxHR"),
        "calories": a.get("calories"),
        "aerobic_te": a.get("aerobicTrainingEffect"),
        "anaerobic_te": a.get("anaerobicTrainingEffect"),
        "manual": a.get("manualActivity"),
        "synced_utc": _utc_now_iso(),
    }
    doc.update({k: v for k, v in _raw_doc("", "activity", a).items()
                if k in ("data_json", "too_large", "chars")})
    return doc


def _weigh_in_docs(data: Any) -> List[Dict[str, Any]]:
    out = []
    for day in _dig(data, "dailyWeightSummaries") or []:
        for m in (day or {}).get("allWeightMetrics") or []:
            pk = m.get("samplePk")
            at_ms = _first(_ms(m.get("timestampGMT")), _ms(m.get("date")))
            if pk is None or at_ms is None:
                continue
            grams = m.get("weight")
            out.append({
                "id": str(pk),
                "at_epoch_ms": at_ms,
                "calendar_date": m.get("calendarDate") or day.get("summaryDate"),
                "weight_kg": round(grams / 1000.0, 3) if isinstance(grams, (int, float)) else None,
                "bmi": m.get("bmi"),
                "body_fat_percent": m.get("bodyFat"),
                "source_type": m.get("sourceType"),
                "data_json": json.dumps(m, default=str, separators=(",", ":")),
                "synced_utc": _utc_now_iso(),
            })
    return out


def _blood_pressure_docs(data: Any) -> List[Dict[str, Any]]:
    out = []
    for summary in _dig(data, "measurementSummaries") or []:
        for m in (summary or {}).get("measurements") or []:
            when = _first(m.get("measurementTimestampGMT"), m.get("measurementTimestampLocal"))
            at_ms = _parse_gmt(m.get("measurementTimestampGMT"))
            if when is None:
                continue
            key = hashlib.sha256(f"bp:{when}:{m.get('version')}".encode()).hexdigest()[:16]
            out.append({
                "id": key,
                "at_epoch_ms": at_ms,
                "measured_gmt": m.get("measurementTimestampGMT"),
                "measured_local": m.get("measurementTimestampLocal"),
                "systolic": m.get("systolic"),
                "diastolic": m.get("diastolic"),
                "pulse": m.get("pulse"),
                "source_type": m.get("sourceType"),
                "data_json": json.dumps(m, default=str, separators=(",", ":")),
                "synced_utc": _utc_now_iso(),
            })
    return out


def run(
    db,
    client,
    start: datetime.date,
    end: datetime.date,
    pause: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Copy Garmin data for local dates start..end into db. Returns the run record."""
    if end < start:
        raise ValueError("end is before start")
    if (end - start).days >= MAX_DAYS:
        raise ValueError(f"window is longer than {MAX_DAYS} days")
    started = datetime.datetime.now(datetime.timezone.utc)
    dates = _dates(start, end)
    errors: List[Dict[str, str]] = []
    counts = {"days": 0, "raw": 0, "activities": 0, "weigh_ins": 0, "blood_pressure": 0}
    calls = 0
    stopped: Optional[str] = None

    def call(item: str, date: str, method: str, *args):
        nonlocal calls, stopped
        if stopped:
            return None, False
        if calls:
            sleep(pause)
        calls += 1
        try:
            return getattr(client, method)(*args), True
        except Exception as exc:  # one failed item doesn't stop the run...
            errors.append(_error(item, date, exc))
            if _is_fatal(exc):  # ...but a rejected sign-in or a rate limit does
                stopped = type(exc).__name__
            return None, False

    # Body Battery comes as one list for the whole window.
    bb_by_date: Dict[str, Any] = {}
    bb, ok = call("body_battery", dates[0], "get_body_battery", dates[0], dates[-1])
    if ok:
        for entry in bb or []:
            if isinstance(entry, dict) and entry.get("date"):
                bb_by_date[str(entry["date"])] = entry

    for date in dates:
        raw: Dict[str, Any] = {}
        failed = []
        for item, method in DAILY_ITEMS.items():
            data, ok = call(item, date, method, date)
            if not ok:
                failed.append(item)
                continue
            raw[item] = data
            db.put(RAW, f"{date}_{item}", _raw_doc(date, item, data))
            counts["raw"] += 1
        if date in bb_by_date:
            raw["body_battery"] = bb_by_date[date]
            db.put(RAW, f"{date}_body_battery", _raw_doc(date, "body_battery", bb_by_date[date]))
            counts["raw"] += 1
        previous = db.get(DAYS, date) or {}
        summary = dict(previous.get("summary") or {})
        summary.update(summarize(raw))  # keep last values for items that failed tonight
        db.put(DAYS, date, {
            "date": date,
            "summary": summary,
            "items": sorted(raw),
            "failed_items": failed,
            "synced_utc": _utc_now_iso(),
        })
        counts["days"] += 1

    activities, ok = call("activities", dates[0], "get_activities_by_date", dates[0], dates[-1])
    for a in (activities or []) if ok else []:
        doc = _activity_doc(a) if isinstance(a, dict) else None
        if doc:
            db.put(ACTIVITIES, doc["id"], doc)
            counts["activities"] += 1

    weigh_ins, ok = call("weigh_ins", dates[0], "get_weigh_ins", dates[0], dates[-1])
    for doc in _weigh_in_docs(weigh_ins) if ok else []:
        db.put(WEIGH_INS, doc["id"], doc)
        counts["weigh_ins"] += 1

    readings, ok = call("blood_pressure", dates[0], "get_blood_pressure", dates[0], dates[-1])
    for doc in _blood_pressure_docs(readings) if ok else []:
        db.put(BLOOD_PRESSURE, doc["id"], doc)
        counts["blood_pressure"] += 1

    finished = datetime.datetime.now(datetime.timezone.utc)
    record = {
        "id": started.strftime("%Y%m%dT%H%M%SZ"),
        "started_utc": started.isoformat(timespec="seconds"),
        "started_ms": int(started.timestamp() * 1000),
        "finished_utc": finished.isoformat(timespec="seconds"),
        "start_date": dates[0],
        "end_date": dates[-1],
        "calls": calls,
        "counts": counts,
        "errors": errors[:200],
        "stopped": stopped,
        "ok": not errors,
    }
    db.put(RUNS, record["id"], record)
    return record


def _is_fatal(exc: Exception) -> bool:
    """Sign-in rejected or rate-limited: further calls would fail the same way."""
    try:
        from garminconnect import (  # type: ignore
            GarminConnectAuthenticationError,
            GarminConnectTooManyRequestsError,
        )
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError))


def window(days: int, today: Optional[datetime.date] = None):
    """Today and the days-1 local days before it."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}")
    today = today or datetime.datetime.now(_tz()).date()
    return today - datetime.timedelta(days=days - 1), today


# --- command line --------------------------------------------------------------

def _default_days() -> int:
    raw = os.getenv("GARMIN_SYNC_DAYS", "").strip()
    return int(raw) if raw else DEFAULT_DAYS


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point for garmin-mcp-sync.

    Exit codes: 0 when the copy ran (single failed items are recorded in the
    run document), 1 when Garmin stopped it or nothing was copied, 2 when it
    couldn't start (settings, store or sign-in)."""
    parser = argparse.ArgumentParser(
        prog="garmin-mcp-sync",
        description="Copy recent Garmin data into the server's store (GARMIN_MCP_STORE).",
    )
    parser.add_argument("--days", type=int, default=None,
                        help=f"today and the days before it to copy (default {DEFAULT_DAYS}, "
                             "or GARMIN_SYNC_DAYS)")
    parser.add_argument("--start", help="first local date, YYYY-MM-DD (instead of --days)")
    parser.add_argument("--end", help="last local date, YYYY-MM-DD (default today)")
    parser.add_argument("--pause", type=float, default=1.0,
                        help="seconds between Garmin calls (default 1)")
    args = parser.parse_args(argv)

    from garmin_mcp import init_api, kvstore, load_credentials, token_sync

    try:
        if args.start:
            start = datetime.date.fromisoformat(args.start)
            end = (datetime.date.fromisoformat(args.end) if args.end
                   else datetime.datetime.now(_tz()).date())
        else:
            start, end = window(args.days or _default_days())
        db = kvstore.store_from_env()
        token_dir = None
        if token_sync.enabled_from_env():
            token_dir = token_sync.prepare(db, os.getenv("GARMIN_TOKENS_SEED_FILE"))
            if not token_dir:
                print("Garmin copy: no stored Garmin sign-in; run garmin-login first.",
                      file=sys.stderr)
                return 2
            os.environ["GARMINTOKENS"] = token_dir
        email, password = load_credentials()
    except ValueError as exc:
        print(f"Garmin copy: {exc}", file=sys.stderr)
        return 2

    if token_dir:
        # Save refreshed tokens every minute, not only at the end, so a run the
        # job's timeout cuts short doesn't lose a refresh.
        token_sync.start(db, token_dir)
    try:
        client = init_api(email, password)
        if client is None:
            print("Garmin copy: Garmin sign-in failed.", file=sys.stderr)
            return 2
        record = run(db, client, start, end, pause=args.pause)
    finally:
        if token_dir:
            token_sync.flush()

    print(
        f"Garmin copy {record['start_date']}..{record['end_date']}: "
        + ", ".join(f"{k} {v}" for k, v in record["counts"].items())
        + f"; {len(record['errors'])} item(s) failed"
        + (": " + ", ".join(sorted({e['item'] for e in record['errors']})) if record["errors"] else ""),
        file=sys.stderr,
    )
    if record["stopped"]:
        print(f"Garmin copy stopped early: {record['stopped']}.", file=sys.stderr)
        return 1
    if record["calls"] and len(record["errors"]) >= record["calls"]:
        return 1  # nothing copied
    # Single failed items are recorded in garmin_sync_runs; don't make Cloud Run
    # retry the whole job for them.
    return 0


# --- read tools (the copy only) ------------------------------------------------

def _bounds_ms(start_date: str, end_date: Optional[str]):
    try:
        start = datetime.date.fromisoformat(start_date.strip())
        end = datetime.date.fromisoformat(end_date.strip()) if end_date else start
    except (AttributeError, ValueError) as e:
        raise ValueError("Invalid date: expected YYYY-MM-DD") from e
    if end < start:
        raise ValueError("end_date is before start_date")
    if (end - start).days >= MAX_DAYS:
        raise ValueError(f"Date range is longer than {MAX_DAYS} days")
    tz = _tz()
    lo = datetime.datetime.combine(start, datetime.time.min, tz)
    hi = datetime.datetime.combine(end + datetime.timedelta(days=1), datetime.time.min, tz)
    return start, end, int(lo.timestamp() * 1000), int(hi.timestamp() * 1000)


def _strip_raw(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in doc.items() if k not in ("data_json",)}


def list_days(start_date: str, end_date: Optional[str] = None) -> List[Dict[str, Any]]:
    start, end, _, _ = _bounds_ms(start_date, end_date)
    if (end - start).days >= _MAX_DAYS_PER_READ:
        raise ValueError(f"Ask for {_MAX_DAYS_PER_READ} days or fewer at a time")
    db = _need_store()
    out = []
    for date in _dates(start, end):
        doc = db.get(DAYS, date)
        if doc:
            out.append({"date": date, "summary": doc.get("summary", {}),
                        "failed_items": doc.get("failed_items", []),
                        "synced_utc": doc.get("synced_utc")})
    return out


def _list_range(collection: str, start_date: str, end_date: Optional[str]):
    _, _, lo, hi = _bounds_ms(start_date, end_date)
    docs = _need_store().query_range(collection, "at_epoch_ms", lo, hi, limit=2000)
    return [_strip_raw(d) for d in docs]


def register_tools(app):
    """Register the read tools for the nightly Garmin copy."""
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    def _guard(fn):
        try:
            return json.dumps(fn())
        except (ValueError, RuntimeError) as e:
            return json.dumps({"error": str(e)})

    @app.tool(name="list_garmin_days", annotations=read)
    async def list_garmin_days_tool(start_date: str, end_date: Optional[str] = None) -> str:
        """Daily Garmin numbers (sleep, HRV, resting heart rate, stress, Body
        Battery, steps, SpO2, respiration, training readiness) from the nightly
        copy in the user's own database. Faster than asking Garmin day by day;
        use it for analysis over weeks or months.

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date (inclusive); up to 92 days per call.
        """
        return _guard(lambda: {"days": list_days(start_date, end_date)})

    @app.tool(name="list_garmin_activities", annotations=read)
    async def list_garmin_activities_tool(start_date: str, end_date: Optional[str] = None) -> str:
        """Activities from the nightly Garmin copy (type, start, length,
        distance, heart rate, training effect, whether entered by hand).

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date (inclusive).
        """
        return _guard(lambda: {"activities": _list_range(ACTIVITIES, start_date, end_date)})

    @app.tool(name="list_garmin_weigh_ins", annotations=read)
    async def list_garmin_weigh_ins_tool(start_date: str, end_date: Optional[str] = None) -> str:
        """Weigh-ins from the nightly Garmin copy, in kilograms.

        Args:
            start_date: First local date, YYYY-MM-DD.
            end_date: Last local date (inclusive).
        """
        return _guard(lambda: {"weigh_ins": _list_range(WEIGH_INS, start_date, end_date)})

    @app.tool(name="get_garmin_copy_raw", annotations=read)
    async def get_garmin_copy_raw_tool(date: str, item: str) -> str:
        """Garmin's full answer for one local date and item from the nightly copy,
        when the daily numbers aren't enough.

        Args:
            date: Local date, YYYY-MM-DD.
            item: One of summary, sleep, hrv, rhr, stress, respiration, spo2,
                training_readiness, hydration, lifestyle, body_battery.
        """
        def get():
            _bounds_ms(date, None)
            if item not in DAILY_ITEMS and item != "body_battery":
                raise ValueError("Unknown item")
            doc = _need_store().get(RAW, f"{date.strip()}_{item}")
            if not doc:
                return {"found": False}
            if doc.get("too_large"):
                return {"found": True, "too_large": True}
            return {"found": True, "synced_utc": doc.get("synced_utc"),
                    "data": json.loads(doc["data_json"])}
        return _guard(get)

    @app.tool(name="garmin_copy_status", annotations=read)
    async def garmin_copy_status_tool() -> str:
        """The last two weeks of nightly Garmin copy runs: when each ran, what
        it copied, and which items failed."""
        def status():
            now = datetime.datetime.now(datetime.timezone.utc)
            lo = int((now - datetime.timedelta(days=14)).timestamp() * 1000)
            runs = _need_store().query_range(RUNS, "started_ms", lo, int(now.timestamp() * 1000) + 1)
            runs.sort(key=lambda r: r.get("started_ms", 0), reverse=True)
            return {"runs": runs}
        return _guard(status)

    return app


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
