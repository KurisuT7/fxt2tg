# FxT2TG

[English](README.md)

自建的 X / Pixiv 媒体解析与 Telegram 频道投稿 Bot：支持私聊干净预览、不进群的访客模式（Guest Mode）与内联模式（Inline Mode）回复，以及由管理员明确确认后静默发布到频道。仓库 [`shortcuts/`](shortcuts/) 目录同时收录配套的 [Cherri](https://cherrilang.org/) iOS 快捷指令源码，用于剥离追踪参数、生成免网页预览短串与后台静默入库。

## 准备条件

需要一台安装 Python 3.11 或更新版本、可访问 `api.telegram.org`、`api.fxtwitter.com`、`www.pixiv.net`、`i.pximg.net` 与 `api.telegra.ph` 的主机，并提前准备：

- 在 [@BotFather](https://t.me/BotFather) 创建 Bot 后取得的 `BOT_TOKEN`；
- 目标 Telegram 频道，且已将该 Bot 设为频道管理员并开启**发布消息**权限；
- 管理员本人的数字 Telegram 用户 ID（`OWNER_ID`）。Bot 启动后，任何人都可以在私聊发送 `/id` 查看自己的数字 ID。

按需在 BotFather 中开启以下附加模式：

- **Guest Mode**（BotFather 的 Bot 设置内开启）：允许白名单用户在其他私聊或群聊发送 `@bot 链接`，无需把 Bot 拉进群。多媒体访客回复与富媒体翻页（slideshow）要求 Telegram Bot API 10.3 或更新版本。
- **Inline Mode**（向 BotFather 发送 `/setinline` 开启）：允许白名单用户在聊天输入框输入 `@bot 链接`，直接点选发送媒体预览或已关闭网页预览的干净原链。

权限默认拒绝未授权访问：只有 `OWNER_ID` 和通过 `/allow <用户 ID>` 授权的白名单用户可生成私聊预览、触发访客或内联回复；只有 `OWNER_ID` 可选取单张媒体、发布到频道或管理白名单。

## 快速开始

### 1. 安装

创建虚拟环境并安装 Release 发布的通用 Wheel 包：

```bash
python3 -m venv .venv
. .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install https://github.com/KurisuT7/fxt2tg/releases/latest/download/fxt2tg-0.1.0-py3-none-any.whl
fxt2tg --version
```

`fxt2tg --version` 应输出 `0.1.0`。若从源码目录本地安装，可执行 `python -m pip install .`。

### 2. 配置并启动

复制 [.env.example](.env.example) 为 `.env`，收紧文件权限并填入三项必填配置：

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

启动服务：

```bash
set -a && . ./.env && set +a
fxt2tg
```

服务采用 Telegram long polling，不需要暴露公网入站端口。向 Bot 私聊发送一条 X 帖子链接，收到「媒体 + `❙ Source`」预览后，回复该预览发送 `/publish`，消息静默出现在目标频道即完成验证。

### 3. 使用 systemd 常驻运行（Linux）

对应 [deploy/fxt2tg.service](deploy/fxt2tg.service) 的部署步骤：

```bash
sudo useradd --system --home-dir /var/lib/fxt2tg --create-home --shell /usr/sbin/nologin fxt2tg
sudo mkdir -p /opt/fxt2tg
sudo python3 -m venv /opt/fxt2tg/.venv
sudo /opt/fxt2tg/.venv/bin/python -m pip install https://github.com/KurisuT7/fxt2tg/releases/latest/download/fxt2tg-0.1.0-py3-none-any.whl
sudo cp .env.example /etc/fxt2tg.env
sudo chmod 600 /etc/fxt2tg.env
```

编辑 `/etc/fxt2tg.env`，填入 `BOT_TOKEN`、`OWNER_ID`、`CHANNEL_USERNAME` 并设 `DATA_DIR=/var/lib/fxt2tg`，随后启用服务：

```bash
sudo cp deploy/fxt2tg.service /etc/systemd/system/fxt2tg.service
sudo systemctl daemon-reload
sudo systemctl enable --now fxt2tg.service
sudo systemctl status fxt2tg.service
```

## 使用说明

### 支持的输入格式

- 完整链接：`https://x.com/<user>/status/<id>`、`https://twitter.com/<user>/status/<id>`、`https://x.com/i/web/status/<id>`、`https://www.pixiv.net/artworks/<id>`。链接末尾的 `?a=...&s=12` 等追踪参数会自动忽略。
- 无域名短标识：`<user>/status/<id>`、`i/web/status/<id>`、`x/<id>`、`pixiv/<id>`。Telegram 客户端输入框不会将这类短串识别为网址，粘贴或发送前不会弹出网页预览卡片。

### 私聊命令

管理员（`OWNER_ID`）与白名单用户可用：

- 直接发送链接或短标识：生成仅含媒体与 `❙ Source` 的干净预览。敏感 X 帖子（`possibly_sensitive`）与 Pixiv R-18/R-18G 作品（`xRestrict > 0`）会自动添加媒体遮罩。
- `/text <链接>` 或回复已有预览发送 `/text`：生成带作者链接与原帖正文（或 Pixiv 标题及说明）的预览。
- 回复已有预览发送 `/spoiler`：生成带媒体遮罩的新预览。
- 回复已有预览发送 `/unspoiler`：生成移除媒体遮罩的新预览（用于取消误判的自动遮罩）。
- 依次回复至少两份预览发送 `/combine`，选完后单独发送 `/combine`：按选取顺序合成一份仅含媒体与来源链接的合并预览，保留各媒体原有的遮罩状态。再次回复已选预览发送 `/combine` 可移出选择；选中不足两份时单独发送 `/combine` 取消选择；回复合并预览发送 `/text` 可附上各条原文。
- `/help`：查看命令说明。
- `/id`：查看自己的 Telegram 数字用户 ID（未授权用户也可调用）。

仅管理员（`OWNER_ID`）可用：

- 回复多媒体预览发送 `/pick <序号>`：按 1 起始序号单独提取其中一项生成新预览。
- 回复预览发送 `/publish`：将该预览静默发布到频道，并保留所回复预览的遮罩状态。
- 回复预览发送 `/publish_spoiler`：静默发布并强制添加媒体遮罩。
- 回复已发布过的预览发送 `/republish`：明确重发到频道（例如手动删除频道消息后需要补发）。
- `/allow <用户 ID>`、`/revoke <用户 ID>`、`/allowlist`：按数字用户 ID 管理白名单。

### 访客模式与内联模式

- **访客模式**：在其他私聊或群聊发送 `@bot <链接>`，或在回复含链接消息时提及 `@bot`。敏感内容默认自动添加遮罩；可附加独立参数 `s`（强制添加遮罩）、`ns`（取消自动遮罩）和 `t`（附带正文），例如 `@bot s t <链接>` 或 `@bot ns t <链接>`。访客模式会先在调用者与 Bot 的私聊中静默上传媒体换取 Telegram 文件 ID，发出回复后立即清理临时消息，因此调用者须先与 Bot 建立过私聊。
- **内联模式**：在输入框输入 `@bot [s|ns] [t] <链接>`，可点选发送解析后的媒体预览，或发送已关闭网页预览的干净原帖链接。敏感内容默认自动加遮罩（加 `ns` 可取消）；需登录查看的 Pixiv R-18 作品会回退为关闭网页预览的干净链接选项。

### 排版与去重规则

- 纯文本帖展示作者、正文与 `❙ Source`；手机端估算超过约 6 行的正文自动收进可展开引用块（`<blockquote expandable>`）。
- X 长文（Article，通过原推 `/status/<id>` 链接解析）自动转换并缓存为 Telegraph 页面，在私聊预览、访客回复与频道发布中直接展示 Instant View 卡片；超长文章自动分页串联。
- X 的 GIF 按 Telegram 动画发送。不超过两行的照片与视频使用原生相册；超过两行或混有动画的多媒体自动转为 Bot API 10.3 富媒体消息（`slideshow` 翻页或 `collage`，单条最多 50 项，超出自动分条）。
- 普通 `/publish` 按来源 ID 跨重启永久去重，手动删除频道消息不会清除记录；确需重发时请使用 `/republish`。

## 可选集成

### iOS 快捷指令

编译签好名的 `.shortcut` 安装包发布在 [GitHub Releases](https://github.com/KurisuT7/fxt2tg/releases/latest)，对应的 `.cherri` 源文件位于 [`shortcuts/`](shortcuts/)：

| 快捷指令 | 用途 | 直接下载 |
| --- | --- | --- |
| `静默存到Bot` | 将分享链接后台提交给自建 HTTP 接口（`202 Accepted`），全程无需离开 X | [x-silent-ingest.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-silent-ingest.shortcut) |
| `跳Bot私聊解析` | 删追踪参数并剥掉域名后，通过 `tg://resolve` 直达指定 Bot 私聊输入框 | [x-bot-dm.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-bot-dm.shortcut) |
| `选群@Bot无预览` | 删追踪参数并转为无域名短串，拼上 `@YourBot` 后通过 `tg://msg` 拉起选群列表 | [x-group-bot.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-group-bot.shortcut) |
| `复制纯干净链接` | 清理 `?a=...&s=12` 等追踪参数并将 `twitter.com` 统一为 `x.com` 后写入剪贴板 | [x-clean-copy.shortcut](https://github.com/KurisuT7/fxt2tg/releases/latest/download/x-clean-copy.shortcut) |

导入配置与重编译方式见 [shortcuts/README.zh-CN.md](shortcuts/README.zh-CN.md)。

### 后台 HTTP 静默入库

设置 `INGEST_LISTEN=127.0.0.1:8082` 与不少于 16 位的随机 `INGEST_TOKEN`，即可在轮询之外监听本机回环 HTTP 接口；公网手机调用时请前置 Caddy 或 Nginx 等 HTTPS 反向代理：

```bash
curl -X POST http://127.0.0.1:8082/fxt2tg/ingest \
  --oauth2-bearer "$INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://x.com/example/status/1000000000000000001?s=12"}'
```

路径支持 `/ingest` 与 `/fxt2tg/ingest`。鉴权通过后立即返回 `202 Accepted`，并在后台静默将预览草稿发给 `OWNER_ID`。敏感内容默认自动加遮罩；可通过 JSON 字段 `"mode": "text"`、`"spoiler": true`/`false`（或查询参数 `?mode=text&spoiler=1`/`0`）指定或覆盖附加模式。

### 上传大于 50 MB 的视频

Telegram 云端 Bot API 的新视频上传上限为 50 MB。在同一台机器运行带 `--local` 参数的官方 Telegram Bot API 服务，并配置 `BOT_API_BASE_URL=http://127.0.0.1:8081/bot`，可将视频上限提升至 2000 MB 并按文件流上传。切换前请先阅读 [docs/local-bot-api.zh-CN.md](docs/local-bot-api.zh-CN.md) 了解云端 `logOut` 要求与 10 分钟重登冷却期。

## 环境变量说明

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BOT_TOKEN` | 无 | 必填，BotFather 生成的 Token（日志自动脱敏） |
| `OWNER_ID` | 无 | 必填，管理员的数字 Telegram 用户 ID |
| `CHANNEL_USERNAME` | 无 | 必填，目标频道 `@用户名` 或 `-100...` 数字 ID |
| `DATA_DIR` | `./data` | `fxt2tg.sqlite3` 数据库存放目录 |
| `FX_API_BASE` | `https://api.fxtwitter.com` | 兼容 FxEmbed 的解析接口根地址 |
| `BOT_API_BASE_URL` | 空 | 可选本机 Bot API 地址，须为 `http://127.0.0.1:8081/bot` |
| `INGEST_LISTEN` | 空 | 可选本机 HTTP 入库监听地址（`127.0.0.1:<端口>`） |
| `INGEST_TOKEN` | 空 | 启用 `INGEST_LISTEN` 时必填的 Bearer 密钥（至少 16 位） |

## 数据流向与使用边界

- X 帖子元数据请求 `FX_API_BASE`（默认由 [FxEmbed](https://github.com/FxEmbed/FxEmbed) 提供）；Pixiv 作品信息与原图请求 `www.pixiv.net` 和 `i.pximg.net`；X 长文在 `telegra.ph` 生成不公开列表页；预览与频道消息上传至 Telegram。
- 下载的媒体文件存放在系统临时目录，每次发送尝试结束后自动删除。`DATA_DIR/fxt2tg.sqlite3` 持久化白名单、预览草稿、消息映射、发布去重记录与 Telegraph 令牌缓存；`BOT_TOKEN` 与 `INGEST_TOKEN` 仅从环境变量读取，不写入数据库。
- 单独的 `https://x.com/i/article/<id>` 链接无法直接由上游帖子接口反查，请使用原推文的 `/status/<id>` 链接。
- Pixiv 解析保持无登录态、无状态请求；需要登录才能查看原图的 Pixiv R-18 作品会返回明确限制提示（内联模式仍提供关闭预览的干净链接选项）。
- 请勿让多个运行实例共用同一个 `BOT_TOKEN` 同时轮询。

## 参与开发与安全报告

- 开发检查与提交规范：[CONTRIBUTING.md](CONTRIBUTING.md)
- 版本更新记录：[CHANGELOG.md](CHANGELOG.md)
- 私密安全漏洞报告：[SECURITY.md](SECURITY.md)

本项目采用 [MIT License](LICENSE) 开源，与 Telegram、X、Pixiv 及 FxEmbed 无隶属或背书关系。
