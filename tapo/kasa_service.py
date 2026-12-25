"""In-process access to Tapo / Kasa devices through python-kasa.

Replaces the old `scripts/kasa_bridge.py` child process. Behaviour is kept
1:1 (device classification, snapshot fields, verify-after-switch, light
auto-on …) with these improvements:

* **Persistent connections.** One `Device` object per hub/device IP is kept
  and re-used; a poll is a plain `update()` instead of a new process, a UDP
  discovery and a fresh encrypted handshake every time.
* **Known connection parameters are remembered**, so a reconnect skips
  discovery entirely.
* **Fast failure for unreachable hosts.** A quick TCP probe runs before any
  discovery; a powered-off device fails in ~3 s instead of walking through
  ~100 protocol combinations until a 60 s timeout.
* **Lean fallback.** When UDP discovery does not identify a device (TPAP
  firmware, blocked broadcast), only the protocol/transport combinations
  that actually differ are tried (8 instead of ~100), ports that are closed
  are skipped.
* Per-host lock: polls and commands for the same hub never interleave.
* Hub children report `available` (python-kasa ≥ 0.13): a sensor the hub
  lists as offline is no longer shown as online with stale values.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from kasa import Credentials, Device, DeviceConfig, Discover
from kasa.device_factory import _connect as _kasa_connect
from kasa.device_factory import get_protocol
from kasa.deviceconfig import (
    DeviceConnectionParameters,
    DeviceEncryptionType,
    DeviceFamily,
)
from kasa.exceptions import AuthenticationError, KasaException, SmartErrorCode, UnsupportedDeviceError

from .config import config
from .errors import DeviceCommandError

_log = logging.getLogger("tapo.kasa")

CONNECT_TIMEOUT = 10          # per request to the device
STATUS_BUDGET = 90            # whole status() call incl. a reconnect
COMMAND_BUDGET = 45           # whole command incl. verification
QUEUE_BUDGET = 240            # waiting for other commands / a poll of the same host
SCAN_BUDGET = 45              # reading everything a network scan found
SCAN_PARALLEL = 8
DEAD_SECS = 5                 # a host that just did not answer fails at once for this long
PROBE_PORTS = (80, 443, 4433, 9999)
PROBE_TIMEOUT = 2.5


class DeviceUnreachable(KasaException):
    """No TCP port of the device answers — it is off, unplugged or the IP changed."""

    kind = "unreachable"


# ---------------------------------------------------------------- helpers

def _safe(getter: Callable[[], Any], default: Any = None) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 - python-kasa properties may raise on odd firmware
        return default


_IP_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")

_BUTTON_HINTS = ("button", "smartbutton", "s200")
# Real bulb / light strip hints — never momentary even if is_on is None at first read.
_LIGHT_HINTS = ("bulb", "light", "l5", "l9", "l10", "kl1", "kl4", "kl5", "kl9")
_PLUG_HINTS = ("plug", "p100", "p105", "p110", "p115", "hs1", "hs2", "hs3", "kp")
_SWITCH_HINTS = ("switch", "wallswitch", "s5", "hs200", "hs210", "ks2")


def _mods(dev: Device) -> dict[str, Any]:
    return dict(_safe(lambda: dev.modules, {}) or {})


def _feats(dev: Device) -> dict[str, Any]:
    return dict(_safe(lambda: dev.features, {}) or {})


def _dtype(dev: Device) -> str:
    return str(_safe(lambda: dev.device_type, "") or "").lower()


def _model(dev: Device) -> str:
    return str(_safe(lambda: dev.model, "") or "").lower()


def _decode_alias_b64(v: str | None) -> str | None:
    if not v:
        return None
    try:
        return base64.b64decode(v).decode("utf-8")
    except Exception:  # noqa: BLE001 - already plain text
        return v


def _device_alias(dev: Device) -> str | None:
    """Robust alias: `dev.alias` can be None on some firmware although the nickname exists."""
    a = _safe(lambda d=dev: d.alias)
    if a:
        return a
    info = _safe(lambda: dev._info, {}) or {}
    for k in ("nickname", "alias", "device_alias", "name"):
        v = info.get(k)
        if not v:
            continue
        if k == "nickname":
            d = _decode_alias_b64(v)
            if d:
                return d
        else:
            return v
    return None


def _is_momentary(dev: Device) -> bool:
    """A device without a real on/off state (Tapo S200B button …)."""
    dt = _dtype(dev)
    model = _model(dev)
    mods = _mods(dev)
    if any(m in mods for m in ("Brightness", "Color", "ColorTemperature", "Energy", "Emeter", "Fan")):
        return False
    hints = _LIGHT_HINTS + _PLUG_HINTS + _SWITCH_HINTS
    if any(h in dt for h in hints) or any(h in model for h in hints):
        return False
    return any(h in dt for h in _BUTTON_HINTS) or any(h in model for h in _BUTTON_HINTS)


def _has_switch(dev: Device) -> bool:
    """A real on/off state. python-kasa gives every device an `is_on`, hubs and sensors included."""
    dt = _dtype(dev)
    if not hasattr(dev, "is_on") or _is_momentary(dev) or "hub" in dt:
        return False
    if "camera" in dt or "doorbell" in dt:
        return True  # privacy mode, not part of the device info
    info = _safe(lambda: dev._info)  # SMART devices only; older Kasa devices all have a relay
    return not (isinstance(info, dict) and info and "device_on" not in info)


def _device_kind(dev: Device, is_child: bool = False) -> str:
    dt = _dtype(dev)
    model = _model(dev)
    mods = _mods(dev)
    feats = _feats(dev)

    if "hub" in dt:
        return "hub"
    if "TemperatureSensor" in mods or "temperature" in feats or "HumiditySensor" in mods:
        return "sensor"
    if "MotionSensor" in mods:
        return "motion"
    if "ContactSensor" in mods:
        return "contact"
    if "WaterleakSensor" in mods:
        return "leak"
    if any(m in mods for m in ("Brightness", "Color", "ColorTemperature", "LightEffect")):
        return "bulb"
    if "bulb" in dt or "light" in dt or any(h in model for h in _LIGHT_HINTS):
        return "bulb"
    # IoT wall dimmers (KS220/HS220) expose brightness through the IoT "dimmer" module.
    if "dimmer" in dt or "dimmer" in mods:
        return "bulb"
    if "fan" in dt or "Fan" in mods:
        return "fan"
    if "strip" in dt:
        return "strip"
    if "plug" in dt or any(h in model for h in _PLUG_HINTS):
        return "switch" if is_child else "plug"
    if "switch" in dt or "wallswitch" in dt or any(h in model for h in _SWITCH_HINTS):
        return "switch"
    if not is_child and _safe(lambda: dev.children):
        return "hub"
    if _is_momentary(dev):
        return "button"
    if hasattr(dev, "is_on"):
        return "switch" if is_child else "plug"
    return "unknown"


def _countdown_module(mods: dict[str, Any]) -> Any:
    cd = mods.get("Countdown")
    return cd if cd is not None and hasattr(cd, "set_delay_on") else None


def _capabilities(dev: Device) -> dict[str, Any]:
    mods = _mods(dev)
    feats = _feats(dev)
    momentary = _is_momentary(dev)
    caps: dict[str, Any] = {
        "modules": list(mods.keys()),
        "features": list(feats.keys()),
        "can_toggle": _has_switch(dev),
        "is_momentary": momentary,
    }
    if "Brightness" in mods:
        caps["brightness"] = True
    if "Color" in mods:
        caps["color"] = True
    if "ColorTemperature" in mods:
        rng = _safe(lambda: mods["ColorTemperature"].valid_temperature_range)
        caps["color_temp"] = {"range": list(rng) if rng else None}
    # IoT (Kasa) lights expose brightness/colour/temperature through one "Light" module.
    if "Light" in mods and not any(m in mods for m in ("Brightness", "Color", "ColorTemperature")):
        if "brightness" in feats:
            caps["brightness"] = True
        if "hsv" in feats:
            caps["color"] = True
        if "color_temperature" in feats:
            rng = _safe(lambda: list(mods["Light"].valid_temperature_range))
            caps["color_temp"] = {"range": rng or None}
    if "LightEffect" in mods:
        m = mods["LightEffect"]
        caps["light_effect"] = {"current": _safe(lambda: m.effect), "list": _safe(lambda: list(m.effect_list), []) or []}
    if "LightPreset" in mods:
        m = mods["LightPreset"]
        caps["light_preset"] = {"current": _safe(lambda: m.preset), "list": _safe(lambda: list(m.preset_list), []) or []}
    if "Fan" in mods:
        caps["fan"] = True
    if "Energy" in mods or "Emeter" in mods:
        caps["energy"] = True
    if _countdown_module(mods) is not None:
        caps["countdown_native"] = True
    if "BatterySensor" in mods:
        caps["battery"] = True
    if "MotionSensor" in mods or "motion" in mods:
        caps["motion"] = True
    if "ContactSensor" in mods:
        caps["contact"] = True
    if "WaterleakSensor" in mods:
        caps["water_leak"] = True
    return caps


def _num(v: Any, digits: int) -> float | None:
    """A finite number rounded to the scale of its DB column (DECIMAL(…, digits)), else None.

    MariaDB would round extra decimals itself, but reports each one as a "Data truncated" warning.
    """
    try:
        f = float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
    return round(f, digits) if f is not None and math.isfinite(f) else None


def _serialize(dev: Device, parent_id: str | None = None) -> dict[str, Any]:
    is_child = parent_id is not None
    mods = _mods(dev)
    info = _safe(lambda: dev.state_information, {}) or {}

    temperature = _safe(lambda: mods["TemperatureSensor"].temperature) if "TemperatureSensor" in mods else None
    if temperature is None:
        temperature = info.get("Temperature") or info.get("Current Temperature")
    # The app assumes °C — normalise a Fahrenheit-configured T31x.
    if temperature is not None and "TemperatureSensor" in mods:
        unit = _safe(lambda: mods["TemperatureSensor"].temperature_unit)
        if unit and str(unit).lower().startswith("fahren"):
            temperature = (float(temperature) - 32) * 5 / 9
    humidity = _safe(lambda: mods["HumiditySensor"].humidity) if "HumiditySensor" in mods else None
    if humidity is None:
        humidity = info.get("Humidity") or info.get("Current Humidity")

    state = None
    if _has_switch(dev):
        v = _safe(lambda: dev.is_on)
        state = None if v is None else (1 if v else 0)
    # Binary sensors keep their live status in a dedicated module, not in device_on.
    if "ContactSensor" in mods:
        ov = _safe(lambda: mods["ContactSensor"].is_open)
        if ov is not None:
            state = 1 if ov else 0
    if "WaterleakSensor" in mods:
        lv = _safe(lambda: mods["WaterleakSensor"].alert)
        if lv is not None:
            state = 1 if lv else 0

    brightness = _safe(lambda: mods["Brightness"].brightness) if "Brightness" in mods else None
    hsv = _safe(lambda: list(mods["Color"].hsv)) if "Color" in mods else None
    color_temp = _safe(lambda: mods["ColorTemperature"].color_temp) if "ColorTemperature" in mods else None
    if "Light" in mods:
        if brightness is None:
            brightness = _safe(lambda: mods["Light"].brightness)
        if hsv is None:
            hsv = _safe(lambda: list(mods["Light"].hsv))
        if color_temp is None:
            color_temp = _safe(lambda: mods["Light"].color_temp)
    fan_speed = _safe(lambda: mods["Fan"].fan_speed_level) if "Fan" in mods else None
    battery = _safe(lambda: mods["BatterySensor"].battery) if "BatterySensor" in mods else None
    motion = _safe(lambda: mods["MotionSensor"].motion_detected) if "MotionSensor" in mods else None
    if motion is None and "motion" in mods:
        motion = _safe(lambda: mods["motion"].pir_triggered)

    energy = None
    if "Energy" in mods:
        em = mods["Energy"]
        energy = {
            "power_w": _num(_safe(lambda: em.current_consumption), 2),
            "today_kwh": _num(_safe(lambda: em.consumption_today), 3),
            "month_kwh": _num(_safe(lambda: em.consumption_this_month), 3),
        }
    elif "Emeter" in mods:
        em = mods["Emeter"]
        energy = {
            "power_w": _num(_safe(lambda: em.status.power), 2),
            "today_kwh": _num(_safe(lambda: em.consumption_today), 3),
            "month_kwh": _num(_safe(lambda: em.consumption_this_month), 3),
        }

    dinfo = _safe(lambda: dev.device_info)
    model = (getattr(dinfo, "long_name", None) if dinfo else None) or _safe(lambda: dev.model)
    hsv_list = [int(x) for x in hsv] if isinstance(hsv, (list, tuple)) and len(hsv) == 3 else None

    return {
        "device_id": _safe(lambda d=dev: d.device_id),
        "parent_device_id": parent_id,
        "kind": _device_kind(dev, is_child=is_child),
        "tapo_alias": _device_alias(dev),
        "model": model,
        "device_type": str(_safe(lambda: dev.device_type, "") or ""),
        "mac": _safe(lambda: dev.mac),
        "rssi": _safe(lambda: dev.rssi),
        "temperature": _num(temperature, 2),
        "humidity": _num(humidity, 2),
        "state": state,
        "brightness": _safe(lambda: int(brightness)) if brightness is not None else None,
        "hsv": hsv_list,
        "color_temp": _safe(lambda: int(color_temp)) if color_temp is not None else None,
        "fan_speed": _safe(lambda: int(fan_speed)) if fan_speed is not None else None,
        "battery": _safe(lambda: int(battery)) if battery is not None else None,
        "motion": bool(motion) if motion is not None else None,
        "energy": energy,
        "capabilities": _capabilities(dev),
        "available": bool(_safe(lambda: dev.is_available, True)),
    }


def flatten(dev: Device, parent_id: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    children = list(_safe(lambda: dev.children, []) or [])
    if children:
        out.append({**_serialize(dev, parent_id=parent_id), "kind": "hub"})
        for ch in children:
            out.extend(flatten(ch, parent_id=_safe(lambda d=dev: d.device_id)))
    else:
        out.append(_serialize(dev, parent_id=parent_id))
    return out


def _find_node(root: Device, target_id: str) -> Device | None:
    if _safe(lambda: root.device_id) == target_id:
        return root
    for ch in _safe(lambda: root.children, []) or []:
        found = _find_node(ch, target_id)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------- connecting

async def _probe_ports(ip: str) -> set[int]:
    """TCP ports of PROBE_PORTS that accept a connection within PROBE_TIMEOUT."""

    async def probe(port: int) -> int | None:
        try:
            _reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), PROBE_TIMEOUT)
        except (TimeoutError, OSError):
            return None
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return port

    results = await asyncio.gather(*(probe(p) for p in PROBE_PORTS))
    return {p for p in results if p is not None}


def _hints_from_error(e: UnsupportedDeviceError) -> dict[str, Any]:
    """Connection hints from a discovery answer python-kasa could not map."""
    out: dict[str, Any] = {}
    dr = getattr(e, "discovery_result", None) or {}
    if isinstance(dr, dict):
        out["device_type"] = dr.get("device_type")
        schm = dr.get("mgt_encrypt_schm") or {}
        if isinstance(schm, dict):
            out["https"] = schm.get("is_support_https")
            out["encrypt_type"] = schm.get("encrypt_type")
            out["http_port"] = schm.get("http_port")
            out["lv"] = schm.get("lv")
    enc = getattr(e, "encryption_type", None)
    if enc and not out.get("encrypt_type"):
        out["encrypt_type"] = enc
    if not out.get("device_type"):
        m = re.search(r"of\s+type\s+(SMART\.\w+|IOT\.\w+)", str(e))
        if m:
            out["device_type"] = m.group(1)
    return {k: v for k, v in out.items() if v is not None}


def _family(name: str | None, default: DeviceFamily) -> DeviceFamily:
    try:
        return DeviceFamily(name) if name else default
    except ValueError:
        return default


@dataclass(frozen=True)
class _Candidate:
    family: DeviceFamily
    encryption: DeviceEncryptionType
    https: bool = False
    login_version: int | None = None
    http_port: int | None = None

    @property
    def label(self) -> str:
        return (f"{self.family.value}/{self.encryption.value}/lv={self.login_version}"
                f"/https={self.https}/port={self.http_port or 'def'}")


def _candidates(hints: dict[str, Any], open_ports: set[int]) -> list[_Candidate]:
    smart_family = _family(hints.get("device_type"), DeviceFamily.SmartTapoPlug)
    if not smart_family.value.startswith("SMART."):
        smart_family = DeviceFamily.SmartTapoPlug
    port = hints.get("http_port")
    http_open = 80 in open_ports or (port is not None and port in open_ports)
    https_open = bool(open_ports & {443, 4433})
    out: list[_Candidate] = []

    enc_hint = str(hints.get("encrypt_type") or "").upper()
    if enc_hint in ("KLAP", "AES"):
        out.append(_Candidate(
            smart_family, DeviceEncryptionType(enc_hint), bool(hints.get("https")), hints.get("lv"), port,
        ))

    if http_open:
        out += [
            _Candidate(smart_family, DeviceEncryptionType.Klap, False, 2, port),
            _Candidate(smart_family, DeviceEncryptionType.Aes, False, 2, port),
            _Candidate(smart_family, DeviceEncryptionType.Aes, False, None, port),
        ]
    if https_open:
        out += [
            _Candidate(smart_family, DeviceEncryptionType.Klap, True, 2, None),
            # SMART.AES over HTTPS = SmartCam protocol (H200 hub, cameras).
            _Candidate(DeviceFamily.SmartTapoHub if "HUB" in smart_family.value else DeviceFamily.SmartIpCamera,
                       DeviceEncryptionType.Aes, True, None, None),
        ]
    if 9999 in open_ports:
        out.append(_Candidate(DeviceFamily.IotSmartPlugSwitch, DeviceEncryptionType.Xor))
    if http_open:
        out += [
            _Candidate(DeviceFamily.IotSmartPlugSwitch, DeviceEncryptionType.Klap, False, 2, port),
            _Candidate(DeviceFamily.IotSmartPlugSwitch, DeviceEncryptionType.Klap, False, 1, port),
        ]
    # de-duplicate, keep order
    seen: set[_Candidate] = set()
    return [c for c in out if not (c in seen or seen.add(c))]


async def _try_candidates(ip: str, creds: Credentials | None, cands: list[_Candidate]) -> tuple[Device | None, list[str]]:
    """The first combination that connects. When none does and the device refused the login
    on the way, that is the reason worth reporting: AuthenticationError."""
    attempts: list[str] = []
    refused: AuthenticationError | None = None
    for c in cands:
        try:
            params = DeviceConnectionParameters(
                device_family=c.family, encryption_type=c.encryption,
                login_version=c.login_version, https=c.https, http_port=c.http_port,
            )
        except Exception:  # noqa: BLE001
            continue
        cfg = DeviceConfig(host=ip, connection_type=params, timeout=CONNECT_TIMEOUT, credentials=creds)
        proto = get_protocol(cfg, strict=True)
        if proto is None:
            continue
        try:
            dev = await asyncio.wait_for(_kasa_connect(cfg, proto), CONNECT_TIMEOUT * 2)
            attempts.append(f"{c.label}: ok")
            return dev, attempts
        except Exception as e:  # noqa: BLE001 - try the next combination
            if isinstance(e, AuthenticationError):
                refused = e
            attempts.append(f"{c.label}: {type(e).__name__}: {str(e)[:100]}")
            try:
                await proto.close()
            except Exception:  # noqa: BLE001
                pass
    if refused is not None:
        raise refused
    return None, attempts


async def _connect(ip: str, creds: Credentials | None, known: DeviceConnectionParameters | None) -> Device:
    """Connect + first update. Order: TCP probe → known params → UDP discovery → direct attempts."""
    # A device that is switched off answers on no port: fail in seconds instead of
    # running every protocol attempt into its timeout.
    open_ports = await _probe_ports(ip)
    if not open_ports:
        raise DeviceUnreachable(f"{ip} is not reachable (no answer on ports {', '.join(map(str, PROBE_PORTS))})")

    if known is not None:
        cfg = DeviceConfig(host=ip, connection_type=known, timeout=CONNECT_TIMEOUT, credentials=creds)
        proto = get_protocol(cfg)
        if proto is not None:
            try:
                return await asyncio.wait_for(_kasa_connect(cfg, proto), CONNECT_TIMEOUT * 2)
            except AuthenticationError:
                await _close_quietly(proto)
                raise
            except Exception as e:  # noqa: BLE001 - fall back to a full connect
                _log.debug("%s: known parameters failed (%s), rediscovering", ip, e)
                await _close_quietly(proto)

    hints: dict[str, Any] = {}
    try:
        dev = await Discover.discover_single(ip, credentials=creds, discovery_timeout=5, timeout=CONNECT_TIMEOUT)
    except UnsupportedDeviceError as e:
        hints = _hints_from_error(e)
        dev = None
    except (TimeoutError, KasaException, OSError):
        dev = None
    if dev is not None:
        try:
            await asyncio.wait_for(dev.update(), CONNECT_TIMEOUT * 3)
            return dev
        except AuthenticationError:
            await _disconnect_quietly(dev)
            raise
        except Exception as e:  # noqa: BLE001 - discovery data misled us, try directly
            _log.debug("%s: update after discovery failed (%s)", ip, e)
            await _disconnect_quietly(dev)

    dev, attempts = await _try_candidates(ip, creds, _candidates(hints, open_ports))
    if dev is None:
        raise UnsupportedDeviceError(
            f"Unable to connect to {ip} with any known protocol. Tried {len(attempts)} combinations. "
            f"Last attempts: {attempts[-3:]}",
            host=ip,
        )
    return dev


def _require_children(dev: Device) -> None:
    """python-kasa accepts a read without the list of child devices, keeps their old values and after ten such reads
    does not ask for the list any more. That is a failed read: the connection is dropped and starts fresh."""
    read = _safe(lambda: dev.internal_state) or {}
    for k in ("getChildDeviceList", "get_child_device_list"):
        if isinstance(read, dict) and isinstance(read.get(k), SmartErrorCode) and _safe(lambda: dev.children):
            raise KasaException(f"the hub did not list its devices ({read[k].name})")


async def _close_quietly(proto: Any) -> None:
    try:
        await proto.close()
    except Exception:  # noqa: BLE001
        pass


async def _disconnect_quietly(dev: Device | None) -> None:
    if dev is None:
        return
    try:
        await dev.disconnect()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- service

@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    device: Device | None = None
    key: str | None = None
    params: DeviceConnectionParameters | None = None
    device_id: str | None = None
    updated_at: float = 0.0
    dead_until: float = 0.0


def _creds_key(username: str, password: str) -> str:
    return hashlib.sha256(f"{username}\0{password}".encode()).hexdigest()


class KasaService:
    """Owns all device connections of the process."""

    def __init__(self, simulate_writes: bool = False):
        self.simulate_writes = simulate_writes
        self._entries: dict[str, _Entry] = {}
        self._closing: set[asyncio.Task] = set()

    def _entry(self, ip: str) -> _Entry:
        e = self._entries.get(ip)
        if e is None:
            e = self._entries[ip] = _Entry()
        return e

    async def _drop(self, entry: _Entry) -> None:
        dev, entry.device, entry.key = entry.device, None, None
        await _disconnect_quietly(dev)

    async def _open(self, ip: str, username: str, password: str, entry: _Entry, key: str) -> None:
        await self._drop(entry)
        creds = Credentials(username, password) if username and password else None
        # The protocol parameters do not depend on the credentials — keep using them.
        dev = await _connect(ip, creds, entry.params)
        entry.device, entry.key = dev, key
        entry.params = dev.config.connection_type
        entry.device_id = _safe(lambda: dev.device_id)
        entry.updated_at = time.monotonic()

    @asynccontextmanager
    async def _session(self, ip: str, username: str, password: str, max_age: float,
                       budget: float) -> AsyncIterator[Device]:
        """Locked, connected device whose state is at most `max_age` seconds old.

        `budget` starts when it is this caller's turn: the members of a big group behind one hub
        queue for its lock and must not time out before they were even sent.
        """
        entry = self._entry(ip)
        async with asyncio.timeout(QUEUE_BUDGET):
            await entry.lock.acquire()
        try:
            async with asyncio.timeout(budget):
                key = _creds_key(username, password)
                if entry.device is None and time.monotonic() < entry.dead_until:
                    raise DeviceUnreachable(f"{ip} did not answer a moment ago")
                try:
                    if entry.device is None or entry.key != key:
                        await self._open(ip, username, password, entry, key)
                    elif time.monotonic() - entry.updated_at > max_age:
                        try:
                            await asyncio.wait_for(entry.device.update(), CONNECT_TIMEOUT * 3)
                        except AuthenticationError:
                            raise
                        except (TimeoutError, KasaException) as e:
                            if not await _probe_ports(ip):  # switched off since the last read
                                raise DeviceUnreachable(f"{ip} does not answer any more") from e
                            raise
                        entry.updated_at = time.monotonic()
                        if _safe(lambda: entry.device.device_id) != entry.device_id:
                            # Another device answers under this address now (new DHCP leases).
                            await self._open(ip, username, password, entry, key)
                    _require_children(entry.device)
                    entry.dead_until = 0.0
                    yield entry.device
                except DeviceCommandError:
                    raise  # a refused/unsupported command does not mean the connection is broken
                except BaseException as e:
                    # Any failure leaves the connection in an unknown state: start fresh next time.
                    if isinstance(e, (DeviceUnreachable, TimeoutError, asyncio.CancelledError)):
                        entry.dead_until = max(entry.dead_until, time.monotonic() + DEAD_SECS)
                    await self._drop(entry)
                    raise
        finally:
            entry.lock.release()

    async def forget(self, ip: str) -> None:
        """Drop a cached connection (hub edited or deleted). Does not wait for a running poll."""
        entry = self._entries.pop(ip, None)
        if entry is None:
            return

        async def close() -> None:
            async with entry.lock:
                await self._drop(entry)

        if entry.lock.locked():
            task = asyncio.get_running_loop().create_task(close(), name=f"kasa-close-{ip}")
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        else:
            await close()

    async def close(self) -> None:
        for ip in list(self._entries):
            await self.forget(ip)
        for task in list(self._closing):
            task.cancel()

    # ---- reads

    async def status(self, ip: str, username: str, password: str) -> list[dict[str, Any]]:
        async with self._session(ip, username, password, max_age=0, budget=STATUS_BUDGET) as dev:
            return flatten(dev)

    async def discover(self, ip: str, username: str, password: str) -> list[dict[str, Any]]:
        return await self.status(ip, username, password)

    # ---- commands

    async def _command(self, ip: str, username: str, password: str, device_id: str,
                       fn: Callable[[Device, Device], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        # Commands read is_on (toggle/auto-on), so the state must be fresh-ish.
        async with self._session(ip, username, password, max_age=5, budget=COMMAND_BUDGET) as root:
            target = _find_node(root, device_id)
            if target is None:
                await asyncio.wait_for(root.update(), CONNECT_TIMEOUT * 3)
                target = _find_node(root, device_id)
            if target is None:
                raise DeviceCommandError(f"device_id {device_id} not found at {ip}", "not_found")
            return await fn(root, target)

    async def set_state(self, ip: str, username: str, password: str, device_id: str, on: bool,
                        *, verify: bool = False, allow_momentary: bool = False) -> dict[str, Any]:
        if self.simulate_writes:
            _log.info("[simulated] %s %s → %s", ip, device_id, "ON" if on else "OFF")
            return {"ok": True, "requested": int(on), "actual": int(on), "verified": True if verify else None,
                    "verify_attempts": 0, "is_momentary": False, "simulated": True}

        sent = False

        async def run(root: Device, target: Device) -> dict[str, Any]:
            nonlocal sent
            momentary = _is_momentary(target)
            if momentary and not allow_momentary:
                raise DeviceCommandError("Device is momentary (button-like) and has no toggle state.")
            sent = True
            await target.set_state(on)
            verified: bool | None = None
            actual: int | None = None
            attempts = 0
            info = _safe(lambda: target._info)
            if verify and not momentary and not (isinstance(info, dict) and "device_on" not in info):
                # A hub child's device_on is refreshed by the parent and some devices
                # (S210 behind a hub) report the old value for a few seconds — poll with backoff.
                want = 1 if on else 0
                is_hub = "hub" in _dtype(root)
                for attempts in range(1, 6):
                    await asyncio.sleep(0.8 if attempts == 1 else 1.1)
                    try:
                        await asyncio.wait_for(root.update(update_children=not is_hub), CONNECT_TIMEOUT * 2)
                        _require_children(root)
                        node = _find_node(root, device_id)
                        actual = (1 if _safe(lambda n=node: n.is_on) else 0) if node is not None else None
                    except Exception:  # noqa: BLE001
                        actual = None
                    if actual == want:
                        break
                verified = actual == want
            # Only a read-back makes the cached state current; otherwise the next command reads it first.
            self._entry(ip).updated_at = time.monotonic() if verified else 0.0
            return {"ok": True, "requested": 1 if on else 0, "actual": actual, "verified": verified,
                    "verify_attempts": attempts, "is_momentary": momentary}

        try:
            return await self._command(ip, username, password, device_id, run)
        except Exception as e:
            e.sent = sent  # type: ignore[attr-defined] - see poller.may_have_switched
            raise

    async def set_light(self, ip: str, username: str, password: str, device_id: str, *,
                        brightness: int | None = None, hsv: list[int] | None = None,
                        color_temp: int | None = None, effect: str | None = None, only_lit: bool = False) -> dict[str, Any]:
        """Switches the lamp on as well, unless `only_lit`: then a lamp that is off stays as it is ("unlit" in the answer)."""
        if self.simulate_writes:
            applied = {k: v for k, v in (("brightness", brightness), ("hsv", hsv), ("color_temp", color_temp),
                                         ("effect", effect)) if v is not None}
            _log.info("[simulated] %s %s light %s", ip, device_id, applied)
            return {"ok": True, "applied": applied, "simulated": True}

        applied: dict[str, Any] = {}

        async def run(_root: Device, target: Device) -> dict[str, Any]:
            mods = _mods(target)
            light = mods.get("Light")

            def module(name: str, fallback: Any = None) -> Any:
                mod = mods.get(name) or fallback
                if mod is None:
                    raise DeviceCommandError(f"no {name} module", "unsupported")
                return mod

            # Look everything up first: a plug must not be switched on for a brightness it does not have.
            m_bri = module("Brightness", light) if brightness is not None else None
            m_col = module("Color", light) if hsv is not None else None
            m_tmp = module("ColorTemperature", light) if color_temp is not None else None
            m_eff = module("LightEffect") if effect is not None else None
            stop_effect = effect is not None and effect.strip().lower() in ("", "off")

            # Most bulbs ignore colour/brightness while off. Ending an effect must not switch one on.
            only_stop = stop_effect and m_bri is None and m_col is None and m_tmp is None
            if not only_stop and hasattr(target, "is_on") and not _safe(lambda: target.is_on):
                if only_lit:
                    return {"ok": True, "applied": {}, "unlit": True}
                try:
                    await target.set_state(True)
                    applied["auto_on"] = True
                except Exception:  # noqa: BLE001
                    pass
            if m_bri is not None:
                await m_bri.set_brightness(int(brightness))
                applied["brightness"] = int(brightness)
            if m_col is not None:
                h, s, v = (int(x) for x in hsv)
                await m_col.set_hsv(h, s, v)
                applied["hsv"] = [h, s, v]
            if m_tmp is not None:
                await m_tmp.set_color_temp(int(color_temp))
                applied["color_temp"] = int(color_temp)
            if m_eff is not None:
                await m_eff.set_effect("Off" if stop_effect else effect)
                applied["effect"] = "Off" if stop_effect else effect
            return {"ok": True, "applied": applied}

        try:
            return await self._command(ip, username, password, device_id, run)
        except Exception as e:
            e.auto_on = bool(applied.get("auto_on"))  # type: ignore[attr-defined] - the lamp is lit all the same
            raise

    async def set_fan(self, ip: str, username: str, password: str, device_id: str, speed: int) -> dict[str, Any]:
        if self.simulate_writes:
            _log.info("[simulated] %s %s fan=%s", ip, device_id, speed)
            return {"ok": True, "speed": int(speed), "simulated": True}

        async def run(_root: Device, target: Device) -> dict[str, Any]:
            fan = _mods(target).get("Fan")
            if fan is None:
                raise DeviceCommandError("no Fan module", "unsupported")
            await fan.set_fan_speed_level(int(speed))
            return {"ok": True, "speed": int(speed)}

        return await self._command(ip, username, password, device_id, run)

    async def set_countdown(self, ip: str, username: str, password: str, device_id: str,
                            seconds: int, action: str) -> dict[str, Any]:
        if self.simulate_writes:
            _log.info("[simulated] %s %s countdown %s in %ss", ip, device_id, action, seconds)
            return {"ok": True, "seconds": int(seconds), "action": action, "simulated": True}

        async def run(_root: Device, target: Device) -> dict[str, Any]:
            cd = _countdown_module(_mods(target))
            if cd is None:
                raise DeviceCommandError("device has no native Countdown module", "unsupported")
            if action == "on":
                await cd.set_delay_on(delay_seconds=int(seconds))
            else:
                await cd.set_delay_off(delay_seconds=int(seconds))
            return {"ok": True, "seconds": int(seconds), "action": action}

        return await self._command(ip, username, password, device_id, run)

    # ---- network scan

    async def discover_network(self, username: str, password: str, *, target: str | None = None,
                               timeout: int = 8, exclude_ips: list[str] | None = None) -> dict[str, Any]:
        creds = Credentials(username, password) if username and password else None
        excluded = {ip for ip in (exclude_ips or []) if ip}
        unsupported: list[dict[str, Any]] = []

        async def on_unsupported(e: UnsupportedDeviceError) -> None:
            ip = getattr(e, "host", None) or (_IP_RE.search(str(e)) or [None, None])[1]
            if ip and ip in excluded:
                return
            unsupported.append({"info": str(e)[:500], "ip": ip, "hints": _hints_from_error(e)})

        timeout = max(2, min(int(timeout or 8), 30))
        found_devices = await Discover.discover(
            target=target or "255.255.255.255", credentials=creds,
            discovery_timeout=timeout, on_unsupported=on_unsupported,
        )

        found: list[dict[str, Any]] = []
        recovered: list[dict[str, Any]] = []
        still_unsupported: list[dict[str, Any]] = []
        slots = asyncio.Semaphore(SCAN_PARALLEL)

        async def read(ip: str, dev: Device) -> None:
            try:
                async with slots:
                    await asyncio.wait_for(dev.update(), CONNECT_TIMEOUT * 3)
                found.extend({**entry, "ip": ip} for entry in flatten(dev))
            except (Exception, asyncio.CancelledError) as e:  # noqa: BLE001 - also when the scan's time is up
                found.append({"ip": ip, "device_id": _safe(lambda: dev.device_id), "tapo_alias": _safe(lambda: dev.alias),
                              "kind": "unknown", "error": (str(e) or type(e).__name__)[:300],
                              "auth_failed": isinstance(e, AuthenticationError)})

        async def recover(u: dict[str, Any]) -> None:
            ip = u["ip"]
            dev = None
            try:
                async with slots:
                    ports = await _probe_ports(ip)
                    dev, attempts = await _try_candidates(ip, creds, _candidates(u.get("hints") or {}, ports))
                if dev is None:
                    still_unsupported.append({**u, "fallback_error": f"All {len(attempts)} protocol attempts failed",
                                              "attempts": attempts[-5:]})
                    return
                for entry in flatten(dev):
                    found.append({**entry, "ip": ip, "recovered_via": "direct_connect"})
                    recovered.append({"ip": ip, "device_id": entry.get("device_id")})
            except (Exception, asyncio.CancelledError) as e:  # noqa: BLE001
                still_unsupported.append({**u, "fallback_error": (str(e) or type(e).__name__)[:300],
                                          "auth_failed": isinstance(e, AuthenticationError)})
            finally:
                await _disconnect_quietly(dev)

        jobs = [asyncio.ensure_future(read(ip, dev)) for ip, dev in found_devices.items() if ip not in excluded]
        jobs += [asyncio.ensure_future(recover(u)) for u in unsupported if u.get("ip") and u["ip"] not in excluded]
        try:
            if jobs:
                _, late = await asyncio.wait(jobs, timeout=SCAN_BUDGET)
                for job in late:  # each reports itself as "not finished" above
                    job.cancel()
                await asyncio.gather(*late, return_exceptions=True)
        finally:
            for dev in found_devices.values():
                await _disconnect_quietly(dev)

        return {"ok": True, "found": found, "recovered": recovered, "unsupported": still_unsupported,
                "known_count": sum(1 for ip in found_devices if ip in excluded), "excluded_count": len(excluded)}


#: Process-wide service instance. Whoever imports it in a dry run cannot switch anything, also without the web app.
service: KasaService = KasaService(simulate_writes=config.simulate_devices)
