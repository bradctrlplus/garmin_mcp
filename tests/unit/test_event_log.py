"""Personal health log (GARMIN_EVENT_LOG) backed by the memory store."""

import asyncio
import datetime
import json
import logging
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP

import garmin_mcp
from garmin_mcp import event_log
from garmin_mcp.kvstore import MemoryStore

ET = datetime.timezone(datetime.timedelta(hours=-5))


@pytest.fixture(autouse=True)
def _store(monkeypatch):
    monkeypatch.setenv("GARMIN_TZ", "America/New_York")
    store = MemoryStore()
    event_log.configure(store)
    yield store
    event_log.configure(None)


def _tools():
    app = FastMCP("events")
    proxy = garmin_mcp._ToolFilter(app, set(), set())
    event_log.register_tools(proxy)
    assert proxy.unannotated_tool_names() == []

    def call(name, args):
        result = asyncio.run(app.call_tool(name, args))
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text)

    return app, call


# --- v1 behaviour kept ------------------------------------------------------

def test_local_time_without_offset_uses_garmin_tz():
    saved = event_log.add_event("Coffee", at="2026-12-19T06:55", note="drip")
    assert saved["type"] == "coffee"
    assert saved["at"] == "2026-12-19T06:55-05:00"
    assert saved["note"] == "drip"
    assert saved["status"] == "done" and saved["precision"] == "exact"
    assert saved["tz"] == "America/New_York"


def test_list_uses_local_dates_and_filters_by_type():
    event_log.add_event("coffee", at="2026-12-19T06:55")
    event_log.add_event("meal", at="2026-12-19T12:30")
    # 23:30 local on the 19th is the 20th in UTC; still the 19th locally.
    event_log.add_event("alcohol", at="2026-12-19T23:30")
    event_log.add_event("coffee", at="2026-12-20T07:05")

    day = event_log.list_events_between("2026-12-19")
    assert [e["type"] for e in day] == ["coffee", "meal", "alcohol"]

    coffees = event_log.list_events_between("2026-12-19", "2026-12-20", "coffee")
    assert [e["at"] for e in coffees] == ["2026-12-19T06:55-05:00", "2026-12-20T07:05-05:00"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"event_type": ""}, "event_type is required"),
        ({"event_type": "x" * 65}, "longer than"),
        ({"event_type": "nap", "duration_minutes": -1}, "duration_minutes"),
        ({"event_type": "nap", "at": "yesterday"}, "Invalid at"),
        ({"event_type": "nap", "end": "2026-12-19T01:00", "at": "2026-12-19T02:00"},
         "before the start"),
        ({"event_type": "nap", "precision": "roughly"}, "precision must be"),
        ({"event_type": "nap", "status": "maybe"}, "status must be"),
        ({"event_type": "nap", "tz": "Mars/Base"}, "Invalid tz"),
        ({"event_type": "nap", "links": ["../x"]}, "links must be"),
        ({"event_type": "food", "details": {"grid": [[1, 2]]}}, "list inside a list"),
        ({"event_type": "food", "details": "pizza"}, "details must be an object"),
    ],
)
def test_bad_input_is_rejected(kwargs, message):
    with pytest.raises(ValueError, match=message):
        event_log.add_event(**kwargs)


def test_range_checks():
    with pytest.raises(ValueError, match="before start_date"):
        event_log.list_events_between("2026-12-19", "2026-12-18")
    with pytest.raises(ValueError, match="longer than"):
        event_log.list_events_between("2025-01-01", "2026-12-31")


def test_enabled_from_env(monkeypatch):
    monkeypatch.setenv("GARMIN_EVENT_LOG", "true")
    assert event_log.enabled_from_env() is True
    monkeypatch.setenv("GARMIN_EVENT_LOG", "maybe")
    with pytest.raises(ValueError):
        event_log.enabled_from_env()


def test_v1_records_are_still_read(_store):
    start = datetime.datetime(2026, 12, 19, 6, 55, tzinfo=ET)
    _store.put("events", "0123456789abcdef", {
        "id": "0123456789abcdef", "type": "coffee", "note": "",
        "at_local": "2026-12-19T06:55-05:00", "at_utc": "2026-12-19T11:55:00+00:00",
        "at_epoch_ms": int(start.timestamp() * 1000),
        "duration_minutes": 10.0, "created_utc": "2026-12-19T11:56:00+00:00",
    })
    [event] = event_log.list_events_between("2026-12-19")
    assert event["id"] == "0123456789abcdef"
    assert event["end"] == "2026-12-19T07:05-05:00"
    assert event["status"] == "done"
    assert event["updated"] == "2026-12-19T11:56:00+00:00"
    updated = event_log.update_event(event["id"], event["updated"], note="drip")
    assert updated["note"] == "drip" and updated["edits"] == 1


# --- v2 -------------------------------------------------------------------------

def test_client_key_makes_a_retry_return_the_same_event():
    first = event_log.save_event("food", at="2026-12-19T12:30", client_key="lunch-1219")
    again = event_log.save_event("food", at="2026-12-19T12:30", client_key="lunch-1219")
    assert again["duplicate"] is True
    assert again["saved"]["id"] == first["saved"]["id"]
    assert len(event_log.list_events_between("2026-12-19")) == 1


def test_same_kind_within_ten_minutes_warns():
    event_log.save_event("caffeine", at="2026-12-19T06:55")
    assert event_log.save_event("caffeine", at="2026-12-19T07:02")["warnings"]
    assert not event_log.save_event("caffeine", at="2026-12-19T09:00")["warnings"]


def test_span_counts_on_every_day_it_touches_and_standard_drinks_are_computed():
    saved = event_log.add_event(
        "alcohol", at="2026-12-19T22:00", end="2026-12-20T01:00",
        details={"count": 2, "size_oz": 12, "abv_percent": 5},
    )
    assert saved["details"]["standard_drinks"] == 2.0
    assert saved["duration_minutes"] == 180.0
    assert [e["id"] for e in event_log.list_events_between("2026-12-20")] == [saved["id"]]
    assert event_log.list_events_between("2026-12-21") == []


def test_symptom_episode_stays_open_until_closed():
    episode = event_log.add_event(
        "symptom", at="2026-12-10T08:00",
        details={"symptoms": ["fever", "fatigue"], "severity_0_to_10": 6},
    )
    assert episode["status"] == "open"
    assert [e["id"] for e in event_log.list_events_between("2026-12-15")] == [episode["id"]]
    assert [e["id"] for e in event_log.list_open()] == [episode["id"]]

    with pytest.raises(ValueError, match="changed since you read it"):
        event_log.update_event(episode["id"], "2000-01-01T00:00:00+00:00", status="done")

    closed = event_log.update_event(
        episode["id"], episode["updated"], end="2026-12-12T18:00", status="done",
        details={"severity_0_to_10": None, "resolved": True},
    )
    assert closed["status"] == "done" and closed["end"] == "2026-12-12T18:00-05:00"
    assert closed["details"] == {"symptoms": ["fever", "fatigue"], "resolved": True}
    assert closed["edits"] == 1
    assert event_log.list_events_between("2026-12-15") == []
    assert event_log.list_open() == []


def test_long_spans_are_found_beyond_the_lookback():
    trip = event_log.add_event("environment", at="2026-11-01T09:00", end="2026-11-30T09:00",
                               details={"what": "altitude"})
    assert [e["id"] for e in event_log.list_events_between("2026-11-25")] == [trip["id"]]


def test_open_travel_event_sets_the_zone_for_later_entries():
    event_log.add_event("environment", at="2026-12-19T08:00",
                        details={"what": "travel", "tz": "Europe/Rome"})
    dinner = event_log.add_event("food", at="2026-12-20T20:00")
    assert dinner["tz"] == "Europe/Rome"
    assert dinner["at"] == "2026-12-20T20:00+01:00"
    explicit = event_log.add_event("food", at="2026-12-20T20:00", tz="America/New_York")
    assert explicit["at"] == "2026-12-20T20:00-05:00"


def test_clock_change_times_are_refused():
    with pytest.raises(ValueError, match="doesn't exist"):
        event_log.add_event("sleep", at="2026-03-08T02:30")
    with pytest.raises(ValueError, match="happens twice"):
        event_log.add_event("sleep", at="2026-11-01T01:30")
    first = event_log.add_event("sleep", at="2026-11-01T01:30-04:00")
    second = event_log.add_event("sleep", at="2026-11-01T01:30-05:00")
    assert first["at"] == "2026-11-01T01:30-04:00"
    assert second["at"] == "2026-11-01T01:30-05:00"


def test_date_only_is_saved_with_day_precision():
    saved = event_log.add_event("vaccine", at="2026-12-18")
    assert saved["precision"] == "day"
    assert saved["at"] == "2026-12-18T00:00-05:00"


def test_lab_draw_waits_for_results_then_closes():
    draw = event_log.add_event("lab_draw", at="2026-12-19T08:15",
                               details={"fasting_hours": 12, "panels": ["lipid"]})
    assert draw["status"] == "pending"
    assert [e["id"] for e in event_log.list_open()] == [draw["id"]]

    ldl = event_log.save_measurement(
        "ldl_cholesterol", "97", at="2026-12-19T08:15", unit="mg/dL", event_id=draw["id"],
        name_as_printed="LDL-Cholesterol", ref_high=100, report_date="2026-12-22",
        client_key="ldl-1219",
    )["saved"]
    again = event_log.save_measurement(
        "ldl_cholesterol", "97", at="2026-12-19T08:15", event_id=draw["id"],
        client_key="ldl-1219",
    )
    assert again["duplicate"] is True and again["saved"]["id"] == ldl["id"]
    crp = event_log.save_measurement(
        "crp", "<0.5", at="2026-12-19T08:15", unit="mg/L", event_id=draw["id"],
    )["saved"]
    assert crp["comparator"] == "<" and crp["value"] == 0.5 and crp["value_text"] == "<0.5"

    results = event_log.list_measurements_between(event_id=draw["id"])
    assert {m["id"] for m in results} == {ldl["id"], crp["id"]}

    done = event_log.update_event(draw["id"], draw["updated"], status="done", details={
        "report_drive_file_id": "1AbCdEfG", "report_drive_file_name": "labs-2026-12-19.pdf"})
    assert done["status"] == "done"
    assert event_log.list_open() == []


def test_measurement_checks():
    with pytest.raises(ValueError, match="No event"):
        event_log.save_measurement("temperature", "101.2", event_id="0123456789abcdef")
    with pytest.raises(ValueError, match="metric must be"):
        event_log.save_measurement("temp!", "101")
    with pytest.raises(ValueError, match="value_text is required"):
        event_log.save_measurement("temperature", " ")
    assert event_log.save_measurement("glucose", "950", ref_low=70, ref_high=99)["warnings"]
    day = event_log.save_measurement("alcohol_free_day", "1", at="2026-12-18")["saved"]
    assert day["precision"] == "day" and day["value"] == 1.0
    assert [m["metric"] for m in event_log.list_measurements_between("2026-12-18")] == [
        "alcohol_free_day"]
    with pytest.raises(ValueError, match="Give start_date"):
        event_log.list_measurements_between()


def test_commas_are_thousands_separators_never_decimals():
    assert event_log._parse_number("12,500") == (None, 12500.0)
    assert event_log._parse_number("1,234.5") == (None, 1234.5)
    assert event_log._parse_number(">=1,000") == (">=", 1000.0)
    assert event_log._parse_number("4,5") == (None, None)  # ambiguous: left unset
    saved = event_log.save_measurement("platelets", "250,000", unit="/uL")["saved"]
    assert saved["value"] == 250000.0 and saved["value_text"] == "250,000"


def test_a_span_ending_at_midnight_stays_on_its_own_day():
    nap = event_log.add_event("nap", at="2026-12-19T23:00", end="2026-12-20T00:00")
    assert [e["id"] for e in event_log.list_events_between("2026-12-19")] == [nap["id"]]
    assert event_log.list_events_between("2026-12-20") == []


def test_an_end_time_closes_an_open_episode():
    episode = event_log.add_event("injury", at="2026-12-15T10:00", details={"where": "knee"})
    closed = event_log.update_event(episode["id"], episode["updated"], end="2026-12-18T10:00")
    assert closed["status"] == "done"
    assert event_log.list_open() == []


def test_edit_history_stays_under_the_document_limit(monkeypatch):
    monkeypatch.setattr(event_log, "_MAX_HISTORY_CHARS", 30_000)
    event = event_log.add_event("food", at="2026-12-19T12:00")
    for i in range(10):
        event = event_log.update_event(event["id"], event["updated"],
                                       details={"blob": f"{i}" + "x" * 9_000})
    assert event["edits"] < 10
    doc = event_log.store.get("events", event["id"])
    assert len(json.dumps(doc["history"])) <= 30_000


# --- privacy ---------------------------------------------------------------------

def test_health_text_never_reaches_logs_output_or_errors(caplog, capsys):
    planted = "PLANTED-zx81-private-note"
    caplog.set_level(logging.DEBUG)
    event_log.quiet_protocol_logs()
    app, call = _tools()
    saved = call("log_event", {"event_type": "symptom", "at": "2026-12-19T07:00",
                               "note": planted, "details": {"x": planted}})["saved"]
    call("list_events", {"start_date": "2026-12-19"})
    call("update_event", {"event_id": saved["id"], "expected_updated": saved["updated"],
                          "note": planted + "2"})
    call("log_measurement", {"metric": "temperature", "value_text": "101.2",
                             "note": planted, "event_id": saved["id"]})
    errors = [
        call("log_event", {"event_type": "nap", "at": planted}),
        call("log_measurement", {"metric": "temperature", "value_text": "1", "at": planted}),
        call("delete_event", {"event_id": planted}),
        call("update_event", {"event_id": planted, "expected_updated": "x"}),
    ]
    assert all("error" in e and planted not in e["error"] for e in errors)
    out = capsys.readouterr()
    assert planted not in out.out and planted not in out.err
    assert planted not in caplog.text


def test_no_record_carries_the_auto_delete_field(_store):
    event_log.add_event("food", at="2026-12-19T12:00", details={"items": [{"name": "soup"}]})
    event_log.save_measurement("temperature", "99.1")
    for collection in ("events", "measurements"):
        for doc in _store._data.get(collection, {}).values():
            assert "delete_after" not in doc


def test_setup_puts_auto_delete_only_on_sign_in_collections():
    setup = Path(__file__).parents[2] / "deploy" / "cloudrun" / "setup.sh"
    ttl = [line for line in setup.read_text().splitlines() if "--collection-group" in line]
    assert ttl and all("garmin_mcp_oauth_" in line for line in ttl)


def test_quiet_protocol_logs_keeps_request_logging_off():
    logger = logging.getLogger("mcp.server.lowlevel.server")
    old = logger.level
    try:
        logger.setLevel(logging.DEBUG)
        event_log.quiet_protocol_logs()
        assert not logger.isEnabledFor(logging.DEBUG)
    finally:
        logger.setLevel(old)


# --- tools ----------------------------------------------------------------------

def test_tools_round_trip_and_carry_annotations():
    app, call = _tools()
    tools = {t.name: t for t in asyncio.run(app.list_tools())}
    assert set(tools) == {
        "event_kinds", "log_event", "update_event", "list_events", "list_open_events",
        "delete_event", "log_measurement", "list_measurements", "delete_measurement",
    }
    assert tools["list_events"].annotations.readOnlyHint is True
    assert tools["delete_event"].annotations.destructiveHint is True
    assert tools["delete_measurement"].annotations.destructiveHint is True

    guide = call("event_kinds", {})
    assert "symptom" in guide["kinds"] and guide["kept_in_garmin_not_this_log"]

    saved = call("log_event", {"event_type": "coffee", "at": "2026-12-19T06:55"})["saved"]
    listed = call("list_events", {"start_date": "2026-12-19"})
    assert listed["count"] == 1 and listed["events"][0]["id"] == saved["id"]
    assert call("list_open_events", {})["count"] == 0
    m = call("log_measurement", {"metric": "temperature", "value_text": "100.4",
                                 "unit": "F", "at": "2026-12-19T07:00"})["saved"]
    assert call("list_measurements", {"start_date": "2026-12-19"})["count"] == 1
    assert call("delete_measurement", {"measurement_id": m["id"]})["deleted"] is True
    assert call("delete_event", {"event_id": saved["id"]})["deleted"] is True
    assert call("list_events", {"start_date": "2026-12-19"})["count"] == 0
    assert "error" in call("log_event", {"event_type": ""})
    assert "error" in call("delete_event", {"event_id": "../x"})
