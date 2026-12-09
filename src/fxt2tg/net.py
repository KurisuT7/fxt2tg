from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import SplitResult, urlsplit
from urllib.request import getproxies

X_MEDIA_HOSTS = frozenset({"pbs.twimg.com", "video.twimg.com"})
PIXIV_MEDIA_HOSTS = frozenset({"i.pximg.net"})
ALLOWED_MEDIA_HOSTS = X_MEDIA_HOSTS | PIXIV_MEDIA_HOSTS
MAX_MEDIA_REDIRECTS = 3

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class MediaURLError(ValueError):
    """Raised when a media URL, hostname, or resolved IP fails validation."""


def is_public_ip(address: IPAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def validate_media_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_MEDIA_HOSTS,
) -> SplitResult:
    if not isinstance(url, str) or not url or url != url.strip():
        raise MediaURLError("Unsupported media URL")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise MediaURLError("Unsupported media URL")

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise MediaURLError("Unsupported media URL")
    if parsed.username is not None or parsed.password is not None:
        raise MediaURLError("Unsupported media URL")
    if "\\" in parsed.netloc:
        raise MediaURLError("Unsupported media URL")

    try:
        port = parsed.port
    except ValueError as exc:
        raise MediaURLError("Unsupported media URL") from exc
    if port not in (None, 443):
        raise MediaURLError("Unsupported media URL")

    hostname = (parsed.hostname or "").lower()
    if not hostname or _is_ip_literal(hostname) or hostname not in allowed_hosts:
        raise MediaURLError("Unsupported media URL")
    return parsed


def url_origin(parsed: SplitResult) -> tuple[str, str, int]:
    return (
        parsed.scheme.lower(),
        (parsed.hostname or "").lower(),
        parsed.port or 443,
    )


def _host_matches_no_proxy(hostname: str, entry_host: str) -> bool:
    if not entry_host:
        return False
    if entry_host.startswith("."):
        return hostname.endswith(entry_host)
    return hostname == entry_host or hostname.endswith(f".{entry_host}")


def uses_environment_proxy(parsed: SplitResult) -> bool:
    """Return True when environment proxy settings apply to the parsed URL."""
    scheme = parsed.scheme.lower()
    proxies = getproxies()
    if not (proxies.get(scheme) or proxies.get("all")):
        return False

    hostname = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)

    no_proxy = proxies.get("no", "")
    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return False

        if "://" in entry:
            entry_parsed = urlsplit(entry)
            if entry_parsed.scheme not in (scheme, "all"):
                continue
            try:
                entry_port = entry_parsed.port
            except ValueError:
                continue
            if entry_port is not None and entry_port != port:
                continue
            entry_host = (entry_parsed.hostname or "").lower()
            if _host_matches_no_proxy(hostname, entry_host):
                return False
            continue

        entry_host = entry
        entry_port: int | None = None
        if ":" in entry and not entry.startswith("["):
            host_part, _, port_part = entry.rpartition(":")
            if port_part.isdigit():
                entry_host = host_part
                entry_port = int(port_part)
        if entry_port is not None and entry_port != port:
            continue
        if _host_matches_no_proxy(hostname, entry_host):
            return False

    return True


async def resolve_public_ips(hostname: str, port: int = 443) -> tuple[str, ...]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise MediaURLError("Media host could not be resolved") from exc

    resolved: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        try:
            parsed_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise MediaURLError("Media host is not allowed") from exc
        if not is_public_ip(parsed_ip):
            raise MediaURLError("Media host is not allowed")
        if raw_ip not in seen:
            seen.add(raw_ip)
            resolved.append(raw_ip)

    if not resolved:
        raise MediaURLError("Media host could not be resolved")
    return tuple(resolved)
