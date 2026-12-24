"""SSRF-safe HTTP fetching for user-supplied URLs (HTTP widgets, rule HTTP sources).

* Only http(s) URLs.
* Every address a host name resolves to must be a public one — loopback,
  private, link-local, CGNAT, ULA, multicast, reserved, IPv4-mapped forms and
  numeric tricks (`2130706433`, `0x7f.1`) are rejected.
* The validation happens again *at connect time* inside a custom resolver, so
  a DNS answer that changes between the check and the connection (DNS
  rebinding) cannot reach an internal host.
* Redirects are followed manually (max 3) and every hop is re-validated.
* Response bodies are capped (1 MB) and requests time out after 8 s.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

USER_AGENT = "tapo-widget/2.1"
MAX_BODY = 1_000_000


class UnsafeUrlError(ValueError):
    """The URL must not or cannot be fetched; `code` is translated in the UI (widget_tile.err_*)."""

    def __init__(self, message: str, code: str = "url_invalid"):
        super().__init__(message)
        self.code = code


class ResponseTooLargeError(ValueError):
    pass


def fetch_error_code(e: BaseException) -> str:
    """Short reason of a failed fetch: a translatable code, or `code:detail`."""
    if isinstance(e, UnsafeUrlError):
        return e.code
    if isinstance(e, TimeoutError):
        return "timeout"
    if isinstance(e, ResponseTooLargeError):
        return "too_large"
    return "connect"


def ip_is_private(ip: str) -> bool:
    """True for any address the server must never connect to."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True  # not a recognisable IP → unsafe
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped or addr.sixtofour
        if mapped is not None:
            return ip_is_private(str(mapped))
        if addr.teredo is not None:
            return True
    return (
        not addr.is_global
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or addr.is_loopback
        or addr.is_link_local
    )


async def _resolve_all(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def assert_public_url(target: str) -> str:
    """Validate a URL for SSRF safety; returns the URL or raises UnsafeUrlError."""
    try:
        parts = urlsplit(target)
    except ValueError as e:
        raise UnsafeUrlError("Invalid URL.") from e
    if parts.scheme not in ("http", "https") or not parts.netloc:
        if parts.scheme and parts.scheme not in ("http", "https"):
            raise UnsafeUrlError("Only http(s) is allowed.")
        raise UnsafeUrlError("Invalid URL.")
    host = (parts.hostname or "").strip()
    if not host:
        raise UnsafeUrlError("Invalid URL.")
    if host == "localhost" or host.endswith(".localhost"):
        raise UnsafeUrlError("Private/loopback addresses are not allowed.", "url_private")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if ip_is_private(str(literal)):
            raise UnsafeUrlError("Private/loopback addresses are not allowed.", "url_private")
        return target
    # Any other name (including numeric shorthands such as 2130706433 or 0x7f.1,
    # which the system resolver expands) must resolve to public addresses only.
    try:
        addrs = await _resolve_all(host)
    except (OSError, UnicodeError) as e:
        raise UnsafeUrlError("Host could not be resolved.", "dns") from e
    if not addrs:
        raise UnsafeUrlError("Host could not be resolved.", "dns")
    if any(ip_is_private(a) for a in addrs):
        raise UnsafeUrlError("Private/loopback addresses are not allowed.", "url_private")
    return target


class _GuardedResolver(AbstractResolver):
    """Resolver that refuses to hand non-public addresses to the connector."""

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        safe = [r for r in results if not ip_is_private(r["host"])]
        if not safe or len(safe) != len(results):
            raise OSError(f"Refusing to connect to a private address for {host}")
        return safe

    async def close(self) -> None:
        await self._inner.close()


_session: aiohttp.ClientSession | None = None


def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        connector = aiohttp.TCPConnector(resolver=_GuardedResolver(), use_dns_cache=False, limit=64)
        _session = aiohttp.ClientSession(connector=connector, trust_env=False)
    return _session


async def close_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


@dataclass
class FetchResult:
    status: int
    reason: str
    content_type: str
    body: bytes
    charset: str | None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        charset = (self.charset or "utf-8").lower()
        if charset in ("utf-8", "utf8"):
            charset = "utf-8-sig"  # ASP.NET and many PHP files start with a byte order mark
        try:
            return self.body.decode(charset, "replace")
        except LookupError:  # a charset Python does not know
            return self.body.decode("utf-8-sig", "replace")

    def json(self) -> Any:
        # NaN / Infinity are not JSON, and the database refuses them: read them as "no value".
        return json.loads(self.text(), parse_constant=lambda _: None)


async def _read_body(stream: aiohttp.StreamReader) -> bytes:
    """The whole body, capped at MAX_BODY. (`stream.read(n)` returns whatever has arrived so far.)"""
    body = bytearray()
    async for chunk in stream.iter_chunked(65536):
        body += chunk
        if len(body) > MAX_BODY:
            raise ResponseTooLargeError("Response is too large.")
    return bytes(body)


async def safe_fetch(
    target: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: str | bytes | None = None,
    timeout: float = 8.0,
    max_redirects: int = 3,
) -> FetchResult:
    """Fetch a user-supplied URL with the SSRF guard. Raises on transport errors.

    `timeout` covers everything: name lookups, redirects and the body.
    """
    async with asyncio.timeout(timeout):
        return await _fetch(target, method, headers, data, max_redirects)


async def _fetch(target: str, method: str, headers: dict[str, str] | None, data: str | bytes | None,
                 max_redirects: int) -> FetchResult:
    current = target
    hdrs = {"user-agent": USER_AGENT, **(headers or {})}
    session = _get_session()
    for hop in range(max_redirects + 1):
        await assert_public_url(current)
        async with session.request(
            method, current, headers=hdrs, data=data, allow_redirects=False
        ) as resp:
            location = resp.headers.get("location")
            if 300 <= resp.status < 400 and location:
                if hop >= max_redirects:
                    raise UnsafeUrlError("Too many redirects.")
                current = urljoin(current, location)
                # 303 (and historically 301/302 for POST) switch to GET without a body.
                if resp.status == 303 or (resp.status in (301, 302) and method == "POST"):
                    method, data = "GET", None
                continue
            body = await _read_body(resp.content)
            return FetchResult(
                status=resp.status,
                reason=resp.reason or "",
                content_type=resp.headers.get("content-type", ""),
                body=body,
                charset=resp.charset,
            )
    raise UnsafeUrlError("Too many redirects.")  # pragma: no cover


def pick_json(data: Any, path: str | None) -> Any:
    """Follow a dot/bracket path (`main.temp`, `list[0].value`) into JSON data."""
    if not path:
        return data
    value = data
    for seg in [s for s in _split_path(str(path)) if s]:
        if value is None:
            return None
        if isinstance(value, list):
            try:
                value = value[int(seg)]
            except (ValueError, IndexError):
                return None
        elif isinstance(value, dict):
            value = value.get(seg)
        else:
            return None
    return value


def _split_path(path: str) -> list[str]:
    out: list[str] = []
    buf = ""
    for ch in path:
        if ch in ".[]":
            out.append(buf)
            buf = ""
        else:
            buf += ch
    out.append(buf)
    return out
