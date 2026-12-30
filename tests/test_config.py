import configparser
import os
import tempfile
import unittest
from pathlib import Path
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

    def test_systemd_units_restrict_umask_and_state_directory(self) -> None:
        deploy_dir = Path(__file__).resolve().parents[1] / "deploy"
        if not deploy_dir.is_dir():
            self.skipTest("deploy directory not present")

        fxt2tg_unit = configparser.ConfigParser(interpolation=None)
        fxt2tg_unit.read(deploy_dir / "fxt2tg.service", encoding="utf-8")
        self.assertEqual(fxt2tg_unit["Service"].get("UMask"), "0077")

        bot_api_unit = configparser.ConfigParser(interpolation=None)
        bot_api_unit.read(deploy_dir / "telegram-bot-api.service", encoding="utf-8")
        self.assertEqual(bot_api_unit["Service"].get("UMask"), "0077")
        self.assertEqual(bot_api_unit["Service"].get("StateDirectory"), "telegram-bot-api")
        self.assertEqual(bot_api_unit["Service"].get("StateDirectoryMode"), "0700")


if __name__ == "__main__":
    unittest.main()
