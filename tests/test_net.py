import ipaddress
import socket
import unittest
from unittest.mock import patch

import httpcore

from fxt2tg.net import (
    ALLOWED_MEDIA_HOSTS,
    MediaURLError,
    SafeAsyncNetworkBackend,
    is_public_ip,
    resolve_public_ips,
    validate_media_url,
)


class _FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, peername: tuple[str, int] | None = None) -> None:
        self._peername = peername
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(self, *args, **kwargs):
        return self

    def get_extra_info(self, info: str):
        if info == "peername":
            return self._peername
        return None


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, peername: tuple[str, int] | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self._peername = peername
        self.last_stream: _FakeStream | None = None

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        self.calls.append((host, port))
        self.last_stream = _FakeStream(peername=self._peername or (host, port))
        return self.last_stream

    async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
        raise AssertionError("unix sockets must never be called")

    async def sleep(self, seconds: float) -> None:
        return None


class NetValidationTests(unittest.IsolatedAsyncioTestCase):
    def test_validate_media_url_accepts_allowed_https_hosts(self) -> None:
        for url in (
            "https://pbs.twimg.com/media/a.jpg?name=orig",
            "https://video.twimg.com/ext_tw_video/1/pu/vid/a.mp4",
            "https://i.pximg.net/img-original/img/a.png",
            "HTTPS://PBS.TWIMG.COM:443/media/a.jpg",
        ):
            parsed = validate_media_url(url, allowed_hosts=ALLOWED_MEDIA_HOSTS)
            self.assertEqual(parsed.scheme.lower(), "https")

    def test_validate_media_url_rejects_disallowed_schemes_userinfo_ports_and_hosts(self) -> None:
        bad_urls = [
            "http://pbs.twimg.com/media/a.jpg",
            "file:///etc/passwd",
            "ftp://pbs.twimg.com/media/a.jpg",
            "https://user:pass@pbs.twimg.com/media/a.jpg",
            "https://pbs.twimg.com@127.0.0.1/media/a.jpg",
            "https://127.0.0.1/secret.jpg",
            "https://[::1]/secret.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://pbs.twimg.com:8443/media/a.jpg",
            "https://pbs.twimg.com.evil.example/media/a.jpg",
            "https://example.com/media/a.jpg",
            "https://pbs.twimg.com/media/a.jpg\r\nX-Injected: 1",
            " https://pbs.twimg.com/media/a.jpg",
            "",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(MediaURLError) as ctx:
                    validate_media_url(url)
                self.assertNotIn("127.0.0.1", str(ctx.exception))
                self.assertNotIn("169.254.169.254", str(ctx.exception))

    def test_is_public_ip_blocks_non_public_ranges(self) -> None:
        blocked = [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fc00::1",
            "fe80::1",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.1",
        ]
        for raw in blocked:
            with self.subTest(ip=raw):
                self.assertFalse(is_public_ip(ipaddress.ip_address(raw)))

        allowed = [
            "93.184.216.34",
            "104.18.36.146",
            "2606:2800:220:1:248:1893:25c8:1946",
            "::ffff:93.184.216.34",
        ]
        for raw in allowed:
            with self.subTest(ip=raw):
                self.assertTrue(is_public_ip(ipaddress.ip_address(raw)))

    async def test_resolve_public_ips_rejects_mixed_or_non_public_records(self) -> None:
        fake_records = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        with patch("socket.getaddrinfo", return_value=fake_records):
            with self.assertRaises(MediaURLError) as ctx:
                await resolve_public_ips("pbs.twimg.com", 443)
        self.assertNotIn("127.0.0.1", str(ctx.exception))

        mapped_records = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0)),
        ]
        with patch("socket.getaddrinfo", return_value=mapped_records):
            with self.assertRaises(MediaURLError):
                await resolve_public_ips("pbs.twimg.com", 443)

    async def test_safe_network_backend_connects_to_validated_ip_and_blocks_rebinding(self) -> None:
        inner = _RecordingBackend()
        safe = SafeAsyncNetworkBackend(inner)
        public_records = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        with patch("socket.getaddrinfo", return_value=public_records):
            await safe.connect_tcp("pbs.twimg.com", 443)
        self.assertEqual(inner.calls, [("93.184.216.34", 443)])

        inner_blocked = _RecordingBackend()
        safe_blocked = SafeAsyncNetworkBackend(inner_blocked)
        rebound_records = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        ]
        with patch("socket.getaddrinfo", return_value=rebound_records):
            with self.assertRaises(MediaURLError) as ctx:
                await safe_blocked.connect_tcp("pbs.twimg.com", 443)
        self.assertEqual(inner_blocked.calls, [])
        self.assertNotIn("169.254.169.254", str(ctx.exception))

        inner_bad_peer = _RecordingBackend(peername=("127.0.0.1", 443))
        safe_bad_peer = SafeAsyncNetworkBackend(inner_bad_peer)
        with patch("socket.getaddrinfo", return_value=public_records):
            with self.assertRaises(MediaURLError):
                await safe_bad_peer.connect_tcp("pbs.twimg.com", 443)
        self.assertIsNotNone(inner_bad_peer.last_stream)
        self.assertTrue(inner_bad_peer.last_stream.closed)


if __name__ == "__main__":
    unittest.main()
