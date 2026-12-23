"""Client addresses and names for HTTP request history."""
import asyncio
import re
import socket
from ipaddress import IPv6Address, ip_address


_client_names = {}

# RFC 7239 uses HTTP tokens and quoted strings (including quoted-pair escapes).
_TOKEN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_QUOTED = r'"((?:[\t !#-\[\]-~\x80-\xff]|\\[\t -~\x80-\xff])*)"'
_PAIR = re.compile(rf"({_TOKEN})=(?:{_QUOTED}|({_TOKEN}))[ \t]*")
_PORT = re.compile(r"(?:[0-9]{1,5}|_[A-Za-z0-9._-]+)")


def address(value):
    """Return a normalized IP address, treating IPv4-mapped IPv6 as IPv4."""
    if not value or "%" in value:       # no scoped addresses in forwarding headers
        return None
    try:
        ip = ip_address(value)
    except ValueError:
        return None
    return ip.ipv4_mapped if isinstance(ip, IPv6Address) and ip.ipv4_mapped else ip


def node_address(value, *, require_brackets=False):
    """An IP literal, optionally with a port (brackets around IPv6 with a port)."""
    if not value:
        return None
    ip = address(value)
    if ip is not None:
        return None if require_brackets and ":" in value else ip
    if value.startswith("["):
        host, close, suffix = value[1:].partition("]")
        if not close or ":" not in host or (suffix and not suffix.startswith(":")):
            return None
        port = suffix[1:] if suffix else None
    else:
        host, sep, port = value.partition(":")
        if not sep or ":" in port:
            return None
    if port is not None and (not _PORT.fullmatch(port) or (port.isdecimal() and int(port) > 65535)):
        return None
    return address(host)


def forwarded_nodes(fields):
    """Parse Forwarded elements in wire order, keeping unusable hops in the chain."""
    # aiohttp decodes header values as UTF-8 with surrogate escapes; parse the original octets.
    value = ",".join(fields).encode("utf-8", "surrogateescape").decode("latin-1")
    nodes, params = [], {}
    pos = start = 0
    while True:
        while pos < len(value) and value[pos] in " \t":
            pos += 1
        match = _PAIR.match(value, pos)
        if match:
            key, quoted, token = match.groups()
            key = key.lower()
            if key in params:
                return []               # each parameter may appear only once per element
            params[key] = re.sub(r"\\(.)", r"\1", quoted) if quoted is not None else token
            pos = match.end()
        # Ignore empty list elements, but keep non-empty elements without a `for` as unknown hops.
        if pos == len(value) or value[pos] == ",":
            if value[start:pos].strip(" \t"):
                nodes.append(params.get("for"))
            if pos == len(value):
                return nodes
            params = {}
            start = pos + 1
        elif value[pos] != ";":
            return []                   # malformed syntax: the chain cannot be trusted
        pos += 1


def client_ip(request, trusted_proxies, forwarded_header="X-Forwarded-For"):
    """Walk the forwarding chain from the socket peer to the first untrusted hop."""
    peer = address(request.remote)
    if peer is None:
        return request.remote

    def trusted(ip):
        return any(ip in network for network in trusted_proxies)

    if not trusted(peer):
        return str(peer)
    # Only the selected header is authoritative; other headers may have come from the client.
    fields = request.headers.getall(forwarded_header, [])
    header = forwarded_header.lower()
    if header == "forwarded":
        nodes = forwarded_nodes(fields)
    elif header == "x-forwarded-for":
        nodes = [node.strip() for field in fields for node in field.split(",")]
    elif header == "x-real-ip" and len(fields) == 1:
        nodes = [fields[0].strip()]
    else:
        return str(peer)
    for node in reversed(nodes):
        ip = node_address(node, require_brackets=header == "forwarded")
        if ip is None:
            break                       # never jump over an unknown or malformed hop
        peer = ip
        if not trusted(peer):
            break
    return str(peer)


def authenticated_user(request, header):
    """The existing username header, excluding headers that require proxy-chain validation."""
    if header and header.lower() not in {"forwarded", "x-forwarded-for", "x-real-ip"}:
        return request.headers.get(header)
    return None


async def client_name(ip):
    """A readable name for the caller: Docker's DNS answers reverse lookups with
    "<container>.<network>", so this is usually the calling container's name."""
    if ip not in _client_names:
        try:
            host = (await asyncio.to_thread(socket.gethostbyaddr, ip))[0]
            _client_names[ip] = host.split(".")[0]
        except Exception:
            _client_names[ip] = ip
    return _client_names[ip]
