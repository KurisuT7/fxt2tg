# Local Telegram Bot API server (videos up to 2000 MB)

[简体中文](local-bot-api.zh-CN.md)

FxT2TG uses Telegram's cloud Bot API by default, which limits new video/animation uploads to 50 MB
and photo uploads to 10 MB. When a file exceeds the active limit (or returns `404`/`410`), FxT2TG
automatically falls back to smaller upstream variants before failing. Running the official
[telegram-bot-api](https://github.com/tdlib/telegram-bot-api) server on the same Linux host with
`--local` raises the video and animation upload limit to 2000 MB, while Telegram still enforces the
10 MB limit for photos in both cloud and local modes. FxT2TG streams uploads over multipart HTTP,
so `PrivateTmp=true` in `fxt2tg.service` does not require a shared temporary directory between the
two services.

## Prerequisites

Obtain a Telegram `api_id` and `api_hash` from **API development tools** at
[my.telegram.org](https://my.telegram.org).

## 1. Build and install `telegram-bot-api`

Build [deploy/Dockerfile.telegram-bot-api](../deploy/Dockerfile.telegram-bot-api) and install the
resulting binary to `/usr/local/bin/telegram-bot-api`:

```bash
docker build -f deploy/Dockerfile.telegram-bot-api -t local-telegram-bot-api:build .
CONTAINER_ID=$(docker create local-telegram-bot-api:build)
sudo docker cp "${CONTAINER_ID}:/usr/local/bin/telegram-bot-api" /usr/local/bin/telegram-bot-api
docker rm "${CONTAINER_ID}"
sudo chmod 0755 /usr/local/bin/telegram-bot-api
/usr/local/bin/telegram-bot-api --version
```

Create the dedicated service user, state directory, and `/etc/telegram-bot-api.env`:

```bash
sudo useradd --system --home-dir /var/lib/telegram-bot-api --create-home --shell /usr/sbin/nologin telegram-bot-api
sudo install -m 0600 -o root -g root /dev/null /etc/telegram-bot-api.env
```

Write your credentials into `/etc/telegram-bot-api.env`:

```dotenv
TELEGRAM_API_ID=your-api-id
TELEGRAM_API_HASH=your-api-hash
```

Install and start [deploy/telegram-bot-api.service](../deploy/telegram-bot-api.service):

```bash
sudo cp deploy/telegram-bot-api.service /etc/systemd/system/telegram-bot-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-bot-api.service
```

Verify that the daemon stays active and listens only on `127.0.0.1:8081`. Starting this daemon does
not affect FxT2TG until `BOT_API_BASE_URL` is configured.

## 2. Switch FxT2TG from cloud to local Bot API

1. Stop `fxt2tg.service` so cloud and local polling cannot race:
   ```bash
   sudo systemctl stop fxt2tg.service
   ```
2. Call `logOut` once against Telegram's cloud Bot API using your bot token. Telegram requires this
   call before a bot moves to a local Bot API server; do not save the token in shell history or
   logs:
   ```bash
   set -a && sudo sh -c '. /etc/fxt2tg.env && curl -fsS -X POST "https://api.telegram.org/bot${BOT_TOKEN}/logOut"' && echo
   ```
3. Add `BOT_API_BASE_URL=http://127.0.0.1:8081/bot` to `/etc/fxt2tg.env` and install the ordering
   drop-in [deploy/fxt2tg-local-api.conf](../deploy/fxt2tg-local-api.conf):
   ```bash
   sudo mkdir -p /etc/systemd/system/fxt2tg.service.d
   sudo cp deploy/fxt2tg-local-api.conf /etc/systemd/system/fxt2tg.service.d/local-api.conf
   sudo systemctl daemon-reload
   sudo systemctl start fxt2tg.service
   ```
4. Check `journalctl -u fxt2tg.service` and test both a regular link preview and a video larger
   than 50 MB in a private chat.

## Rollback notes

If `fxt2tg.service` encounters an application issue after switching, keep
`telegram-bot-api.service` running while restoring your configuration or package version. Avoid
switching back to the cloud Bot API unnecessarily: Telegram blocks cloud re-login for 10 minutes
after `logOut`, during which cloud polling will fail to receive updates. If returning to the cloud
API is required, remove `BOT_API_BASE_URL` from `/etc/fxt2tg.env`, remove
`/etc/systemd/system/fxt2tg.service.d/local-api.conf`, run `sudo systemctl daemon-reload`, and
restart `fxt2tg.service` after the cooldown window.
