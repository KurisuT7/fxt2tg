# 配套 iOS 快捷指令

[English](README.md)

这 4 款快捷指令用于在 iOS 系统分享面板或剪贴板中自动清理 X / Pixiv 链接的追踪参数（如 `?a=...&s=12`），并与 `fxt2tg`（或其他 Telegram 解析 Bot）联动。已编译签名的 `.shortcut` 安装包可直接从 [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest) 下载导入。

## 文件说明与导入后配置

| 源文件 | 安装包下载 | 导入后需修改项 |
| --- | --- | --- |
| [x-silent-ingest.cherri](x-silent-ingest.cherri) | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) | 编辑快捷指令末尾的「获取 URL 内容」动作，将 `https://example.com/fxt2tg/ingest` 改为你的自建 HTTPS 入库地址。首次运行时弹窗输入一次 `INGEST_TOKEN`，后续自动从本地 `Shortcuts/fxt2tg_token.txt` 静默读取。 |
| [x-bot-dm.cherri](x-bot-dm.cherri) | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) | 将顶部第一条「文本」动作里的 `YourBot` 改为你的 Bot 用户名（不带 `@`）。 |
| [x-group-bot.cherri](x-group-bot.cherri) | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) | 将顶部第一条「文本」动作里的 `@YourBot` 改为你使用的 `@Bot用户名`。默认剥离域名前缀以阻止 Telegram 输入框弹网页预览；若配合只认完整网址的公共 Bot 使用，删掉剥离域名的两步「替换文本」动作即可。 |
| [x-clean-copy.cherri](x-clean-copy.cherri) | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) | 无需改任何配置，清理 `?` / `#` 尾巴并将 `twitter.com`、常见镜像域名（`fxtwitter.com`、`fixupx.com`、`vxtwitter.com`、`fixvx.com`、`phixiv.net`）及旧版 Pixiv `member_illust.php` 链接统一为规范 `x.com` / `www.pixiv.net` 链接后写入剪贴板。 |

## 固定到原生分享面板

在 X 客户端里**长按**推文右下角的分享图标，可直接跳过应用内菜单唤起 iOS 原生分享面板；滑到底部点「**编辑操作…**」，将常用快捷指令加入「**个人收藏**」即可置顶一键触发。

## 从源码编译签名

安装 [Cherri](https://github.com/electrikmilk/cherri)（`v2.4.0` 或更新版本）后执行：

```bash
cherri x-clean-copy.cherri -o=x-clean-copy.shortcut -s=anyone --hubsign
```
