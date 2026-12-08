import os
import tempfile
import unittest
from unittest.mock import patch

from fxt2tg.config import Config


class ConfigTests(unittest.TestCase):
    def test_local_bot_api_requires_same_host_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env = {
                "BOT_TOKEN": "123:token",
                "OWNER_ID": "42",
                "CHANNEL_USERNAME": "@channel",
                "DATA_DIR": temp_dir,
                "BOT_API_BASE_URL": "http://127.0.0.1:8081/bot",
            }
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    Config.from_env().bot_api_base, "http://127.0.0.1:8081/bot"
                )
            env["BOT_API_BASE_URL"] = "https://api.telegram.org/bot"
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "BOT_API_BASE_URL"):
                    Config.from_env()

    def test_ingest_listen_requires_loopback_and_strong_token(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = {
                "BOT_TOKEN": "123:token",
                "OWNER_ID": "42",
                "CHANNEL_USERNAME": "@channel",
                "DATA_DIR": temp_dir,
            }
            with patch.dict(
                os.environ,
                base | {"INGEST_LISTEN": "127.0.0.1:8082", "INGEST_TOKEN": "secret-token-123456"},
                clear=True,
            ):
                cfg = Config.from_env()
                self.assertEqual(cfg.ingest_listen, ("127.0.0.1", 8082))
                self.assertEqual(cfg.ingest_token, "secret-token-123456")

            for bad_env, pattern in (
                ({"INGEST_LISTEN": "0.0.0.0:8082", "INGEST_TOKEN": "secret-token-123456"}, "INGEST_LISTEN"),
                ({"INGEST_LISTEN": "127.0.0.1:8082", "INGEST_TOKEN": "short"}, "INGEST_TOKEN"),
                ({"INGEST_LISTEN": "127.0.0.1:8082"}, "INGEST_TOKEN"),
            ):
                with patch.dict(os.environ, base | bad_env, clear=True):
                    with self.assertRaisesRegex(ValueError, pattern):
                        Config.from_env()

    def test_empty_owner_id_starts_bootstrap_mode_and_rejects_invalid_or_ingest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = {
                "BOT_TOKEN": "123:token",
                "CHANNEL_USERNAME": "@channel",
                "DATA_DIR": temp_dir,
            }
            with patch.dict(os.environ, base, clear=True):
                self.assertIsNone(Config.from_env().owner_id)

            with patch.dict(os.environ, base | {"OWNER_ID": "   "}, clear=True):
                self.assertIsNone(Config.from_env().owner_id)

            for bad_owner in ("0", "-1", "abc", "12.3"):
                with patch.dict(os.environ, base | {"OWNER_ID": bad_owner}, clear=True):
                    with self.assertRaisesRegex(ValueError, "OWNER_ID"):
                        Config.from_env()

            with patch.dict(
                os.environ,
                base | {"INGEST_LISTEN": "127.0.0.1:8082", "INGEST_TOKEN": "secret-token-123456"},
                clear=True,
            ):
                with self.assertRaisesRegex(ValueError, "OWNER_ID"):
                    Config.from_env()

    def test_bot_api_base_url_accepts_local_private_and_docker_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = {
                "BOT_TOKEN": "123:token",
                "OWNER_ID": "42",
                "CHANNEL_USERNAME": "@channel",
                "DATA_DIR": temp_dir,
            }
            valid_urls = (
                ("http://127.0.0.1:8081/bot", "http://127.0.0.1:8081/bot"),
                ("http://127.0.0.1:9000/bot/", "http://127.0.0.1:9000/bot"),
                ("http://[::1]:8081/bot", "http://[::1]:8081/bot"),
                ("http://localhost:8081/bot", "http://localhost:8081/bot"),
                ("http://10.0.0.5:8081/bot", "http://10.0.0.5:8081/bot"),
                ("http://172.17.0.2:8081/bot", "http://172.17.0.2:8081/bot"),
                ("http://192.168.1.20:8081/bot", "http://192.168.1.20:8081/bot"),
                ("http://telegram-bot-api:8081/bot", "http://telegram-bot-api:8081/bot"),
                ("http://bot_api:8081/bot", "http://bot_api:8081/bot"),
            )
            for raw, expected in valid_urls:
                with self.subTest(url=raw):
                    with patch.dict(os.environ, base | {"BOT_API_BASE_URL": raw}, clear=True):
                        self.assertEqual(Config.from_env().bot_api_base, expected)

            invalid_urls = (
                "https://127.0.0.1:8081/bot",
                "https://api.telegram.org/bot",
                "http://api.telegram.org:8081/bot",
                "http://example.com:8081/bot",
                "http://8.8.8.8:8081/bot",
                "http://0.0.0.0:8081/bot",
                "http://169.254.169.254:8081/bot",
                "http://2130706433:8081/bot",
                "http://0x7f000001:8081/bot",
                "http://127.0.0.1:8081/other",
                "http://127.0.0.1:8081/bot?foo=1",
                "http://127.0.0.1:8081/bot#frag",
                "http://user:pass@127.0.0.1:8081/bot",
                "http://127.0.0.1:0/bot",
                "http://127.0.0.1:70000/bot",
                "http://127.0.0.1:/bot",
            )
            for raw in invalid_urls:
                with self.subTest(url=raw):
                    with patch.dict(os.environ, base | {"BOT_API_BASE_URL": raw}, clear=True):
                        with self.assertRaisesRegex(ValueError, "BOT_API_BASE_URL"):
                            Config.from_env()


if __name__ == "__main__":
    unittest.main()
