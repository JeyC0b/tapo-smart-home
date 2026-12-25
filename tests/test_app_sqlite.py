"""The whole app on a SQLite file: every page, and what a user does in a new installation. The devices are simulated."""

import datetime as dt
import sqlite3
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from tapo import auth, kasa_service, poller, rules, tasks, widget_cache
from tapo.web import app as webapp
from tapo.web.api import hubs_api

PAGES = ("/", "/devices", "/groups", "/rules", "/timers", "/widgets", "/logs", "/settings")
PASSWORD = "only-for-this-test"


class Devices:
    """A hub with a thermometer, and two lamps with addresses of their own."""

    def __init__(self):
        lamp = {"kind": "bulb", "device_type": "DeviceType.Bulb", "model": "L530", "state": 0, "brightness": 50,
                "capabilities": {"can_toggle": True, "brightness": True, "modules": ["Light", "Brightness"]}}
        self.at = {
            "192.0.2.10": [{"device_id": "hub", "kind": "hub", "device_type": "DeviceType.Hub", "model": "H100", "tapo_alias": "Hub",
                            "capabilities": {"modules": ["Alarm"]}},
                           {"device_id": "meter", "parent_device_id": "hub", "kind": "sensor", "device_type": "DeviceType.Sensor", "model": "T315",
                            "tapo_alias": "Teploměr", "temperature": 18.46, "humidity": 51, "battery": 90, "capabilities": {"battery": True}}],
            "192.0.2.11": [{**lamp, "device_id": "lamp-1", "tapo_alias": "Žárovka"}],
            "192.0.2.12": [{**lamp, "device_id": "lamp-2", "tapo_alias": "čelní světlo"}],
        }

    async def status(self, ip, username, password):
        if ip not in self.at:
            raise kasa_service.DeviceUnreachable(f"{ip} is not reachable")
        return [{"available": True, **d} for d in self.at[ip]]

    discover = status

    async def set_state(self, ip, username, password, device_id, on, **_):
        next(d for d in self.at[ip] if d["device_id"] == device_id)["state"] = int(on)
        return {"ok": True, "requested": int(on), "actual": int(on), "verified": True, "verify_attempts": 1, "is_momentary": False}

    async def forget(self, ip):
        pass

    async def close(self):
        pass


@pytest.fixture
def home(database, monkeypatch):
    """A signed-in browser on a new installation."""
    devices = Devices()
    for module in (poller, hubs_api):
        monkeypatch.setattr(module, "service", devices)
    monkeypatch.setattr(kasa_service, "service", devices)
    monkeypatch.setattr(webapp, "kasa", devices)

    with TestClient(webapp.app) as client:
        client.devices, client.path = devices, database.path
        assert client.get("/healthz").json()["ok"]
        for page in PAGES:
            assert client.get(page).status_code == 200, page
        assert client.post("/api/auth", json={"action": "set_initial", "password": PASSWORD}).status_code == 200
        yield client


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def rows(home, sql, *args):
    """What is really in the file, seen by another program."""
    with closing(sqlite3.connect(home.path)) as conn:
        return conn.execute(sql, args).fetchall()


def build(home):
    ok(home.patch("/api/settings", json={"default_username": "me@example.com", "default_password": "secret"}))
    for ip in home.devices.at:
        ok(home.post("/api/devices/import", json={"ip": ip}))
    return {d["tapo_alias"]: d["id"] for d in ok(home.get("/devices?_data=1"))["devices"]}


def test_a_home_is_set_up_and_works(home):
    ids = build(home)
    meter, lamp, front = ids["Teploměr"], ids["Žárovka"], ids["čelní světlo"]
    assert rows(home, "SELECT temperature FROM app_devices WHERE id = ?", meter) == [(18.46,)]

    group = ok(home.post("/api/groups", json={"name": "Světla", "device_ids": [front, lamp]}))["id"]
    rule = ok(home.post("/api/rules", json={
        "name": "Zima", "trigger_type": "sensor", "start_time": "00:00", "end_time": "23:59",
        "conditions": [{"device_id": meter, "metric": "temperature", "operator": "lt", "threshold": 20.123456}],
        "actions": [{"kind": "on_for", "target_device_id": lamp, "duration_seconds": 600}]}))["id"]
    tomorrow = (dt.datetime.now() + dt.timedelta(days=1)).replace(hour=18, minute=30, second=0, microsecond=0)
    timer = ok(home.post("/api/timers", json={"device_ids": [front], "action": "on_for", "duration_minutes": 20, "repeat_kind": "daily",
                                              "run_at": tomorrow.isoformat()}))["id"]
    ok(home.post("/api/dependencies", json={"source_device_id": lamp, "source_state": 1, "target_device_id": front, "required_state": 0}))
    chart = ok(home.post("/api/widgets", json={"kind": "chart", "title": "Teplota", "on_home": True, "config": {
        "range": "24h", "series": [{"source": "device", "device_id": meter, "metric": "temperature"}]}}))["id"]
    ok(home.patch(f"/api/devices/{lamp}", json={"room": "Kuchyň", "custom_name": "Lampa"}))

    # Everything is in the file, in the form in which it is compared: whole seconds, numbers as numbers.
    assert rows(home, "SELECT threshold FROM app_rule_conditions") == [(20.1235,)]
    assert rows(home, "SELECT run_at, typeof(days_mask) FROM app_scheduled_tasks WHERE id = ?", timer) == [(str(tomorrow), "integer")]

    # The app reads the devices, carries out the rule and what follows from it.
    ok(home.post("/api/poll"))
    home.portal.call(rules.evaluate_rules)
    home.portal.call(tasks.run_due_scheduled_tasks, True)
    assert home.devices.at["192.0.2.11"][0]["state"] == 1
    back, = rows(home, "SELECT action, status, base_state, rule_id FROM app_scheduled_tasks WHERE is_revert = 1")
    assert back == ("off", "pending", 0, rule)
    points = ok(home.get(f"/api/widgets/{chart}/history?range=6h"))["series"][0]["points"]
    assert len(points) >= 1 and all(p[1] == 18.46 for p in points)

    ok(home.post(f"/api/groups/{group}/toggle", json={"on": False}))
    ok(home.post(f"/api/devices/{front}/countdown", json={"seconds": 600, "action": "on"}))
    assert ok(home.post(f"/api/timers/{timer}/skip"))["run_at"][:10] == str(tomorrow.date() + dt.timedelta(days=1))
    data = {page: ok(home.get(f"{page}?_data=1")) for page in PAGES}
    for page in PAGES:
        assert home.get(page).status_code == 200, page
    assert {d["id"] for d in data["/"]["devices"]} >= {lamp, front} and data["/groups"]["groups"][0]["counts"]["total"] == 2
    assert next(d for d in data["/"]["devices"] if d["id"] == front)["countdowns"][0]["action"] == "on"
    assert data["/rules"]["rules"][0]["start_time"] == "00:00:00" and len(data["/timers"]["timers"]) >= 2

    # Deleting a device takes along what belongs to it, and leaves a rule that cannot work without it switched off.
    assert ok(home.delete(f"/api/devices/{meter}"))["disabled_rules"] == ["Zima"]
    assert rows(home, "SELECT COUNT(*) FROM app_readings WHERE device_id = ?", meter) == [(0,)]
    hub = rows(home, "SELECT id FROM app_hubs WHERE ip = '192.0.2.11'")[0][0]
    ok(home.delete(f"/api/hubs/{hub}"))
    assert rows(home, "SELECT COUNT(*) FROM app_dependencies") == rows(home, "SELECT COUNT(*) FROM app_rules") == [(0,)]


@pytest.mark.parametrize("nonsense", [[], {}, ["7d"], 5, "7 days"])
def test_nonsense_in_a_chart_is_ignored(home, nonsense):
    lamp = build(home)["Žárovka"]
    good = {"source": "device", "device_id": lamp, "metric": "state"}
    answer = ok(home.post("/api/history/query", json={"range": nonsense, "series": [good, {**good, "source": nonsense}, {**good, "metric": nonsense}, nonsense]}))
    assert answer["range"] == "24h" and [s["metric"] for s in answer["series"]] == ["state", "temperature"]
    ok(home.post("/api/widgets", json={"kind": "chart", "config": {"range": nonsense, "series": nonsense}}))


def test_a_duration_that_a_step_does_not_need_is_not_checked_but_harmless(home):
    ids = build(home)
    steps = [{"kind": kind, "target_device_id": ids["Žárovka"], "duration_seconds": seconds}
             for kind, seconds in (("on", 1e300), ("off", -5), ("toggle", "x"), ("on", 90), ("on_for", 90.4))]
    ok(home.post("/api/rules", json={"name": "r", "actions": steps, "conditions": [
        {"device_id": ids["Teploměr"], "metric": "temperature", "operator": "lt", "threshold": 5}]}))
    assert rows(home, "SELECT duration_seconds FROM app_rule_actions ORDER BY position") == [(None,), (None,), (None,), (90,), (90,)]


def test_monitoring_notices_that_the_file_is_broken(home):
    """A dying memory card. The connections that are open could still answer from memory."""
    assert home.get("/healthz").status_code == 200
    for file in (home.path, f"{home.path}-wal"):
        with open(file, "r+b") as f:
            size = f.seek(0, 2)
            f.seek(0)
            f.write(b"\xa5" * size)
    r = home.get("/healthz")
    assert r.status_code == 503 and r.json()["ok"] is False


def test_devices_that_cannot_exist_are_left_out_of_a_group(home):
    lamp = build(home)["Žárovka"]
    group = ok(home.post("/api/groups", json={"name": "x", "device_ids": [1e300, 2**70, -5, "x", None, lamp, 2**31, lamp, [lamp], 99999]}))["id"]
    assert rows(home, "SELECT device_id FROM app_device_group_members WHERE group_id = ?", group) == [(lamp,)]


def test_logs_are_found_without_accents(home):
    build(home)
    ok(home.post("/api/groups", json={"name": "Čerpadla"}))
    with closing(sqlite3.connect(home.path)) as other:  # another program may write as well
        other.executemany("INSERT INTO app_logs (level, source, message, meta) VALUES (?, 'test', ?, ?)",
                          [("warn", "Čerpadlo neodpovídá", None), ("info", "100 % hotovo", '{"device": "Žárovka"}'), ("info", "a_b", None)])
        other.commit()

    def found(q):
        return sorted(r["message"] for r in ok(home.get("/logs", params={"_data": 1, "q": q, "source": "test"}))["logs"])

    assert found("cerpadlo") == ["Čerpadlo neodpovídá"] and found("ZAROVKA") == ["100 % hotovo"]
    assert found("%") == ["100 % hotovo"] and found("_") == ["a_b"] and found("!") == []


def test_the_password_protects_a_new_installation(home):
    assert home.get("/api/auth").json()["is_admin"]
    home.cookies.clear()
    assert home.post("/api/groups", json={"name": "x"}).status_code == 401
    assert home.post("/api/auth", json={"password": PASSWORD + "x"}).status_code == 401
    ok(home.post("/api/auth", json={"password": PASSWORD}))
    ok(home.post("/api/groups", json={"name": "x"}))
    assert rows(home, "SELECT COUNT(*) FROM app_admin_sessions") == [(2,)]
    home.portal.call(auth.clear_admin_password)
    home.cookies.clear()
    ok(home.post("/api/groups", json={"name": "y"}))


def test_half_an_emoji_is_no_text(home):
    """A name that was cut in the middle of a character: no database can store that."""
    r = home.post("/api/groups", content=b'{"name": "Lamp \\ud83d", "room": "\\ud83d\\udd25", "config": {"a": "\\udd25"}}')
    assert rows(home, "SELECT name, room, config FROM app_device_groups WHERE id = ?", ok(r)["id"]) == [("Lamp", "🔥", '{"a":""}')]


def test_values_of_a_web_source_are_kept_for_charts(home, monkeypatch):
    from tapo import net_guard

    async def answer(*_, **__):
        return net_guard.FetchResult(status=200, reason="", content_type="application/json", body=b'{"t": -3.5}', charset="utf-8")

    monkeypatch.setattr(widget_cache, "safe_fetch", answer)
    widget = ok(home.post("/api/widgets", json={"kind": "http", "title": "Venku", "config": {"url": "https://example.com/", "json_path": "t"}}))["id"]
    assert ok(home.get(f"/api/widgets/{widget}/value?force=1"))["value"] == -3.5
    assert rows(home, "SELECT series_key, value FROM app_history") == [(f"widget:{widget}", -3.5)]
    ok(home.delete(f"/api/widgets/{widget}"))
    assert rows(home, "SELECT COUNT(*) FROM app_history") == [(0,)]
