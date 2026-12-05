"""URL validation before any extraction call (SEC-31).

The agent never fetches URLs itself (the extraction API does), but a URL that points inside
our network must be rejected before it leaves the container: only public `https` hosts on
port 443, no credentials, no IP tricks, and a domain whose DNS answers include any non-public
address is refused as well.
"""

from __future__ import annotations

import asyncio
import re
import socket
from collections.abc import Awaitable, Callable
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from urllib.parse import urlsplit, urlunsplit

MAX_URL_LENGTH = 2048

Resolver = Callable[[str], Awaitable[list[str]]]

_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".home.arpa",
    ".corp",
    ".private",
)
# Decimal, octal or hex IPv4 spellings that resolvers may accept (127.1, 2130706433, 0x7f...).
_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*$", re.IGNORECASE)
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_NAT64 = IPv6Network("64:ff9b::/96")


class UnsafeUrlError(ValueError):
    """The URL must not be fetched. Messages never echo the URL (it may carry secrets)."""


async def default_resolve(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return [str(info[4][0]) for info in infos]


def is_public_ip(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address):
        embedded: list[IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if ip in _NAT64:
            embedded.append(IPv4Address(int(ip) & 0xFFFFFFFF))
        if embedded:
            return all(is_public_ip(v4) for v4 in embedded)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _check_hostname(host: str) -> str:
    if _NUMERIC_HOST.match(host):
        raise UnsafeUrlError("Numeric hosts are not allowed")
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise UnsafeUrlError("Invalid host name") from None
    if len(ascii_host) > 253 or "." not in ascii_host:
        raise UnsafeUrlError("Host must be a public, fully qualified domain")
    if ascii_host in _BLOCKED_HOSTS or ascii_host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeUrlError("Internal host names are not allowed")
    if not all(_LABEL.match(label) for label in ascii_host.split(".")):
        raise UnsafeUrlError("Invalid host name")
    return ascii_host


async def validate_public_url(url: str, *, resolve: Resolver = default_resolve) -> str:
    """Return the canonical form of `url` (fragment dropped) or raise UnsafeUrlError."""
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeUrlError("URL is too long")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise UnsafeUrlError("URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeUrlError("Malformed URL") from None
    if parts.scheme.lower() != "https":
        raise UnsafeUrlError("Only https URLs are allowed")
    if "@" in parts.netloc:
        raise UnsafeUrlError("Credentials in URLs are not allowed")
    if port not in (None, 443):
        raise UnsafeUrlError("Only the default https port is allowed")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UnsafeUrlError("URL has no host")

    try:
        literal = ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if not is_public_ip(literal):
            raise UnsafeUrlError("URL points to a non-public address")
        netloc = f"[{literal}]" if isinstance(literal, IPv6Address) else str(literal)
    else:
        netloc = _check_hostname(host)
        addresses = await resolve(netloc)
        if not addresses:
            raise UnsafeUrlError("Could not resolve host")
        for raw in addresses:
            try:
                resolved = ip_address(raw.split("%", 1)[0])
            except ValueError:
                raise UnsafeUrlError("Host resolved to an invalid address") from None
            if not is_public_ip(resolved):
                raise UnsafeUrlError("Host resolves to a non-public address")

    return urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
