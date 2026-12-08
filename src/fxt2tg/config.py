from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _require_bot_token() -> str:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("BOT_TOKEN is required")
    return token


def _parse_bot_api_base() -> str | None:
    bot_api_base = os.environ.get("BOT_API_BASE_URL", "").strip().rstrip("/") or None
    if bot_api_base and bot_api_base != "http://127.0.0.1:8081/bot":
        raise ValueError("BOT_API_BASE_URL must be http://127.0.0.1:8081/bot")
    return bot_api_base


@dataclass(frozen=True, slots=True)
class BootstrapConfig:
    bot_token: str
    bot_api_base: str | None = None

    @classmethod
    def from_env(cls) -> BootstrapConfig:
        return cls(_require_bot_token(), _parse_bot_api_base())


@dataclass(frozen=True, slots=True)
class Config:
    bot_token: str
    owner_id: int
    channel_username: str
    data_dir: Path
    fx_api_base: str
    bot_api_base: str | None = None
    ingest_listen: tuple[str, int] | None = None
    ingest_token: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        token = _require_bot_token()

        owner_raw = os.environ.get("OWNER_ID", "").strip()
        if not owner_raw.isdigit():
            raise ValueError("OWNER_ID must be a positive integer")

        channel = os.environ.get("CHANNEL_USERNAME", "").strip()
        if not channel:
            raise ValueError("CHANNEL_USERNAME is required")
        if not channel.startswith(("@", "-100")):
            raise ValueError("CHANNEL_USERNAME must be an @username or numeric channel ID")

        data_dir = Path(os.environ.get("DATA_DIR", "./data")).expanduser().resolve()
        api_base = os.environ.get("FX_API_BASE", "https://api.fxtwitter.com").rstrip("/")
        bot_api_base = _parse_bot_api_base()

        ingest_raw = os.environ.get("INGEST_LISTEN", "").strip()
        ingest_token = os.environ.get("INGEST_TOKEN", "").strip() or None
        ingest_listen: tuple[str, int] | None = None
        if ingest_raw:
            host, sep, port_raw = ingest_raw.rpartition(":")
            if not sep or host != "127.0.0.1" or not port_raw.isdigit():
                raise ValueError("INGEST_LISTEN must be 127.0.0.1:<port>")
            port = int(port_raw)
            if not 1 <= port <= 65535:
                raise ValueError("INGEST_LISTEN port must be between 1 and 65535")
            if not ingest_token or len(ingest_token) < 16:
                raise ValueError("INGEST_TOKEN (at least 16 chars) is required with INGEST_LISTEN")
            ingest_listen = (host, port)

        return cls(
            token,
            int(owner_raw),
            channel,
            data_dir,
            api_base,
            bot_api_base,
            ingest_listen,
            ingest_token,
        )
