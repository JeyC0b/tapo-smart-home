"""What a guest may do: decided for every request by AccessMiddleware."""

import asyncio
import json

import pytest

from tapo import auth
from tapo.web import app as webapp
from tapo.web import pages


@pytest.fixture
def as_guest(monkeypatch):
    async def yes(*_):
        return True

    async def no(*_):
        return False

    async def device(_sql, args):
        return {"guest_control": 0 if args[0] == 13 else 1}

    monkeypatch.setattr(auth, "is_admin_password_set", yes)
    monkeypatch.setattr(auth, "is_valid_session", no)
    monkeypatch.setattr(webapp.db, "q1", device)
    monkeypatch.setattr(webapp, "get_setting", lambda *_: yes())


def status(method: str, path: str, **headers: str) -> int:
    """200 = let through."""
    scope = {"type": "http", "method": method, "path": path, "query_string": b"",
             "headers": [(b"host", b"tapo.test"), *((k.encode(), v.encode()) for k, v in headers.items())]}
    response = asyncio.run(webapp.AccessMiddleware(None)._check(scope))
    return 200 if response is None else response.status_code


@pytest.mark.parametrize("method,path,expected", [
    ("GET", "/", 200),
    ("GET", "/settings", 303),
    ("GET", "/api/hubs", 401),
    ("GET", "/api/rules", 401),
    ("GET", "/api/widgets", 401),
    ("GET", "/api/widgets/5/value", 200),
    ("GET", "/api/devices/5/usage", 401),       # names of rules and groups
    ("POST", "/api/devices/5/state", 200),      # … but commands go through
    ("POST", "/api/devices/5/countdown", 200),
    ("DELETE", "/api/devices/5/countdown", 200),
    ("POST", "/api/devices/13/state", 403),     # locked by the administrator
    ("DELETE", "/api/devices/13/countdown", 403),
    ("PATCH", "/api/devices/5", 401),
    ("DELETE", "/api/devices/5", 401),
    ("POST", "/api/devices/import", 401),
    ("POST", "/api/groups/2/toggle", 200),
    ("POST", "/api/groups", 401),
    ("PATCH", "/api/settings", 401),
    ("POST", "/api/poll", 401),
])
def test_guest(as_guest, method, path, expected):
    assert status(method, path) == expected


def test_a_command_from_another_site_is_refused(as_guest):
    assert status("POST", "/api/devices/5/state", origin="https://evil.test") == 403
    assert status("POST", "/api/devices/5/state", origin="https://tapo.test") == 200


def device_row(i, **kw):
    return {"id": i, "kind": "bulb", "custom_name": f"Lamp {i}", "tapo_alias": None, "model": "L530", "capabilities": "{}",
            "state": 0, "online": 1, "guest_control": 1, "excluded": 0, "on_home": 1, **kw}


def home(monkeypatch, admin):
    rows = {
        "FROM app_devices": [device_row(1), device_row(2, on_home=0), device_row(3, excluded=1),
                             device_row(4, excluded=1, on_home=1)],
        "FROM app_widgets": [
            {"id": 7, "kind": "http", "title": "Outside", "on_home": 1, "enabled": 1, "cached_value": "5.4", "cached_at": None,
             "cache_error": None, "config": json.dumps({"url": "https://api.test/?key=SECRET", "json_path": "a.b", "suffix": " °C"})},
            {"id": 8, "kind": "group", "title": "G", "on_home": 1, "enabled": 1, "cached_value": None, "cached_at": None,
             "cache_error": None, "config": '{"group_id": 9}'},
            {"id": 9, "kind": "label", "title": "L", "on_home": 1, "enabled": 1, "cached_value": None, "cached_at": None,
             "cache_error": None, "config": '{"url": "https://api.test/?key=SECRET", "items": []}'}],
        "FROM app_device_groups": [{"id": 9, "name": "G", "icon": None, "room": None, "enabled": 1, "config": None}],
        "FROM app_scheduled_tasks": [],
    }

    async def q(sql, *_):
        return [dict(r) for r in next(v for k, v in rows.items() if k in sql)]

    async def members():
        return {9: [{**device_row(i), "device_id": i} for i in (1, 4)]}

    monkeypatch.setattr(pages.db, "q", q)
    monkeypatch.setattr(pages, "load_members", members)
    monkeypatch.setattr(pages, "is_admin", lambda _: admin)
    return asyncio.run(pages.home_data(None))


def test_guest_page_has_no_source_of_any_widget(monkeypatch):
    text = json.dumps(home(monkeypatch, admin=False), default=str)
    assert "SECRET" not in text and "json_path" not in text
    assert "°C" in json.loads(text)["widgets"][0]["config"]["suffix"]


def test_hidden_devices_have_no_tile_but_stay_in_their_groups(monkeypatch):
    for admin, expected in ((False, {1, 4}), (True, {1, 2, 4})):
        d = home(monkeypatch, admin)
        by_id = {x["id"]: x for x in d["devices"]}
        assert by_id.keys() == expected
        assert by_id[4]["on_home"] == 0 and by_id[4]["excluded"]
        assert d["groups"][0]["members"] == [1, 4]
