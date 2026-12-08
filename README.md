# FxT2TG

[简体中文](README.zh-CN.md)

Self-hosted Telegram bot that extracts X and Pixiv posts into clean media previews, replies to
`@bot` mentions in Guest Mode or Inline Mode without joining groups, and publishes selected
previews silently to a Telegram channel upon explicit administrator approval. Companion
[Cherri](https://cherrilang.org/) iOS Shortcuts are included under [`shortcuts/`](shortcuts/) for
stripping tracking query parameters, sending previewless shorthand references, and queuing drafts
in the background.

Bot command replies and the bundled iOS Shortcuts use Simplified Chinese text.

## Before starting

Prepare a host running Python 3.11 or newer that can reach `api.telegram.org`, `api.fxtwitter.com`,
`www.pixiv.net`, `i.pximg.net`, and `api.telegra.ph`, along with:

- A bot token created with [@BotFather](https://t.me/BotFather).
- A target Telegram channel where the bot is an administrator with **Post Messages** permission.
- Your numeric Telegram user ID (`OWNER_ID`). Once the bot is running, any user can send `/id` to
  it in a private chat to inspect their user ID.

Optional BotFather settings depending on how you share in chats:

- **Guest Mode** (in BotFather's bot settings): lets allowlisted users mention `@bot <link>` in
  other private or group chats without adding the bot to the group. Multi-item guest replies and
  rich-message slideshows require Telegram Bot API 10.3 or newer.
- **Inline Mode** (`/setinline` in BotFather): lets allowlisted users type `@bot <link>` in the
  message input box to send either the media preview or a clean link with web preview disabled.

Access is deny-by-default. Only `OWNER_ID` and users added with `/allow <user_id>` can generate
private previews or trigger guest and inline replies. Only `OWNER_ID` can select individual media
items, publish to the channel, or manage the allowlist.

## Quick start

### 1. Install

Create a virtual environment and install the universal wheel from the latest release:

```bash
python3 -m venv .venv
. .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install https://github.com/KurisuT7/fxt2tg/releases/latest/download/fxt2tg-0.1.0-py3-none-any.whl
fxt2tg --version
```

`fxt2tg --version` prints `0.1.0`. To install from a local source checkout instead, run
`python -m pip install .`.

### 2. Configure and run

Copy [.env.example](.env.example) to `.env`, restrict permissions, and set the three required
fields:

```bash
cp .env.example .env
chmod 600 .env
```

```dotenv
BOT_TOKEN=123456789:replace-with-botfather-token
OWNER_ID=123456789
CHANNEL_USERNAME=@example_channel
DATA_DIR=./data
```

Start the bot:

```bash
set -a && . ./.env && set +a
fxt2tg
```

The bot uses Telegram long polling and requires no inbound public port. Send an X post link in a
private chat with the bot: it replies with the extracted media, a `❙ Source` link, and inline
action buttons below the preview. Tap **发布** (or reply to the preview with `/publish`) to post it
silently to `CHANNEL_USERNAME`.

### 3. Deploy with systemd (Linux)

For a persistent Linux service matching [deploy/fxt2tg.service](deploy/fxt2tg.service):

```bash
sudo useradd --system --home-dir /var/lib/fxt2tg --create-home --shell /usr/sbin/nologin fxt2tg
sudo mkdir -p /opt/fxt2tg
sudo python3 -m venv /opt/fxt2tg/.venv
sudo /opt/fxt2tg/.venv/bin/python -m pip install https://github.com/KurisuT7/fxt2tg/releases/latest/download/fxt2tg-0.1.0-py3-none-any.whl
sudo cp .env.example /etc/fxt2tg.env
sudo chmod 600 /etc/fxt2tg.env
```

Set `BOT_TOKEN`, `OWNER_ID`, `CHANNEL_USERNAME`, and `DATA_DIR=/var/lib/fxt2tg` in
`/etc/fxt2tg.env`, then enable the unit:

```bash
sudo cp deploy/fxt2tg.service /etc/systemd/system/fxt2tg.service
sudo systemctl daemon-reload
sudo systemctl enable --now fxt2tg.service
sudo systemctl status fxt2tg.service
```

## Usage

### Supported inputs

- Full URLs: `https://x.com/<user>/status/<id>`, `https://twitter.com/<user>/status/<id>`,
  `https://x.com/i/web/status/<id>`, and `https://www.pixiv.net/artworks/<id>`. Tracking query
  parameters such as `?a=...&s=12` are ignored automatically.
- Domainless shorthand: `<user>/status/<id>`, `i/web/status/<id>`, `x/<id>`, and `pixiv/<id>`.
  Because Telegram's input field does not recognize these strings as URLs, typing or pasting them
  does not trigger an automatic web-page preview box.

### Private chat controls and commands

Every private preview (including links, commands, and background HTTP ingest) attaches role-aware
inline action buttons below the message. Because Telegram's `sendMediaGroup` API does not support
inline keyboards directly, native multi-media albums include a compact companion control message
(`预览操作`) replying to the album's first item. Channel posts and Guest/Inline replies never include
inline buttons.

Available to `OWNER_ID` and allowlisted users (via inline buttons or reply-based slash commands):

- Send a link or shorthand directly: generate a clean preview (`media + ❙ Source`).
- **正文** button, `/text <link>`, or reply `/text` to an existing preview: include author link and
  original post text (or Pixiv title and description).
- **加遮罩** button or reply `/spoiler` to an existing preview: generate a copy with media spoiler
  masks.
- **合并** button (or reply `/combine` to at least two previews in order, then send `/combine` alone):
  toggle previews into the combine queue while keeping per-item spoiler masks. Once two or more
  drafts are selected, **生成合并 (N)** and **取消合并** buttons appear inline; tapping **合并** on an
  already-selected preview removes it. Tap **正文** (or reply `/text`) on a combined preview to
  include each post's text.
- `/help`: show command summary.
- `/id`: show the caller's numeric Telegram user ID (also available to unlisted users).

Available to `OWNER_ID` only:

- **选取媒体 (1-N)** button or reply `/pick <index>` to a multi-media preview (1-based): open
  numbered inline buttons (or pass an index) to create a standalone preview from a single item.
- **发布** button or reply `/publish` to a preview: post it silently to the channel, preserving any
  spoiler masks on the preview. After publishing, the keyboard updates to show **已发布** and
  **重发**.
- **遮罩发布** button or reply `/publish_spoiler` to a preview: post it silently with media spoilers
  applied.
- **重发** button (with explicit confirmation) or reply `/republish` to a previously published
  preview: explicitly post it to the channel again (for example, after deleting the earlier channel
  message manually).
- `/allow <user_id>`, `/revoke <user_id>`, `/allowlist`: manage preview access by numeric user ID.

### Guest Mode and Inline Mode

- **Guest Mode**: send `@bot <link>` in any chat, or mention `@bot` while replying to a message
  containing a link. Add standalone token `s` for media spoilers, `t` for post text, or both
  (`@bot s t <link>`). Guest Mode uploads media silently in the caller's private chat with the bot
  to obtain reusable Telegram file IDs and deletes the staging messages immediately after answering;
  the caller must already have an open private chat with the bot.
- **Inline Mode**: type `@bot [s] [t] <link>` in the chat input box to choose between sending the
  rendered media preview or sending the clean canonical URL with web preview disabled.

### Formatting and deduplication rules

- Text-only posts include author, body, and `❙ Source`. Post bodies estimated to exceed six phone
  lines are wrapped in an expandable quote (`<blockquote expandable>`).
- X long-form Articles (accessed via `/status/<id>`) are converted into Telegraph pages and cached
  in SQLite so previews, guest replies, and channel posts render Instant View cards. Oversized
  articles split across linked Telegraph pages automatically.
- X GIFs are sent as Telegram animations. Galleries fitting within two album rows use native media
  groups; galleries exceeding two rows or mixing animations use Bot API 10.3 rich messages
  (`slideshow` or `collage`, up to 50 items per message).
- `/publish` deduplicates permanently by source ID across restarts. Deleting a channel post does
  not clear this record; use `/republish` when an intentional repost is needed.

## Optional integrations

### iOS Shortcuts

Pre-signed `.shortcut` packages are attached to [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest),
and their `.cherri` sources live in [`shortcuts/`](shortcuts/):

| Shortcut | Purpose | Direct download |
| --- | --- | --- |
| `静默存到Bot` | Submit the shared link to your background HTTP ingest endpoint (`202 Accepted`) without leaving X | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) |
| `跳Bot私聊解析` | Strip tracking parameters and domain, then open the bot's private chat input box via `tg://resolve` | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) |
| `选群@Bot无预览` | Strip tracking parameters and domain, prepend `@YourBot`, and open Telegram's chat picker via `tg://msg` | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) |
| `复制纯干净链接` | Strip `?a=...&s=12` tracking parameters, normalize `twitter.com` to `x.com`, and copy to clipboard | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) |

See [shortcuts/README.md](shortcuts/README.md) for setup and recompilation instructions.

### Background HTTP ingest

Set `INGEST_LISTEN=127.0.0.1:8082` and `INGEST_TOKEN` (at least 16 characters) to start a
loopback-only HTTP endpoint alongside polling. Place an HTTPS reverse proxy (such as Caddy or
Nginx) in front of `127.0.0.1:8082` when calling it from iOS Shortcuts over the internet:

```bash
curl -X POST http://127.0.0.1:8082/fxt2tg/ingest \
  --oauth2-bearer "$INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://x.com/example/status/1000000000000000001?s=12"}'
```

Both `/ingest` and `/fxt2tg/ingest` are accepted. Valid requests return `202 Accepted` immediately
and deliver a silent preview draft to `OWNER_ID`. Pass `"mode": "text"` or `"spoiler": true` in the
JSON body (or `?mode=text&spoiler=1`) when needed.

### Videos larger than 50 MB

Telegram's cloud Bot API caps new video uploads at 50 MB. Running the official Telegram Bot API
server on the same host with `--local` and setting `BOT_API_BASE_URL=http://127.0.0.1:8081/bot`
raises the video limit to 2000 MB via streamed multipart uploads. See
[docs/local-bot-api.md](docs/local-bot-api.md) before switching, as Telegram enforces a `logOut`
step and a 10-minute cloud re-login cooldown.

## Configuration reference

| Variable | Default | Purpose |
| --- | --- | --- |
| `BOT_TOKEN` | None | Required BotFather token (redacted from logs) |
| `OWNER_ID` | None | Required numeric Telegram user ID of the administrator |
| `CHANNEL_USERNAME` | None | Required target channel (`@username` or `-100...` ID) |
| `DATA_DIR` | `./data` | Directory storing `fxt2tg.sqlite3` |
| `FX_API_BASE` | `https://api.fxtwitter.com` | FxEmbed-compatible API base URL |
| `BOT_API_BASE_URL` | Empty | Optional local Bot API URL; must be `http://127.0.0.1:8081/bot` |
| `INGEST_LISTEN` | Empty | Optional loopback HTTP listener (`127.0.0.1:<port>`) |
| `INGEST_TOKEN` | Empty | Bearer secret (>= 16 chars) required when `INGEST_LISTEN` is set |

## Data flow and limitations

- X post metadata is fetched from `FX_API_BASE` ([FxEmbed](https://github.com/FxEmbed/FxEmbed));
  Pixiv metadata and images are fetched from `www.pixiv.net` and `i.pximg.net`; X Articles create
  unlisted pages on `telegra.ph`; media previews and channel posts are uploaded to Telegram.
- Downloaded media files are written to temporary directories and deleted after each upload
  attempt. SQLite state in `DATA_DIR/fxt2tg.sqlite3` persists allowlisted user IDs, drafts,
  message mappings, publication records, and Telegraph tokens/URLs; bot and ingest tokens are read
  only from environment variables.
- Standalone `https://x.com/i/article/<id>` URLs are not resolved by the upstream status endpoint;
  share the parent `/status/<id>` post URL instead.
- Do not run multiple polling instances with the same `BOT_TOKEN`.

## Contributing and security

- Development checks and contribution rules: [CONTRIBUTING.md](CONTRIBUTING.md)
- Release history: [CHANGELOG.md](CHANGELOG.md)
- Private vulnerability reporting: [SECURITY.md](SECURITY.md)

FxT2TG is released under the [MIT License](LICENSE) and is not affiliated with or endorsed by
Telegram, X, Pixiv, or FxEmbed.
