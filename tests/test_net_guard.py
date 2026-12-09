"""SSRF guard of the rule engine / widget HTTP fetches (IP literals only: no DNS needed)."""

import asyncio

import pytest

from tapo.net_guard import UnsafeUrlError, assert_public_url, ip_is_private, pick_json


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.10", "169.254.169.254", "0.0.0.0", "100.64.0.1",
    "::1", "fe80::1", "fc00::1", "::ffff:192.168.1.1", "224.0.0.1", "not-an-ip",
])
def test_private_and_special_addresses_are_blocked(ip):
    assert ip_is_private(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(ip):
    assert not ip_is_private(ip)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://192.168.0.10:8080/x", "http://[::1]/", "http://169.254.169.254/latest",
    "file:///etc/passwd", "ftp://8.8.8.8/", "http://", "not a url",
])
def test_unsafe_urls_are_rejected(url):
    with pytest.raises(UnsafeUrlError):
        asyncio.run(assert_public_url(url))


def test_public_ip_literal_is_accepted():
    assert asyncio.run(assert_public_url("https://8.8.8.8/dns-query")) == "https://8.8.8.8/dns-query"


def test_pick_json_paths():
    data = {"current": {"temperature_2m": 0.6}, "list": [{"v": 1}, {"v": 2}]}
    assert pick_json(data, "current.temperature_2m") == 0.6
    assert pick_json(data, "list[1].v") == 2
    assert pick_json(data, "") == data
