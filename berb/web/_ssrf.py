"""SSRF validation for URLs fetched by the web layer."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener


def check_url_ssrf(url: str) -> str | None:
    """Return an error message if *url* targets a private/internal host.

    Validates scheme (http/https only) and resolves the hostname to check
    against all RFC 1918, loopback, link-local, and reserved IP ranges
    using :func:`ipaddress.ip_address`.

    Returns ``None`` if the URL is safe to fetch.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return f"Unsupported URL scheme: {parsed.scheme}"
    hostname = parsed.hostname or ""
    if not hostname:
        return "URL has no hostname"
    # Try parsing hostname as a literal IP address first
    try:
        addrs = [ipaddress.ip_address(hostname)]
    except ValueError:
        # It's a domain name — resolve to IP
        try:
            info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
            addrs = [ipaddress.ip_address(entry[4][0]) for entry in info]
        except OSError:
            addrs = []
        if not addrs:
            # Fail closed: if we cannot resolve the hostname we cannot verify
            # it is safe to fetch.  Allowing unresolvable hosts through would
            # create a fail-open SSRF gate — an attacker could register a
            # domain whose DNS is transiently unavailable, bypassing the check.
            return f"Cannot resolve hostname (SSRF check requires successful DNS resolution): {hostname}"
    # Every address counts: the connection falls back to the next one on failure.
    if any(
        not addr.is_global  # also shared space (100.64.0.0/10): cloud metadata, VPN hosts
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast  # block ff00::/8 and 224.0.0.0/4 multicast ranges
        for addr in addrs
    ):
        return f"Blocked internal/private URL: {hostname}"
    return None


class _CheckedRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Request | None:
        blocked = check_url_ssrf(newurl)
        if blocked:
            raise URLError(f"Redirect refused by SSRF check: {blocked}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urlopen(req: Request, timeout: float) -> Any:
    """``urllib`` ``urlopen`` that also SSRF-checks every redirect target.

    The caller checks the first URL itself with :func:`check_url_ssrf`.
    """
    return build_opener(_CheckedRedirectHandler).open(req, timeout=timeout)


def is_safe_url(url: str) -> bool:
    """Return True if *url* is safe to fetch (not an internal/private address)."""
    return check_url_ssrf(url) is None
