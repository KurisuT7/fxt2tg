from __future__ import annotations

import asyncio
import ipaddress
import socket
import typing
from urllib.parse import SplitResult, urlsplit

import httpcore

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


class SafeAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Network backend that validates resolved IPs and connects directly to them."""

    def __init__(self, backend: httpcore.AsyncNetworkBackend) -> None:
        self._backend = backend

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if _is_ip_literal(host):
            if not is_public_ip(ipaddress.ip_address(host)):
                raise MediaURLError("Media host is not allowed")
            target_ips: tuple[str, ...] = (host,)
        else:
            target_ips = await resolve_public_ips(host, port)

        last_error: Exception | None = None
        for ip in target_ips:
            try:
                stream = await self._backend.connect_tcp(
                    host=ip,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
                continue

            peername = stream.get_extra_info("peername")
            if isinstance(peername, tuple) and peername:
                try:
                    peer_ip = ipaddress.ip_address(str(peername[0]))
                except ValueError:
                    await stream.aclose()
                    raise MediaURLError("Media host is not allowed") from None
                if not is_public_ip(peer_ip):
                    await stream.aclose()
                    raise MediaURLError("Media host is not allowed")
            return stream

        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise MediaURLError("Unsupported media URL")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)
