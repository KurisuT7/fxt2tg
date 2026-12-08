import os
import tempfile
import unittest
from unittest.mock import patch

from fxt2tg.config import BootstrapConfig, Config


class ConfigTests(unittest.TestCase):
    def test_bootstrap_config_only_requires_bot_token_and_validates_loopback_api(self) -> None:
        with patch.dict(os.environ, {"BOT_TOKEN": "123:token"}, clear=True):
            cfg = BootstrapConfig.from_env()
            self.assertEqual(cfg.bot_token, "123:token")
            self.assertIsNone(cfg.bot_api_base)

        with patch.dict(
            os.environ,
            {"BOT_TOKEN": "123:token", "BOT_API_BASE_URL": "http://127.0.0.1:8081/bot"},
            clear=True,
        ):
            cfg = BootstrapConfig.from_env()
            self.assertEqual(cfg.bot_api_base, "http://127.0.0.1:8081/bot")

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "BOT_TOKEN"):
                BootstrapConfig.from_env()

        with patch.dict(
            os.environ,
            {"BOT_TOKEN": "123:token", "BOT_API_BASE_URL": "https://api.telegram.org/bot"},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "BOT_API_BASE_URL"):
                BootstrapConfig.from_env()

    def test_normal_config_still_requires_numeric_owner_id_and_channel(self) -> None:
        for env, pattern in (
            ({"BOT_TOKEN": "123:token", "CHANNEL_USERNAME": "@channel"}, "OWNER_ID"),
            ({"BOT_TOKEN": "123:token", "OWNER_ID": "abc", "CHANNEL_USERNAME": "@channel"}, "OWNER_ID"),
            ({"BOT_TOKEN": "123:token", "OWNER_ID": "42"}, "CHANNEL_USERNAME"),
        ):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, pattern):
                    Config.from_env()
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


if __name__ == "__main__":
    unittest.main()
