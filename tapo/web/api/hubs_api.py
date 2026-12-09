"""/api/hubs, /api/poll, /api/discover, /api/devices/import."""

from __future__ import annotations

from fastapi import APIRouter
from starlette.requests import Request

from ... import db, poller
from ...errors import bad_request, fail
from ...kasa_service import service
from ...logger import log
from ...scheduler import scheduler
from ...settings import get_default_credentials
from ..common import AppJSON, ok, path_id, read_obj

router = APIRouter()


@router.get("/api/hubs")
async def hubs_list():
    return AppJSON(await db.q("SELECT id, name, ip, username, enabled, kind FROM app_hubs ORDER BY name"))


@router.post("/api/hubs")
async def hubs_create(request: Request):
    b = await read_obj(request)
    if not (b.get("name") and b.get("ip") and b.get("username") and b.get("password")):
        fail(400, "invalid_input", "name, ip, username and password are required.")
    kind = "hub" if b.get("kind") == "hub" else "single"
    ip, user, password = str(b["ip"]).strip(), str(b["username"]), str(b["password"])
    # Verify the connection first. The raw python-kasa message goes to the log only.
    try:
        await service.discover(ip, user, password)
    except Exception as e:  # noqa: BLE001
        await log("warn", "api", f"hub add: cannot reach {ip}", {"err": str(e) or type(e).__name__})
        fail(400, "hub_unreachable", "Could not connect to the device. Check the IP address and credentials.")
    _, hub_id = await db.execute(
        "INSERT INTO app_hubs (name, ip, username, password, enabled, kind) VALUES (%s,%s,%s,%s,1,%s)",
        (str(b["name"])[:128], ip, user, password, kind),
    )
    return AppJSON({"id": hub_id, "kind": kind})


@router.patch("/api/hubs/{hub_id}")
async def hubs_update(hub_id: str, request: Request):
    hid = path_id(hub_id)
    b = await read_obj(request)
    fields, vals = [], []
    for k in ("name", "ip", "username", "password", "enabled", "poll_interval_seconds"):
        if k in b:
            v = b[k]
            if k == "enabled":
                v = 1 if v else 0
            elif k == "poll_interval_seconds":
                v = None if v in (None, "") else v
            fields.append(f"{k} = %s")
            vals.append(v)
    if not fields:
        bad_request("no fields")
    old = await db.q1("SELECT ip FROM app_hubs WHERE id = %s", (hid,))
    vals.append(hid)
    await db.execute(f"UPDATE app_hubs SET {', '.join(fields)} WHERE id = %s", vals)
    if old and any(k in b for k in ("ip", "username", "password", "enabled")):
        await service.forget(old["ip"])  # reconnect with the new settings
        poller.forget_hub(hid)
    return ok()


@router.delete("/api/hubs/{hub_id}")
async def hubs_delete(hub_id: str):
    hid = path_id(hub_id)
    old = await db.q1("SELECT ip FROM app_hubs WHERE id = %s", (hid,))
    await db.execute("DELETE FROM app_hubs WHERE id = %s", (hid,))
    if old:
        await service.forget(old["ip"])
    poller.forget_hub(hid)
    return ok()


@router.post("/api/poll")
async def poll_now():
    await poller.poll_all()
    await scheduler.request_rules_eval()
    return ok()


async def _credentials(b: dict, allow_hub_fallback: bool) -> tuple[str, str]:
    username, password = b.get("username"), b.get("password")
    if not username or not password:
        creds = await get_default_credentials()
        if creds:
            username, password = creds
    if (not username or not password) and allow_hub_fallback:
        h = await db.q1("SELECT username, password FROM app_hubs WHERE enabled = 1 LIMIT 1")
        if h:
            username, password = h["username"], h["password"]
    if not username or not password:
        fail(400, "credentials_missing", "Tapo credentials are missing. Add them in Settings or create a hub.")
    return str(username), str(password)


@router.post("/api/discover")
async def discover(request: Request):
    b = await read_obj(request)
    username, password = await _credentials(b, allow_hub_fallback=True)

    existing = await db.q(
        "SELECT d.hub_id, d.device_id, h.ip AS hub_ip FROM app_devices d LEFT JOIN app_hubs h ON h.id = d.hub_id"
    )
    known_ips = {r["hub_ip"] for r in existing if r.get("hub_ip")}
    known_ids = {r["device_id"]: r for r in existing if r.get("device_id")}

    if b.get("ip"):
        ip = str(b["ip"]).strip()
        try:
            snaps = await service.status(ip, username, password)
        except Exception as e:  # noqa: BLE001
            await log("warn", "api", f"discover: cannot reach {ip}", {"err": str(e) or type(e).__name__})
            fail(400, "hub_unreachable", "Could not connect to the device. Check the IP address and credentials.")
        return AppJSON({"found": [{**d, "ip": ip} for d in snaps], "unsupported": []})

    try:
        timeout = b.get("timeout")
        r = await service.discover_network(
            username, password, target=b.get("target") or None,
            timeout=int(timeout) if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) else 8,
            exclude_ips=[] if b.get("includeKnown") else sorted(known_ips),
        )
    except Exception as e:  # noqa: BLE001
        await log("error", "api", "network discover failed", {"err": str(e) or type(e).__name__})
        fail(502, "discover_failed", "Network scan failed.")

    annotated = []
    for f in r.get("found") or []:
        did, fip = f.get("device_id"), f.get("ip")
        e = known_ids.get(did) if did else None
        if e is None:
            annotated.append(f)
        elif e.get("hub_ip") and fip and e["hub_ip"] != fip:
            annotated.append({**f, "ip_change": {"hub_id": e["hub_id"], "old_ip": e["hub_ip"]}})
        # else: already imported under the same IP — dropped
    return AppJSON({**r, "found": annotated})


@router.post("/api/devices/import")
async def import_device(request: Request):
    b = await read_obj(request)
    if not b.get("ip"):
        fail(400, "invalid_input", "An IP address is required.")
    ip = str(b["ip"]).strip()
    username, password = b.get("username"), b.get("password")
    if not username or not password:
        creds = await get_default_credentials()
        if creds:
            username, password = creds
    if not username or not password:
        fail(400, "credentials_missing", "Credentials are missing. Set defaults in Settings.")

    # IP change of a known device → re-pair its hub row.
    if b.get("device_id"):
        ex = await db.q1(
            """SELECT d.hub_id, h.ip AS hub_ip FROM app_devices d LEFT JOIN app_hubs h ON h.id = d.hub_id
                WHERE d.device_id = %s LIMIT 1""",
            (str(b["device_id"]),),
        )
        if ex and ex.get("hub_id"):
            repaired = ex.get("hub_ip") != ip
            if repaired:
                await db.execute("UPDATE app_hubs SET ip = %s, username = %s, password = %s WHERE id = %s",
                                 (ip, username, password, ex["hub_id"]))
                if ex.get("hub_ip"):
                    await service.forget(ex["hub_ip"])
            hub_id = ex["hub_id"]
            db.spawn(lambda: poller.poll_one(hub_id), name="import-poll")
            return AppJSON({"ok": True, "hub_id": hub_id, "repaired": repaired, "old_ip": ex.get("hub_ip"),
                            "new_ip": ip})

    dup = await db.q1("SELECT id FROM app_hubs WHERE ip = %s", (ip,))
    if dup:
        db.spawn(lambda: poller.poll_one(dup["id"]), name="import-poll")
        return AppJSON({"ok": True, "hub_id": dup["id"], "existed": True})

    kind = "hub" if b.get("kind_hint") == "hub" else "single"
    name = str(b.get("alias") or (f"HUB {ip}" if kind == "hub" else f"Tapo {ip}"))[:128]
    _, hub_id = await db.execute(
        "INSERT INTO app_hubs (name, ip, username, password, enabled, kind) VALUES (%s,%s,%s,%s,1,%s)",
        (name, ip, username, password, kind),
    )
    # Poll this hub right away so the device and its children appear immediately.
    await poller.poll_one(hub_id)
    return AppJSON({"ok": True, "hub_id": hub_id, "kind": kind})
