"""Nightly Garmin copy (garmin-mcp-sync) against a fake Garmin client."""

import asyncio
import datetime
import json

import pytest
from mcp.server.fastmcp import FastMCP

import garmin_mcp
from garmin_mcp import garmin_sync
from garmin_mcp.kvstore import MemoryStore

STEPS = 43217  # an unusual number, to check it never reaches the run's output


class FakeGarmin:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    def _maybe_fail(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError("Garmin said no for /secret/url?x=1")

    def get_user_summary(self, d):
        self._maybe_fail("get_user_summary")
        return {"totalSteps": STEPS, "restingHeartRate": 52, "averageStressLevel": 31,
                "bodyBatteryHighestValue": 88, "bodyBatteryLowestValue": 20}

    def get_sleep_data(self, d):
        self._maybe_fail("get_sleep_data")
        return {"dailySleepDTO": {"sleepTimeSeconds": 25200,
                                  "sleepScores": {"overall": {"value": 81}}},
                "avgOvernightHrv": 44,
                "sleepMovement": [{"startGMT": "x", "activityLevel": 1.0}]}

    def get_hrv_data(self, d):
        self._maybe_fail("get_hrv_data")
        return {"hrvSummary": {"lastNightAvg": 45, "weeklyAvg": 47, "status": "BALANCED"}}

    def get_rhr_day(self, d):
        self._maybe_fail("get_rhr_day")
        return {"allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": 52}]}}}

    def get_stress_data(self, d):
        self._maybe_fail("get_stress_data")
        return {"stressValuesArray": [[1, 20], [2, 25]]}  # nested lists, as Garmin sends

    def get_respiration_data(self, d):
        return {"avgSleepRespirationValue": 14.0, "avgWakingRespirationValue": 15.0}

    def get_spo2_data(self, d):
        return {"averageSpO2": 96, "lowestSpO2": 91}

    def get_training_readiness(self, d):
        return [{"score": 70, "level": "MODERATE"}]

    def get_hydration_data(self, d):
        return {"valueInML": 1500}

    def get_lifestyle_logging_data(self, d):
        return {"dailyLogsReport": []}

    def get_body_battery(self, start, end):
        return [{"date": start, "charged": 60, "drained": 55,
                 "bodyBatteryValuesArray": [[1, "x", 50, 1]]}]

    def get_activities_by_date(self, start, end):
        return [{"activityId": 111, "activityName": "Walk",
                 "activityType": {"typeKey": "walking"},
                 "startTimeLocal": "2026-12-19 07:00:00", "startTimeGMT": "2026-12-19 12:00:00",
                 "beginTimestamp": 1797681600000, "duration": 1800.0, "distance": 2400.0,
                 "averageHR": 101, "manualActivity": False}]

    def get_weigh_ins(self, start, end):
        return {"dailyWeightSummaries": [{"summaryDate": start, "allWeightMetrics": [
            {"samplePk": 999, "timestampGMT": 1797681600000, "calendarDate": start,
             "weight": 81234.0, "sourceType": "MANUAL"}]}]}

    def get_blood_pressure(self, start, end):
        return {"measurementSummaries": [{"measurements": [
            {"version": 1, "systolic": 118, "diastolic": 76, "pulse": 60,
             "measurementTimestampGMT": "2026-12-19T12:30:00.0"}]}]}


@pytest.fixture(autouse=True)
def _tz(monkeypatch):
    monkeypatch.setenv("GARMIN_TZ", "America/New_York")


def _run(store, client, days=2):
    start = datetime.date(2026, 12, 18)
    return garmin_sync.run(store, client, start, start + datetime.timedelta(days=days - 1),
                           pause=0, sleep=lambda s: None)


def test_run_copies_days_items_activities_weigh_ins_and_readings():
    store = MemoryStore()
    record = _run(store, FakeGarmin())
    assert record["ok"] is True and record["errors"] == []
    assert record["counts"] == {"days": 2, "raw": 21, "activities": 1,
                                "weigh_ins": 1, "blood_pressure": 1}

    day = store.get(garmin_sync.DAYS, "2026-12-19")["summary"]
    assert day["steps"] == STEPS
    assert day["resting_hr"] == 52
    assert day["sleep_seconds"] == 25200 and day["sleep_score"] == 81
    assert day["hrv_last_night_avg"] == 45 and day["hrv_status"] == "BALANCED"
    assert day["training_readiness"] == 70
    assert day["spo2_avg"] == 96 and day["respiration_sleep_avg"] == 14.0
    assert store.get(garmin_sync.DAYS, "2026-12-18")["summary"]["body_battery_charged"] == 60

    stress = store.get(garmin_sync.RAW, "2026-12-19_stress")
    assert json.loads(stress["data_json"]) == {"stressValuesArray": [[1, 20], [2, 25]]}

    walk = store.get(garmin_sync.ACTIVITIES, "111")
    assert walk["type"] == "walking" and walk["avg_hr"] == 101
    assert store.get(garmin_sync.WEIGH_INS, "999")["weight_kg"] == 81.234
    [bp] = store._data[garmin_sync.BLOOD_PRESSURE].values()
    assert (bp["systolic"], bp["diastolic"]) == (118, 76)
    assert store._data[garmin_sync.RUNS]


def test_no_document_holds_a_list_inside_a_list():
    store = MemoryStore()
    _run(store, FakeGarmin())

    def check(value, in_list=False):
        if isinstance(value, dict):
            for inner in value.values():
                check(inner)
        elif isinstance(value, list):
            assert not in_list, "Firestore can't store a list inside a list"
            for inner in value:
                check(inner, True)

    for docs in store._data.values():
        for doc in docs.values():
            check(doc)


def test_a_failed_item_is_recorded_by_type_and_keeps_earlier_values():
    store = MemoryStore()
    _run(store, FakeGarmin(), days=1)
    record = _run(store, FakeGarmin(fail={"get_user_summary"}), days=1)
    assert record["ok"] is False
    assert record["errors"] == [{"item": "summary", "date": "2026-12-18", "error": "RuntimeError"}]
    day = store.get(garmin_sync.DAYS, "2026-12-18")
    assert day["failed_items"] == ["summary"]
    assert day["summary"]["steps"] == STEPS  # from the earlier night


def test_window_and_limits():
    start, end = garmin_sync.window(4, today=datetime.date(2026, 12, 21))
    assert (start, end) == (datetime.date(2026, 12, 18), datetime.date(2026, 12, 21))
    with pytest.raises(ValueError):
        garmin_sync.window(0)
    with pytest.raises(ValueError):
        garmin_sync.run(MemoryStore(), FakeGarmin(), datetime.date(2026, 12, 2),
                        datetime.date(2026, 12, 1))


def test_main_runs_with_the_memory_store_and_prints_no_health_values(monkeypatch, capsys):
    monkeypatch.setenv("GARMIN_MCP_STORE", "memory")
    monkeypatch.delenv("GARMIN_TOKEN_SYNC", raising=False)
    monkeypatch.setattr(garmin_mcp, "init_api", lambda email, password: FakeGarmin())
    assert garmin_sync.main(["--start", "2026-12-18", "--end", "2026-12-19", "--pause", "0"]) == 0
    err = capsys.readouterr().err
    assert "days 2" in err
    assert str(STEPS) not in err and "81234" not in err


def test_main_reports_failed_items_without_their_messages(monkeypatch, capsys):
    monkeypatch.setenv("GARMIN_MCP_STORE", "memory")
    monkeypatch.delenv("GARMIN_TOKEN_SYNC", raising=False)
    monkeypatch.setattr(garmin_mcp, "init_api",
                        lambda email, password: FakeGarmin(fail={"get_hrv_data"}))
    # A single failed item is recorded but doesn't make Cloud Run retry the job.
    assert garmin_sync.main(["--days", "1", "--pause", "0"]) == 0
    err = capsys.readouterr().err
    assert "hrv" in err and "/secret/url" not in err


def test_a_rejected_sign_in_stops_the_run():
    from garminconnect import GarminConnectAuthenticationError

    class Rejected(FakeGarmin):
        def get_user_summary(self, d):
            self.calls.append("get_user_summary")
            raise GarminConnectAuthenticationError("401")

    client = Rejected()
    record = _run(MemoryStore(), client, days=3)
    assert record["stopped"] == "GarminConnectAuthenticationError"
    assert client.calls == ["get_user_summary"]  # nothing after the rejection
    assert record["ok"] is False


def test_main_saves_refreshed_tokens_back(monkeypatch, tmp_path):
    from garmin_mcp import kvstore, token_sync

    store = MemoryStore()
    store.put(token_sync.COLLECTION, token_sync.KEY,
              {"tokens": json.dumps({"di_refresh_token": "old"}), "seed_sha": None})
    monkeypatch.setattr(kvstore, "store_from_env", lambda: store)
    monkeypatch.setenv("GARMIN_TOKEN_SYNC", "store")
    monkeypatch.delenv("GARMIN_TOKENS_SEED_FILE", raising=False)
    monkeypatch.setattr(token_sync, "start", lambda db, d: token_sync._active.update(
        store=db, dir=d, last=token_sync._read(f"{d}/{token_sync.TOKEN_FILE}"), seed_sha=None))

    def login(email, password):
        import os
        path = os.path.join(os.environ["GARMINTOKENS"], token_sync.TOKEN_FILE)
        with open(path, "w") as fh:
            fh.write(json.dumps({"di_refresh_token": "new"}))
        return FakeGarmin()

    monkeypatch.setattr(garmin_mcp, "init_api", login)
    try:
        assert garmin_sync.main(["--days", "1", "--pause", "0"]) == 0
    finally:
        token_sync._active.clear()
    saved = json.loads(store.get(token_sync.COLLECTION, token_sync.KEY)["tokens"])
    assert saved["di_refresh_token"] == "new"


def test_main_stops_when_sign_in_fails(monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_STORE", "memory")
    monkeypatch.delenv("GARMIN_TOKEN_SYNC", raising=False)
    monkeypatch.setattr(garmin_mcp, "init_api", lambda email, password: None)
    assert garmin_sync.main(["--days", "1"]) == 2


def test_read_tools_use_only_the_copy():
    store = MemoryStore()
    _run(store, FakeGarmin())
    garmin_sync.configure(store)
    try:
        app = FastMCP("copy")
        proxy = garmin_mcp._ToolFilter(app, set(), set())
        garmin_sync.register_tools(proxy)
        assert proxy.unannotated_tool_names() == []

        def call(name, args):
            result = asyncio.run(app.call_tool(name, args))
            content = result[0] if isinstance(result, tuple) else result
            return json.loads(content[0].text)

        days = call("list_garmin_days", {"start_date": "2026-12-18", "end_date": "2026-12-20"})
        assert [d["date"] for d in days["days"]] == ["2026-12-18", "2026-12-19"]
        acts = call("list_garmin_activities", {"start_date": "2026-12-19"})["activities"]
        assert acts[0]["activity_id"] == 111 and "data_json" not in acts[0]
        assert call("list_garmin_weigh_ins", {"start_date": "2026-12-19"})["weigh_ins"]
        raw = call("get_garmin_copy_raw", {"date": "2026-12-19", "item": "hrv"})
        assert raw["data"]["hrvSummary"]["weeklyAvg"] == 47
        assert "error" in call("get_garmin_copy_raw", {"date": "2026-12-19", "item": "x"})
        assert "error" in call("list_garmin_days", {"start_date": "2026-01-01",
                                                    "end_date": "2026-12-31"})
        status = call("garmin_copy_status", {})
        assert isinstance(status["runs"], list)
    finally:
        garmin_sync.configure(None)
