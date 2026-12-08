# Companion iOS Shortcuts

[简体中文](README.zh-CN.md)

These four iOS Shortcuts strip tracking query parameters (`?a=...&s=12`) from shared X and Pixiv
links and integrate with an `fxt2tg` deployment or any Telegram media bot. Pre-signed `.shortcut`
bundles are published on [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest).

## Included shortcuts

| Source file | Release asset | Configuration needed after import |
| --- | --- | --- |
| [x-silent-ingest.cherri](x-silent-ingest.cherri) | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) | Edit the final **Get Contents of URL** action to your HTTPS ingest URL (`https://example.com/fxt2tg/ingest`). On first run, paste your `INGEST_TOKEN`; it is stored locally at `Shortcuts/fxt2tg_token.txt`. |
| [x-bot-dm.cherri](x-bot-dm.cherri) | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) | Edit the first **Text** action (`YourBot`) to your bot's username without `@`. |
| [x-group-bot.cherri](x-group-bot.cherri) | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) | Edit the first **Text** action (`@YourBot`) to your bot's `@username`. If using a third-party bot that requires a full `https://x.com/...` URL, remove the domain-stripping `Replace Text` actions. |
| [x-clean-copy.cherri](x-clean-copy.cherri) | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) | None. Strips query/hash tails, normalizes `twitter.com`, embed mirrors (`fxtwitter.com`, `fixupx.com`, `vxtwitter.com`, `fixvx.com`, `phixiv.net`), and legacy Pixiv `member_illust.php` links to canonical `x.com` / `www.pixiv.net` URLs, and copies to the clipboard. |

## Tip: skip X's intermediate share menu

In the X iOS app, **long-press** the share button on a post instead of tapping it to open the
native iOS Share Sheet directly. Scroll to the bottom of the sheet, tap **Edit Actions...**, and
add your preferred shortcuts to **Favorites**.

## Building from source

Install [Cherri](https://github.com/electrikmilk/cherri) (`v2.4.0` or newer) and compile any
`.cherri` file:

```bash
cherri x-clean-copy.cherri -o=x-clean-copy.shortcut -s=anyone --hubsign
```
