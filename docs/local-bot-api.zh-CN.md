# 本机 Telegram Bot API 服务（支持最大 2000 MB 视频）

[English](local-bot-api.md)

FxT2TG 默认连接 Telegram 云端 Bot API，新视频上传上限为 50 MB。在同一台 Linux 主机运行带 `--local` 参数的官方 [telegram-bot-api](https://github.com/tdlib/telegram-bot-api) 服务后，视频上传上限可提升至 2000 MB。FxT2TG 通过 multipart HTTP 流式传输文件，`fxt2tg.service` 开启 `PrivateTmp=true` 时无需与本地 API 服务共享临时目录。

## 前置准备

前往 [my.telegram.org](https://my.telegram.org) 的 **API development tools** 页面申请 `api_id` 与 `api_hash`。

## 1. 编译并启动 `telegram-bot-api`

使用 [deploy/Dockerfile.telegram-bot-api](../deploy/Dockerfile.telegram-bot-api) 编译二进制并安装到 `/usr/local/bin/telegram-bot-api`：

```bash
docker build -f deploy/Dockerfile.telegram-bot-api -t local-telegram-bot-api:build .
CONTAINER_ID=$(docker create local-telegram-bot-api:build)
sudo docker cp "${CONTAINER_ID}:/usr/local/bin/telegram-bot-api" /usr/local/bin/telegram-bot-api
docker rm "${CONTAINER_ID}"
sudo chmod 0755 /usr/local/bin/telegram-bot-api
/usr/local/bin/telegram-bot-api --version
```

创建专用系统用户、权限为 `0700` 的状态目录与权限为 `0600` 的环境文件 `/etc/telegram-bot-api.env`：

```bash
sudo useradd --system --home-dir /var/lib/telegram-bot-api --create-home --shell /usr/sbin/nologin telegram-bot-api
sudo chmod 0700 /var/lib/telegram-bot-api
sudo install -m 0600 -o root -g root /dev/null /etc/telegram-bot-api.env
```

在 `/etc/telegram-bot-api.env` 中填入凭据：

```dotenv
TELEGRAM_API_ID=你的api_id
TELEGRAM_API_HASH=你的api_hash
```

安装并启动 [deploy/telegram-bot-api.service](../deploy/telegram-bot-api.service)：

```bash
sudo cp deploy/telegram-bot-api.service /etc/systemd/system/telegram-bot-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-bot-api.service
```

在已有部署上升级时，也应一并收紧状态目录中既有文件的权限：

```bash
sudo chmod 0700 /var/lib/telegram-bot-api
sudo chmod -R go-rwx /var/lib/telegram-bot-api
```

确认服务保持 `active` 且仅监听 `127.0.0.1:8081`。未配置 `BOT_API_BASE_URL` 前，启动该服务不会影响正在运行的 FxT2TG。

## 2. 将 FxT2TG 切换至本机 Bot API

1. 先停止 `fxt2tg.service`，避免云端与本地同时轮询：
   ```bash
   sudo systemctl stop fxt2tg.service
   ```
2. 按 Telegram 规范对云端 Bot API 调用一次 `logOut`（切勿把 Token 打入日志或命令历史）：
   ```bash
   set -a && sudo sh -c '. /etc/fxt2tg.env && curl -fsS -X POST "https://api.telegram.org/bot${BOT_TOKEN}/logOut"' && echo
   ```
3. 在 `/etc/fxt2tg.env` 中加入 `BOT_API_BASE_URL=http://127.0.0.1:8081/bot`，并安装启动顺序约束 [deploy/fxt2tg-local-api.conf](../deploy/fxt2tg-local-api.conf)：
   ```bash
   sudo mkdir -p /etc/systemd/system/fxt2tg.service.d
   sudo cp deploy/fxt2tg-local-api.conf /etc/systemd/system/fxt2tg.service.d/local-api.conf
   sudo systemctl daemon-reload
   sudo systemctl start fxt2tg.service
   ```
4. 查看 `journalctl -u fxt2tg.service` 无异常，并在私聊分别验证普通预览与大于 50 MB 的视频上传。

## 回退说明

切换后若遇到业务配置或版本问题，保持本机 `telegram-bot-api.service` 继续运行，优先回滚 `fxt2tg` 配置或版本。Telegram 在调用云端 `logOut` 后的 10 分钟内禁止重新登录云端 Bot API；若确需退回云端接口，移除 `/etc/fxt2tg.env` 中的 `BOT_API_BASE_URL` 与 `/etc/systemd/system/fxt2tg.service.d/local-api.conf`，执行 `sudo systemctl daemon-reload`，并在冷却期结束后重启 `fxt2tg.service`。
