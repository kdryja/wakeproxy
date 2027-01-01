"""Client identification from trusted HTTP forwarding headers."""
import asyncio
import socket
from ipaddress import ip_network
from types import SimpleNamespace

import pytest
from multidict import CIMultiDict

from wakeproxy import client


TRUSTED = [ip_network("10.0.0.0/24"), ip_network("2001:db8:1::/48")]


def identify(peer, headers=(), trusted=TRUSTED, forwarded_header="X-Forwarded-For"):
    request = SimpleNamespace(remote=peer, headers=CIMultiDict(headers))
    return client.client_ip(request, trusted, forwarded_header)


@pytest.mark.parametrize("header", ["Forwarded", "X-Forwarded-For", "X-Real-IP"])
def test_forwarding_headers_require_a_trusted_peer(header):
    value = "for=192.0.2.1" if header == "Forwarded" else "192.0.2.1"
    headers = [(header, value)]
    assert identify("198.51.100.1", headers, forwarded_header=header) == "198.51.100.1"
    assert identify("10.0.0.3", headers, trusted=[], forwarded_header=header) == "10.0.0.3"
    assert identify("10.0.0.3", headers, forwarded_header=header) == "192.0.2.1"


@pytest.mark.parametrize("peer, expected", [
    ("192.0.2.1", "192.0.2.1"), ("10.0.0.1", "10.0.0.1"),
    ("2001:0DB8:0001:0:0:0:0:1", "2001:db8:1::1"),
    ("::FFFF:192.0.2.1", "192.0.2.1"),
])
def test_direct_connection_and_missing_headers(peer, expected):
    assert identify(peer) == expected


@pytest.mark.parametrize("headers, expected", [
    ([("Forwarded", 'for=192.0.2.7;proto=https, for=10.0.0.2')], "192.0.2.7"),
    ([("Forwarded", 'For="[2001:0DB8::7]:443";host="foo,bar;baz"'),
      ("forwarded", 'by=10.0.0.3; FOR="[2001:db8:1::2]"')], "2001:db8::7"),
    ([("Forwarded", r'for="192.0.2.7:1234";host="a\"b,c"')], "192.0.2.7"),
    ([("Forwarded", 'for="192.0.2.7:_hidden"')], "192.0.2.7"),
    ([("Forwarded", ";for=192.0.2.7;;proto=https; , for=10.0.0.2")], "192.0.2.7"),
    ([("Forwarded", ", for=192.0.2.7, ,for=10.0.0.2,")], "192.0.2.7"),
    ([("Forwarded", "for=192.0.2.7, ;, for=10.0.0.2")], "10.0.0.2"),
    ([("Forwarded", 'for=192.0.2.7;ext="☃"')], "192.0.2.7"),
    ([("Forwarded", 'for=192.0.2.7;ext="\udcff"')], "192.0.2.7"),
    ([("X-Forwarded-For", "192.0.2.7, 10.0.0.2"),
      ("x-forwarded-for", "2001:db8:1::2")], "192.0.2.7"),
    ([("X-Forwarded-For", "192.0.2.7, 198.51.100.1, 10.0.0.2")], "198.51.100.1"),
    ([("Forwarded", "for=192.0.2.7, for=198.51.100.1, for=10.0.0.2")], "198.51.100.1"),
    ([("X-Forwarded-For", "10.0.0.1, 10.0.0.2")], "10.0.0.1"),
    ([("X-Forwarded-For", "[2001:0db8::7]:443")], "2001:db8::7"),
    ([("X-Real-IP", " 2001:0DB8::7 ")], "2001:db8::7"),
    ([("X-Forwarded-For", "::ffff:192.0.2.7, ::ffff:10.0.0.2")], "192.0.2.7"),
    ([("X-Forwarded-For", "192.0.2.7, unknown, 10.0.0.2")], "10.0.0.2"),
    ([("Forwarded", "for=192.0.2.7, for=_hidden, for=10.0.0.2")], "10.0.0.2"),
    ([("Forwarded", "for=192.0.2.7, proto=https")], "10.0.0.3"),
    ([("X-Forwarded-For", "192.0.2.7, , 10.0.0.2")], "10.0.0.2"),
    ([("X-Forwarded-For", "garbage, 192.0.2.7")], "192.0.2.7"),
])
def test_forwarding_chains(headers, expected):
    assert identify("10.0.0.3", headers, forwarded_header=headers[0][0]) == expected


def test_ipv6_proxy_and_mapped_peer():
    assert identify("2001:db8:1::3", [("Forwarded", 'for="[2001:db8::7]"')],
                    forwarded_header="Forwarded") == "2001:db8::7"
    assert identify("::ffff:10.0.0.3", [("X-Real-IP", "192.0.2.7")],
                    forwarded_header="X-Real-IP") == "192.0.2.7"


@pytest.mark.parametrize("headers", [
    [("Forwarded", "for=unknown")],
    [("Forwarded", "for=_hidden")],
    [("Forwarded", "for=192.0.2.7;for=198.51.100.1")],
    [("Forwarded", 'for="192.0.2.7')],
    [("Forwarded", "for=192.0.2.7;broken")],
    [("Forwarded", "for=192.0.2.7, for=invalid")],
    [("Forwarded", 'for="[2001:db8::1]:65536"')],
    [("Forwarded", 'for="fe80::1%eth0"')],
    [("Forwarded", 'for="2001:db8::7"')],
    [("Forwarded", 'for="::ffff:192.0.2.7"')],
    [("Forwarded", " , , ")],
    [("Forwarded", "by=192.0.2.7;proto=https")],
    [("X-Forwarded-For", "192.0.2.7, invalid")],
    [("X-Forwarded-For", "192.0.2.7,")],
    [("X-Forwarded-For", "")],
    [("X-Real-IP", "192.0.2.7, 198.51.100.1")],
    [("X-Real-IP", "192.0.2.7"), ("X-Real-IP", "198.51.100.1")],
    [("X-Real-IP", "192.0.2.999")],
    [("X-Real-IP", "192.0.2.7/24")],
    [("X-Real-IP", "example.com")],
    [("X-Real-IP", "192.000.2.7")],
    [("X-Real-IP", "[192.0.2.7]")],
])
def test_unusable_headers_fall_back_to_peer(headers):
    assert identify("10.0.0.3", headers, forwarded_header=headers[0][0]) == "10.0.0.3"


@pytest.mark.parametrize("selected, expected", [
    ("Forwarded", "192.0.2.7"),
    ("X-Forwarded-For", "192.0.2.8"),
    ("X-Real-IP", "192.0.2.9"),
])
def test_only_selected_header_is_trusted(selected, expected):
    headers = [("Forwarded", "for=192.0.2.7"), ("X-Forwarded-For", "192.0.2.8"),
               ("X-Real-IP", "192.0.2.9")]
    assert identify("10.0.0.3", headers, forwarded_header=selected) == expected
    # An attacker cannot supply another header when the selected one is missing or malformed.
    others = [(name, value) for name, value in headers if name != selected]
    assert identify("10.0.0.3", others, forwarded_header=selected) == "10.0.0.3"
    assert identify("10.0.0.3", [(selected, "bad"), *others], forwarded_header=selected) == "10.0.0.3"
    assert identify("10.0.0.3", headers, forwarded_header=selected.lower()) == expected


def test_default_header_ignores_spoofed_forwarded():
    headers = [("Forwarded", "for=203.0.113.99"), ("X-Forwarded-For", "198.51.100.40")]
    request = SimpleNamespace(remote="10.0.0.3", headers=CIMultiDict(headers))
    assert client.client_ip(request, TRUSTED) == "198.51.100.40"


def test_reverse_dns_and_cached_fallback(monkeypatch):
    calls = []

    def lookup(ip):
        calls.append(ip)
        if ip == "192.0.2.7":
            return "caller.network", [], [ip]
        raise socket.herror("not found")

    monkeypatch.setattr(client, "_client_names", {})
    monkeypatch.setattr(socket, "gethostbyaddr", lookup)

    async def go():
        assert await client.client_name("192.0.2.7") == "caller"
        assert await client.client_name("192.0.2.7") == "caller"
        assert await client.client_name("2001:db8::7") == "2001:db8::7"
        assert await client.client_name("2001:db8::7") == "2001:db8::7"
        assert calls == ["192.0.2.7", "2001:db8::7"]
    asyncio.run(go())


@pytest.mark.parametrize("header", ["Forwarded", "X-Forwarded-For", "x-real-ip"])
def test_forwarding_headers_cannot_bypass_trust_as_username_headers(header):
    request = SimpleNamespace(headers=CIMultiDict([(header, "spoofed"), ("X-User", "alice")]))
    assert client.authenticated_user(request, header) is None
    assert client.authenticated_user(request, "X-User") == "alice"
