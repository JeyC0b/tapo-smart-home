"""/api/hubs, /api/poll, /api/discover, /api/devices/import."""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter
from kasa.exceptions import AuthenticationError
from starlette.requests import Request

from ... import db, device_refs, poller
from ...errors import describe, fail, invalid
from ...kasa_service import service
from ...logger import log
from ...scheduler import scheduler
from ...settings import get_default_credentials
from ...util import clamp, to_number
from ..common import AppJSON, ok, path_id, read_obj, text_or_none

router = APIRouter()

NAME_LEN, IP_LEN, USER_LEN, PASSWORD_LEN = 64, 64, 128, 255


async def _cannot_connect(ip: str, e: Exception) -> NoReturn:
    """The raw python-kasa message goes to the log only."""
    await log("warn", "api", f"cannot connect to {ip}", {"err": describe(e)})
    if isinstance(e, AuthenticationError):
        fail(400, "hub_auth_failed", "The device refused the Tapo e-mail or password.")
    fail(400, "hub_unreachable", "Could not connect to the device. Check the IP address and credentials.")


async def _read_device(ip: str, username: str, password: str) -> list[dict[str, Any]]:
    try:
        return await service.status(ip, username, password)
    except Exception as e:  # noqa: BLE001
        await _cannot_connect(ip, e)


async def _hub(hub_id: int) -> dict[str, Any]:
    hub = await db.q1("SELECT * FROM app_hubs WHERE id = %s", (hub_id,))
    if not hub:
        fail(404, "not_found", "Connection not found.")
    return hub


@router.get("/api/hubs")
async def hubs_list():
    return AppJSON(await db.q("SELECT id, name, ip, username, enabled, kind FROM app_hubs ORDER BY name, id"))


@router.patch("/api/hubs/{hub_id}")
async def hubs_update(hub_id: str, request: Request):
    """name, ip, username, password, enabled, poll_interval_seconds. A new address or login is tried first."""
    hid = path_id(hub_id)
    b = await read_obj(request)
    hub = await _hub(hid)
    values: dict[str, Any] = {}
    for k, limit in (("name", NAME_LEN), ("ip", IP_LEN), ("username", USER_LEN), ("password", PASSWORD_LEN)):
        if k in b:
            v = text_or_none(b[k], limit) if k != "password" else (str(b[k] or "")[:limit] or None)
            if v is None and k == "password":
                continue  # an empty password field means "keep it"
            if v is None:
                invalid(k)
            if v != hub[k]:
                values[k] = v
    if "enabled" in b:
        values["enabled"] = 1 if b["enabled"] else 0
    if "poll_interval_seconds" in b:
        n = to_number(b["poll_interval_seconds"])
        values["poll_interval_seconds"] = None if n is None else int(clamp(n, 30, 86_400) + 0.5)
    if not values:
        return ok()

    connection = {k: values.get(k, hub[k]) for k in ("ip", "username", "password")}
    if any(k in values for k in connection):
        if "ip" in values and await db.q1("SELECT id FROM app_hubs WHERE ip = %s AND id <> %s", (values["ip"], hid)):
            fail(409, "hub_ip_taken", "Another connection already uses this IP address.")
        await _read_device(**connection)
        await service.forget(hub["ip"])

    await db.execute(f"UPDATE app_hubs SET {', '.join(f'{k} = %s' for k in values)} WHERE id = %s", (*values.values(), hid))
    poller.forget_hub(hid)
    if values.get("enabled") == 0:
        # Nobody reads these devices any more: rules must not decide on their last values.
        await service.forget(hub["ip"])
        await db.execute("UPDATE app_devices SET online = 0 WHERE hub_id = %s", (hid,))
    elif values.get("enabled", hub["enabled"]) and values.keys() & {"enabled", "ip", "username", "password"}:
        await poller.poll_one(hid)
    return ok()


@router.post("/api/hubs/{hub_id}/test")
async def hubs_test(hub_id: str):
    """Read the hub with the login stored for it and, when it is enabled, store the result."""
    hub = await _hub(path_id(hub_id))
    snaps = await _read_device(hub["ip"], hub["username"], hub["password"])
    if hub["enabled"]:
        await poller.poll_one(hub["id"])
    return ok({"ok": True, "devices": len(snaps)})


async def _hub_devices(hub_id: int) -> list[int]:
    return [d["id"] for d in await db.q("SELECT id FROM app_devices WHERE hub_id = %s", (hub_id,))]


@router.get("/api/hubs/{hub_id}/usage")
async def hubs_usage(hub_id: str):
    """Rules, timers and groups that use a device of the hub (shown before it is deleted)."""
    return AppJSON(await device_refs.usage(await _hub_devices(path_id(hub_id))))


@router.delete("/api/hubs/{hub_id}")
async def hubs_delete(hub_id: str):
    hub = await _hub(path_id(hub_id))
    ids = await _hub_devices(hub["id"])

    async def run(c: db.TxConn) -> dict[str, list[str]]:
        rules = await device_refs.release(c, ids)
        await c.execute("DELETE FROM app_hubs WHERE id = %s", (hub["id"],))
        return rules

    rules = await db.tx(run)
    await service.forget(hub["ip"])
    poller.forget_hub(hub["id"])
    await log("warn" if any(rules.values()) else "info", "api", f"connection {hub['name']} deleted with {len(ids)} device(s)",
              rules if any(rules.values()) else None)
    return ok({"ok": True, **rules})


@router.post("/api/poll")
async def poll_now():
    r = await poller.poll_all()
    await scheduler.request_rules_eval()
    return ok({"ok": True, **r})


async def _credentials(b: dict[str, Any], allow_hub_fallback: bool) -> tuple[str, str]:
    username, password = text_or_none(b.get("username"), USER_LEN), str(b.get("password") or "")[:PASSWORD_LEN]
    if not username or not password:
        creds = await get_default_credentials()
        if creds:
            username, password = username or creds[0], password or creds[1]
    if (not username or not password) and allow_hub_fallback:
        h = await db.q1("SELECT username, password FROM app_hubs WHERE enabled = 1 LIMIT 1")
        if h:
            username, password = h["username"], h["password"]
    if not username or not password:
        fail(400, "credentials_missing", "Tapo credentials are missing. Add them in Settings.")
    return username, password


@router.post("/api/discover")
async def discover(request: Request):
    """Network scan. Known devices are left out unless they answer from another address."""
    b = await read_obj(request)
    username, password = await _credentials(b, allow_hub_fallback=True)
    existing = await db.q(
        "SELECT d.hub_id, d.device_id, h.ip AS hub_ip FROM app_devices d LEFT JOIN app_hubs h ON h.id = d.hub_id"
    )
    known_ips = {r["hub_ip"] for r in existing if r.get("hub_ip")}
    known_ids = {r["device_id"]: r for r in existing if r.get("device_id")}
    try:
        r = await service.discover_network(username, password, exclude_ips=sorted(known_ips))
    except Exception as e:  # noqa: BLE001
        await log("error", "api", "network discover failed", {"err": describe(e)})
        fail(502, "discover_failed", "Network scan failed.")

    annotated = []
    for f in r.get("found") or []:
        e = known_ids.get(f.get("device_id")) if f.get("device_id") else None
        if e is None:
            annotated.append(f)
        elif f.get("ip") and e.get("hub_ip") != f["ip"] and not f.get("parent_device_id"):
            # Only a device with an address of its own: a sensor that moved to another hub comes with that hub.
            annotated.append({**f, "ip_change": {"old_ip": e.get("hub_ip")}})
    return AppJSON({**r, "found": annotated})


@router.post("/api/devices/import")
async def import_device(request: Request):
    """Add the device or hub at an address, or repair the connection of a known one.

    {ip, name?, username?, password?} — the connection is tried first; nothing is saved when it fails.
    * a connection with this address exists → it gets the login that has just worked;
    * the device is known under another address → its connection moves, unless another device
      uses that connection as well (addresses were swapped): then it gets its own.
    """
    b = await read_obj(request)
    ip = text_or_none(b.get("ip"), IP_LEN)
    if not ip:
        invalid("ip")
    username, password = await _credentials(b, allow_hub_fallback=False)
    snaps = await _read_device(ip, username, password)
    root = snaps[0]
    typed = text_or_none(b.get("name"), NAME_LEN)
    is_hub = "hub" in str(root.get("device_type") or "").lower()
    outcome = "added"

    row = await db.q1("SELECT id, ip FROM app_hubs WHERE ip = %s", (ip,))
    old_ip = None
    if row:
        outcome = "updated"
    else:
        row = await db.q1(
            """SELECT h.id, h.ip FROM app_devices d JOIN app_hubs h ON h.id = d.hub_id
                WHERE d.device_id = %s AND d.parent_device_id IS NULL
                  AND NOT EXISTS (SELECT 1 FROM app_devices o
                                   WHERE o.hub_id = h.id AND o.parent_device_id IS NULL AND o.id <> d.id)""",
            (root.get("device_id"),))
        if row:
            outcome, old_ip = "moved", row["ip"]
    if row:
        hub_id = row["id"]
        await db.execute("UPDATE app_hubs SET ip = %s, username = %s, password = %s, enabled = 1 WHERE id = %s",
                         (ip, username, password, hub_id))
        if typed:
            await db.execute("UPDATE app_hubs SET name = %s WHERE id = %s", (typed, hub_id))
        if old_ip:
            await service.forget(old_ip)
        poller.forget_hub(hub_id)
    else:
        name = typed or text_or_none(root.get("tapo_alias"), NAME_LEN) or f"{root.get('model') or 'Tapo'} {ip}"[:NAME_LEN]
        _, hub_id = await db.execute(
            "INSERT INTO app_hubs (name, ip, username, password, enabled, kind) VALUES (%s,%s,%s,%s,1,%s)",
            (name, ip, username, password, "hub" if is_hub else "single"),
        )
    # Store what was read right away, so the device and its children appear immediately.
    await poller.poll_one(hub_id)
    if typed and not is_hub and outcome == "added":
        await db.execute("UPDATE app_devices SET custom_name = COALESCE(custom_name, %s) WHERE device_id = %s",
                         (typed, root.get("device_id")))
    return AppJSON({"ok": True, "hub_id": hub_id, "outcome": outcome, "old_ip": old_ip, "devices": len(snaps)})
