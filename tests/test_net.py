import ipaddress
import socket
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fxt2tg.net import (
    ALLOWED_MEDIA_HOSTS,
    MediaURLError,
    is_public_ip,
    resolve_public_ips,
    uses_environment_proxy,
    validate_media_url,
)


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

    def test_uses_environment_proxy_respects_scheme_and_no_proxy(self) -> None:
        parsed = urlsplit("https://pbs.twimg.com/media/a.jpg")

        with patch("fxt2tg.net.getproxies", return_value={}):
            self.assertFalse(uses_environment_proxy(parsed))

        with patch("fxt2tg.net.getproxies", return_value={"http": "http://127.0.0.1:7890"}):
            self.assertFalse(uses_environment_proxy(parsed))

        with patch(
            "fxt2tg.net.getproxies",
            return_value={"https": "http://127.0.0.1:7890", "no": "127.0.0.1,localhost"},
        ):
            self.assertTrue(uses_environment_proxy(parsed))

        with patch(
            "fxt2tg.net.getproxies",
            return_value={"all": "socks5://127.0.0.1:1080"},
        ):
            self.assertTrue(uses_environment_proxy(parsed))

        for no_proxy in (
            "*",
            "pbs.twimg.com",
            ".twimg.com",
            "twimg.com",
            "https://pbs.twimg.com",
            "all://twimg.com",
            "pbs.twimg.com:443",
        ):
            with self.subTest(no_proxy=no_proxy):
                with patch(
                    "fxt2tg.net.getproxies",
                    return_value={"https": "http://127.0.0.1:7890", "no": no_proxy},
                ):
                    self.assertFalse(uses_environment_proxy(parsed))

        for non_matching_no_proxy in (
            "not-twimg.com",
            "http://pbs.twimg.com",
            "pbs.twimg.com:8443",
        ):
            with self.subTest(no_proxy=non_matching_no_proxy):
                with patch(
                    "fxt2tg.net.getproxies",
                    return_value={"https": "http://127.0.0.1:7890", "no": non_matching_no_proxy},
                ):
                    self.assertTrue(uses_environment_proxy(parsed))


if __name__ == "__main__":
    unittest.main()
