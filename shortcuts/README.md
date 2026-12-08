# Companion iOS Shortcuts

[简体中文](README.zh-CN.md)

These four iOS Shortcuts strip tracking query parameters (`?a=...&s=12`) from shared X and Pixiv
links and integrate with an `fxt2tg` deployment or any Telegram media bot. Pre-signed `.shortcut`
bundles are published on [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest).

## Included shortcuts

| Source file | Release asset | Import-time setup & behavior |
| --- | --- | --- |
| [x-silent-ingest.cherri](x-silent-ingest.cherri) | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) | Prompts for your HTTPS ingest URL during import (for example `https://your-host/fxt2tg/ingest`). Refuses to read, prompt for, or send `INGEST_TOKEN` if the URL is empty, not `https://`, or still points to `example.com`. On first run, prompts for `INGEST_TOKEN` and saves `Shortcuts/fxt2tg_token.txt` **only after** the server returns `202 Accepted` (`{"ok": true}`). Successful captures finish silently; HTTP or network errors show an alert. |
| [x-bot-dm.cherri](x-bot-dm.cherri) | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) | Prompts for your bot's username (without `@`) during import. Blocks opening Telegram if the username is empty or still set to `YourBot`/`@YourBot`, or if no URL is found. |
| [x-group-bot.cherri](x-group-bot.cherri) | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) | Prompts for your bot's `@username` during import. Blocks opening Telegram if the username is empty or still set to `YourBot`/`@YourBot`, or if no URL is found. If using a third-party bot that requires a full `https://x.com/...` URL, remove the domain-stripping `Replace Text` actions. |
| [x-clean-copy.cherri](x-clean-copy.cherri) | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) | No setup needed. Strips query/hash tails, normalizes `twitter.com` to `x.com`, and copies to the clipboard. If the shared text or clipboard contains no URL, it shows an alert and leaves the existing clipboard untouched. |

## Security & token recovery (`x-silent-ingest.shortcut`)

- **Never send `INGEST_TOKEN` to an unconfigured or untrusted endpoint.** Sending your bearer token
  to `example.com` or over plain `http://` would expose your private ingest secret to a third party
  or network observer. `x-silent-ingest.shortcut` enforces a preflight check before reading or
  prompting for `fxt2tg_token.txt` and stops immediately if the endpoint is blank, non-HTTPS, or
  uses `example.com`.
- **Delayed token persistence.** On first run, your `INGEST_TOKEN` is only written to
  `Shortcuts/fxt2tg_token.txt` after the server confirms `{"ok": true}` (`202 Accepted`). Empty or
  rejected tokens are never saved.
- **Resetting a mistyped or rotated token.** If the server returns `unauthorized` (`401`), the
  shortcut displays an interactive prompt offering to delete the saved `fxt2tg_token.txt` and enter
  a new `INGEST_TOKEN` immediately, then retries the current link. You can also edit or delete
  `iCloud Drive/Shortcuts/fxt2tg_token.txt` manually at any time.
- **Error feedback.** Responses with `invalid_link`, `not_found`, `payload_too_large`,
  `bad_request`, or unreachable/malformed endpoints show a clear alert instead of failing silently,
  while valid `202 Accepted` requests stay non-blocking so you remain inside X.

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
