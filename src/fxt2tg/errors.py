from __future__ import annotations

from enum import StrEnum
from typing import Literal

import httpx
from telegram.error import (
    BadRequest,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)

Workflow = Literal["preview", "spoiler", "publish", "republish", "guest", "inline", "ingest"]


class FailureReason(StrEnum):
    STANDALONE_ARTICLE_URL = "standalone_article_url"
    POST_NOT_FOUND = "post_not_found"
    RATE_LIMITED = "rate_limited"
    UPSTREAM_TIMEOUT = "upstream_timeout"
    UPSTREAM_NETWORK = "upstream_network"
    UPSTREAM_INVALID_RESPONSE = "upstream_invalid_response"
    TELEGRAPH_FAILED = "telegraph_failed"
    UNSUPPORTED_UGOIRA = "unsupported_ugoira"
    UNSUPPORTED_CONTENT = "unsupported_content"
    EXTRACT_FAILED = "extract_failed"
    MEDIA_TOO_LARGE_CLOUD = "media_too_large_cloud"
    MEDIA_TOO_LARGE_PHOTO = "media_too_large_photo"
    MEDIA_TOO_LARGE_LOCAL = "media_too_large_local"
    MEDIA_DOWNLOAD_TIMEOUT = "media_download_timeout"
    MEDIA_DOWNLOAD_RATE_LIMITED = "media_download_rate_limited"
    MEDIA_DOWNLOAD_FAILED = "media_download_failed"
    MEDIA_FILE_ID_MISSING = "media_file_id_missing"
    TELEGRAM_PERMISSION_DENIED = "telegram_permission_denied"
    TELEGRAM_RATE_LIMITED = "telegram_rate_limited"
    TELEGRAM_TIMEOUT = "telegram_timeout"
    TELEGRAM_NETWORK = "telegram_network"
    TELEGRAM_BAD_REQUEST = "telegram_bad_request"
    SEND_FAILED = "send_failed"


_PERMISSION_MARKERS = (
    "not enough rights",
    "have no rights",
    "need administrator",
    "chat_admin_required",
    "chat not found",
    "bot is not a member",
    "bot was kicked",
    "bot was blocked",
    "can't initiate conversation",
)
_SIZE_MARKERS = (
    "file is too big",
    "entity too large",
    "too large",
)


def classify_error(exc: Exception) -> FailureReason:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, FailureReason):
        return reason

    if isinstance(exc, RetryAfter):
        return FailureReason.TELEGRAM_RATE_LIMITED
    if isinstance(exc, Forbidden):
        return FailureReason.TELEGRAM_PERMISSION_DENIED
    if isinstance(exc, TimedOut):
        return FailureReason.TELEGRAM_TIMEOUT
    if isinstance(exc, NetworkError):
        return FailureReason.TELEGRAM_NETWORK
    if isinstance(exc, BadRequest):
        detail = str(exc).lower()
        if any(marker in detail for marker in _PERMISSION_MARKERS):
            return FailureReason.TELEGRAM_PERMISSION_DENIED
        if any(marker in detail for marker in _SIZE_MARKERS):
            return FailureReason.MEDIA_TOO_LARGE_CLOUD
        return FailureReason.TELEGRAM_BAD_REQUEST
    if isinstance(exc, TelegramError):
        return FailureReason.SEND_FAILED

    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if status_code == 429:
            return FailureReason.MEDIA_DOWNLOAD_RATE_LIMITED
        if status_code == 404:
            return FailureReason.POST_NOT_FOUND
        return FailureReason.MEDIA_DOWNLOAD_FAILED
    if isinstance(exc, httpx.TimeoutException):
        return FailureReason.MEDIA_DOWNLOAD_TIMEOUT
    if isinstance(exc, httpx.HTTPError):
        return FailureReason.MEDIA_DOWNLOAD_FAILED

    return FailureReason.SEND_FAILED


def _base_message(reason: FailureReason, *, workflow: Workflow) -> str:
    if reason is FailureReason.TELEGRAM_PERMISSION_DENIED:
        if workflow in ("publish", "republish"):
            return "频道权限不足或目标频道不可用，请检查 Bot 是否仍是频道管理员并拥有发布消息权限。"
        if workflow in ("guest", "inline"):
            return "无法在你的私聊中暂存媒体，请先向本 bot 发送任意私聊消息（如 /start）后再试。"
        return "Telegram 拒绝了发送请求，请检查聊天权限后重试。"

    if reason is FailureReason.TELEGRAM_BAD_REQUEST:
        if workflow in ("publish", "republish"):
            return "Telegram 拒绝了频道发布请求，请检查频道配置或媒体格式后重试。"
        return "Telegram 拒绝了发送请求，媒体格式可能不受支持。"

    if reason is FailureReason.SEND_FAILED:
        if workflow == "republish":
            return "重发失败，原发布记录保留；可以重试 /republish。"
        if workflow == "publish":
            return "发布失败，没有记录为已发布，可以重试。"
        if workflow == "guest":
            return "媒体处理失败，请在 bot 私聊中重试。"
        if workflow == "inline":
            return "媒体处理失败，请改发干净链接或在 bot 私聊中重试。"
        if workflow == "spoiler":
            return "遮罩预览生成失败，媒体下载或 Telegram 上传没有成功。"
        return "预览生成失败，媒体下载或 Telegram 上传没有成功，请稍后重试。"

    messages: dict[FailureReason, str] = {
        FailureReason.STANDALONE_ARTICLE_URL: (
            "不支持单独的 X Article 链接（/i/article/...），请分享原推文的 /status/<id> 链接。"
        ),
        FailureReason.POST_NOT_FOUND: "找不到这条内容，可能已被删除、设为私密或链接无效。",
        FailureReason.RATE_LIMITED: "上游接口暂时限流，请稍后再试。",
        FailureReason.UPSTREAM_TIMEOUT: "连接上游服务超时，请稍后再试。",
        FailureReason.UPSTREAM_NETWORK: "连接上游服务失败，请稍后重试。",
        FailureReason.UPSTREAM_INVALID_RESPONSE: "上游返回了异常数据，暂时无法解析这条内容，请稍后再试。",
        FailureReason.TELEGRAPH_FAILED: "X 长文转换为 Telegraph 页面失败，请稍后重试。",
        FailureReason.UNSUPPORTED_UGOIRA: "暂不支持 Pixiv 动图（ugoira）。",
        FailureReason.UNSUPPORTED_CONTENT: "暂不支持这种内容类型。",
        FailureReason.EXTRACT_FAILED: "无法读取这条内容，请稍后重试。",
        FailureReason.MEDIA_TOO_LARGE_CLOUD: "媒体超过 Telegram 云端 Bot API 的 50 MB 上限，无法上传。",
        FailureReason.MEDIA_TOO_LARGE_PHOTO: "图片超过 50 MB 下载上限，无法上传。",
        FailureReason.MEDIA_TOO_LARGE_LOCAL: "视频超过本机 Bot API 的 2000 MB 上限，无法上传。",
        FailureReason.MEDIA_DOWNLOAD_TIMEOUT: "下载媒体超时，请稍后重试。",
        FailureReason.MEDIA_DOWNLOAD_RATE_LIMITED: "媒体服务器暂时限流，请稍后再试。",
        FailureReason.MEDIA_DOWNLOAD_FAILED: "下载媒体文件失败，请稍后重试。",
        FailureReason.MEDIA_FILE_ID_MISSING: "Telegram 未返回可复用的媒体标识，请稍后重试。",
        FailureReason.TELEGRAM_RATE_LIMITED: "Telegram 接口触发限流，请稍后再试。",
        FailureReason.TELEGRAM_TIMEOUT: "上传到 Telegram 超时，请稍后重试。",
        FailureReason.TELEGRAM_NETWORK: "连接 Telegram 失败，请稍后重试。",
    }
    return messages[reason]


def format_reason(
    reason: FailureReason,
    *,
    workflow: Workflow,
    source_url: str | None = None,
) -> str:
    base = _base_message(reason, workflow=workflow)

    if workflow == "ingest":
        prefix = f"后台入库失败：{base}"
        return f"{prefix}\n{source_url}" if source_url else prefix

    if workflow == "publish" and reason is not FailureReason.SEND_FAILED:
        return f"发布失败：{base}（没有记录为已发布，可以重试。）"

    if workflow == "republish" and reason is not FailureReason.SEND_FAILED:
        return f"重发失败：{base}（原发布记录保留，可以重试 /republish。）"

    if workflow == "spoiler" and reason is not FailureReason.SEND_FAILED:
        return f"遮罩预览生成失败：{base}"

    return base


def format_error(
    exc: Exception,
    *,
    workflow: Workflow,
    source_url: str | None = None,
) -> str:
    return format_reason(classify_error(exc), workflow=workflow, source_url=source_url)
