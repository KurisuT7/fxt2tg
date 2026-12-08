from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_SINGLE_LABEL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?$")
_HEX_HOST_RE = re.compile(r"^0x[0-9a-f]+$")


def _validate_bot_api_base_url(raw: str) -> str:
    url = raw.rstrip("/")
    if "?" in url or "#" in url:
        raise ValueError(
            "BOT_API_BASE_URL must not contain query parameters or fragments"
        )

    parsed = urlsplit(url)
    if parsed.scheme != "http":
        raise ValueError("BOT_API_BASE_URL must use http://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("BOT_API_BASE_URL must not contain userinfo")
    if parsed.path != "/bot":
        raise ValueError("BOT_API_BASE_URL path must be /bot")
    if parsed.netloc.endswith(":"):
        raise ValueError("BOT_API_BASE_URL has an invalid port")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("BOT_API_BASE_URL has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("BOT_API_BASE_URL port must be between 1 and 65535")

    host = parsed.hostname
    if not host:
        raise ValueError("BOT_API_BASE_URL must include a valid host")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if (
            "." in host
            or host.isdigit()
            or _HEX_HOST_RE.fullmatch(host)
            or not _SINGLE_LABEL_HOST_RE.fullmatch(host)
        ):
            raise ValueError(
                "BOT_API_BASE_URL host must be a loopback, private IP, or single-label Docker service hostname"
            ) from None
    else:
        if (
            not (ip.is_loopback or ip.is_private)
            or ip.is_unspecified
            or ip.is_link_local
            or ip.is_multicast
        ):
            raise ValueError(
                "BOT_API_BASE_URL IP must be a loopback or private network address"
            )

    return url


@dataclass(frozen=True, slots=True)
class Config:
    bot_token: str
    owner_id: int | None
    channel_username: str
    data_dir: Path
    fx_api_base: str
    bot_api_base: str | None = None
    ingest_listen: tuple[str, int] | None = None
    ingest_token: str | None = None

    @classmethod
    def from_env(cls) -> Config:
        token = os.environ.get("BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("BOT_TOKEN is required")

        owner_raw = os.environ.get("OWNER_ID", "").strip()
        owner_id: int | None = None
        if owner_raw:
            if not (owner_raw.isascii() and owner_raw.isdigit()) or int(owner_raw) <= 0:
                raise ValueError("OWNER_ID must be a positive integer")
            owner_id = int(owner_raw)

        channel = os.environ.get("CHANNEL_USERNAME", "").strip()
        if not channel:
            raise ValueError("CHANNEL_USERNAME is required")
        if not channel.startswith(("@", "-100")):
            raise ValueError("CHANNEL_USERNAME must be an @username or numeric channel ID")

        data_dir = Path(os.environ.get("DATA_DIR", "./data")).expanduser().resolve()
        api_base = os.environ.get("FX_API_BASE", "https://api.fxtwitter.com").rstrip("/")
        bot_api_raw = os.environ.get("BOT_API_BASE_URL", "").strip()
        bot_api_base = _validate_bot_api_base_url(bot_api_raw) if bot_api_raw else None

        ingest_raw = os.environ.get("INGEST_LISTEN", "").strip()
        ingest_token = os.environ.get("INGEST_TOKEN", "").strip() or None
        ingest_listen: tuple[str, int] | None = None
        if ingest_raw:
            if owner_id is None:
                raise ValueError("OWNER_ID is required when INGEST_LISTEN is set")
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
            owner_id,
            channel,
            data_dir,
            api_base,
            bot_api_base,
            ingest_listen,
            ingest_token,
        )
