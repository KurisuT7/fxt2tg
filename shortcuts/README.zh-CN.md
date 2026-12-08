# 配套 iOS 快捷指令

[English](README.md)

这 4 款快捷指令用于在 iOS 系统分享面板或剪贴板中自动清理 X / Pixiv 链接的追踪参数（如 `?a=...&s=12`），并与 `fxt2tg`（或其他 Telegram 解析 Bot）联动。已编译签名的 `.shortcut` 安装包可直接从 [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest) 下载导入。

## 文件说明与导入配置

| 源文件 | 安装包下载 | 导入配置与运行保护 |
| --- | --- | --- |
| [x-silent-ingest.cherri](x-silent-ingest.cherri) | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) | 导入时直接弹窗收集你的自建 HTTPS 入库地址（如 `https://your-host/fxt2tg/ingest`）。运行前会校验地址：若留空、非 `https://` 开头或仍指向 `example.com`，会立即弹窗中止且**不会读取、询问或发送** `INGEST_TOKEN`。首次使用时弹窗输入 `INGEST_TOKEN`，仅在服务端返回 `202 Accepted`（`{"ok": true}`）后才写入本地 `Shortcuts/fxt2tg_token.txt`。入库成功保持无打扰静默完成，异常时弹窗提示原因。 |
| [x-bot-dm.cherri](x-bot-dm.cherri) | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) | 导入时弹窗填写你的解析 Bot 用户名（不带 `@`）。若留空或仍为占位符 `YourBot` / `@YourBot`，或未检测到有效链接，将弹窗提示并阻止拉起 Telegram。 |
| [x-group-bot.cherri](x-group-bot.cherri) | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) | 导入时弹窗填写你的 `@Bot用户名`。若留空或仍为占位符 `YourBot` / `@YourBot`，或未检测到有效链接，将弹窗提示并阻止拉起 Telegram。默认剥离域名前缀以阻止 Telegram 输入框弹网页预览；若配合只认完整网址的公共 Bot 使用，删掉剥离域名的两步「替换文本」动作即可。 |
| [x-clean-copy.cherri](x-clean-copy.cherri) | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) | 无需任何配置，清理 `?` / `#` 尾巴并将 `twitter.com` 统一为 `x.com` 后写入剪贴板。若分享文本或剪贴板中不含有效链接，将弹窗提示并保持原剪贴板内容不变。 |

## 安全提示与密钥重置（`x-silent-ingest.shortcut`）

- **切勿向未配置或不可信地址发送 `INGEST_TOKEN`**：如果未修改示例地址 `example.com` 或使用明文 `http://`，携带 Bearer Token 的请求会导致私有入库密钥泄露给第三方或中间人。快捷指令在读取或弹窗输入 `fxt2tg_token.txt` 之前已内置前置校验，一旦发现地址为空、非 HTTPS 或仍为 `example.com` 会立刻中止，绝不发出任何网络请求。
- **验证通过后再保存密钥**：首次运行粘贴的 `INGEST_TOKEN` 不会提前落盘，只有服务端确认 `{"ok": true}`（`202 Accepted`）后才会保存到 `Shortcuts/fxt2tg_token.txt`，空密钥或错误密钥不会被持久化。
- **输入错误或轮换密钥后的重置步骤**：当服务端返回 `unauthorized`（`401`）时，快捷指令会弹出操作菜单，选择「**清除并重新输入密钥**」即可直接删除本地 `fxt2tg_token.txt`、粘贴新密钥并立即重试当前链接（无需手动翻找文件）；如需手动处理，也可在「文件」App 的 `iCloud 云盘/Shortcuts/fxt2tg_token.txt` 中删除或修改。
- **明确错误反馈**：遇到 `invalid_link`、`not_found`、`payload_too_large`、`bad_request` 或接口不可达时均会弹窗给出对应排查提示，而 `202 Accepted` 仍保持静默完成，不打断在 X 中的浏览。

## 固定到原生分享面板

在 X 客户端里**长按**推文右下角的分享图标，可直接跳过应用内菜单唤起 iOS 原生分享面板；滑到底部点「**编辑操作…**」，将常用快捷指令加入「**个人收藏**」即可置顶一键触发。

## 从源码编译签名

安装 [Cherri](https://github.com/electrikmilk/cherri)（`v2.4.0` 或更新版本）后执行：

```bash
cherri x-clean-copy.cherri -o=x-clean-copy.shortcut -s=anyone --hubsign
```
