"""Personal event log (GARMIN_EVENT_LOG) backed by the memory store."""

import asyncio
import json

import pytest
from mcp.server.fastmcp import FastMCP

import garmin_mcp
from garmin_mcp import event_log
from garmin_mcp.kvstore import MemoryStore


@pytest.fixture(autouse=True)
def _store(monkeypatch):
    monkeypatch.setenv("GARMIN_TZ", "America/New_York")
    event_log.configure(MemoryStore())
    yield
    event_log.configure(None)


def test_local_time_without_offset_uses_garmin_tz():
    saved = event_log.add_event("Coffee", at="2026-12-19T06:55", note="drip")
    assert saved["type"] == "coffee"
    assert saved["at"] == "2026-12-19T06:55-05:00"
    assert saved["note"] == "drip"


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
        ({"event_type": "nap", "at": "yesterday"}, "Invalid date/time"),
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


def test_tools_round_trip_and_carry_annotations():
    app = FastMCP("events")
    proxy = garmin_mcp._ToolFilter(app, set(), set())
    event_log.register_tools(proxy)
    assert proxy.unannotated_tool_names() == []

    tools = {t.name: t for t in asyncio.run(app.list_tools())}
    assert set(tools) == {"log_event", "list_events", "delete_event"}
    assert tools["list_events"].annotations.readOnlyHint is True
    assert tools["delete_event"].annotations.destructiveHint is True

    def call(name, args):
        result = asyncio.run(app.call_tool(name, args))
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text)

    saved = call("log_event", {"event_type": "coffee", "at": "2026-12-19T06:55"})["saved"]
    listed = call("list_events", {"start_date": "2026-12-19"})
    assert listed["count"] == 1 and listed["events"][0]["id"] == saved["id"]
    assert call("delete_event", {"event_id": saved["id"]})["deleted"] is True
    assert call("list_events", {"start_date": "2026-12-19"})["count"] == 0
    assert "error" in call("log_event", {"event_type": ""})
    assert "error" in call("delete_event", {"event_id": "../x"})
