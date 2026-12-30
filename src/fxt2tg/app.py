from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx
from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    InlineQueryResult,
    InlineQueryResultArticle,
    InlineQueryResultCachedMpeg4Gif,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

from . import __version__
from .config import Config
from .extractor import (
    ExtractError,
    FxTwitterClient,
    PixivClient,
    PostReference,
    UnsupportedContentError,
    extract_post_reference,
    extract_post_references,
    find_post_references,
)
from .models import Draft, DraftMode, MediaAsset, Post
from .render import (
    article_title_and_note,
    author_line,
    media_caption,
    rich_message_blocks,
    should_use_slideshow,
    source_link,
    text_body,
    text_messages,
)
from .sender import SendError, send_draft
from .storage import Storage
from .telegraph import TelegraphClient

LOGGER = logging.getLogger("fxt2tg")
MAX_CONCURRENT_UPDATES = 16
MAX_CONCURRENT_INGEST = 4
MAX_PENDING_INGEST = 64
MAX_PREVIEW_LINKS = 5


def _utf16_offset(text: str, index: int) -> int:
    return len(text[:index].encode("utf-16-le")) // 2


def _extract_text_and_entities(
    text: str | None, entities: Sequence[object] | None
) -> list[PostReference]:
    source = text or ""
    candidates: list[tuple[int, int, int, int, PostReference]] = []
    for pos, ref in find_post_references(source):
        candidates.append((_utf16_offset(source, pos), 0, pos, 0, ref))
    if entities:
        fallback_offset = _utf16_offset(source, len(source))
        for entity_index, entity in enumerate(entities):
            if getattr(entity, "type", None) != "text_link":
                continue
            url = getattr(entity, "url", None)
            if not isinstance(url, str) or not url:
                continue
            raw_offset = getattr(entity, "offset", fallback_offset)
            offset = raw_offset if isinstance(raw_offset, int) else fallback_offset
            for match_index, ref in enumerate(extract_post_references(url)):
                candidates.append((offset, 1, entity_index, match_index, ref))
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    seen: set[PostReference] = set()
    result: list[PostReference] = []
    for _, _, _, _, ref in candidates:
        if ref not in seen:
            seen.add(ref)
            result.append(ref)
    return result


def _extract_message_references(message: object) -> list[PostReference]:
    if message is None:
        return []
    seen: set[PostReference] = set()
    result: list[PostReference] = []
    for text, entities in (
        (getattr(message, "text", None), getattr(message, "entities", None)),
        (getattr(message, "caption", None), getattr(message, "caption_entities", None)),
    ):
        for ref in _extract_text_and_entities(text, entities):
            if ref not in seen:
                seen.add(ref)
                result.append(ref)
    return result


class RedactingFormatter(logging.Formatter):
    def __init__(self, *secrets: str | None) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self._secrets = tuple(secret for secret in secrets if secret)

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        for secret in self._secrets:
            rendered = rendered.replace(secret, "[REDACTED]")
        return rendered


def configure_logging(*secrets: str | None) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(*secrets))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class FxT2TGBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.storage = Storage(config.data_dir / "fxt2tg.sqlite3")
        self.telegraph = TelegraphClient(self.storage)
        self.fx = FxTwitterClient(config.fx_api_base, telegraph=self.telegraph)
        self.pixiv = PixivClient()
        self.media_client = httpx.AsyncClient(
            timeout=httpx.Timeout(90.0),
            follow_redirects=True,
            headers={"User-Agent": f"FxT2TG/{__version__} (+Telegram bot)"},
        )
        self._ingest_server: asyncio.AbstractServer | None = None
        self._ingest_tasks: set[asyncio.Task[None]] = set()
        self._ingest_semaphore = asyncio.Semaphore(MAX_CONCURRENT_INGEST)
        self._user_locks: dict[int, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def _user_lock(self, user_id: int) -> AsyncIterator[None]:
        lock, waiters = self._user_locks.get(user_id, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._user_locks[user_id] = (lock, waiters + 1)
        try:
            async with lock:
                yield
        finally:
            current_lock, remaining = self._user_locks[user_id]
            remaining -= 1
            if remaining == 0:
                del self._user_locks[user_id]
            else:
                self._user_locks[user_id] = (current_lock, remaining)

    def authorized(self, update: Update) -> bool:
        user = update.effective_user
        chat = update.effective_chat
        return bool(
            user
            and chat
            and chat.type == "private"
            and (user.id == self.config.owner_id or self.storage.is_allowed(user.id))
        )

    def owner_only(self, update: Update) -> bool:
        user = update.effective_user
        chat = update.effective_chat
        return bool(user and chat and chat.type == "private" and user.id == self.config.owner_id)

    def replied_preview_has_spoiler(self, message: Message, draft: Draft | None = None) -> bool:
        reply = message.reply_to_message
        if reply and draft and draft.other_posts:
            # A combined preview can mix masked and unmasked media. The mapping flag
            # marks only an all-masked copy created with /spoiler.
            return self.storage.message_has_spoiler(message.chat_id, reply.message_id)
        return bool(
            reply
            and (
                getattr(reply, "has_media_spoiler", False)
                or self.storage.message_has_spoiler(message.chat_id, reply.message_id)
            )
        )

    def replied_media_spoilers(self, message: Message, draft: Draft) -> tuple[bool, ...]:
        count = sum(len(post.media) for post in draft.posts)
        if self.replied_preview_has_spoiler(message, draft):
            return (True,) * count
        return draft.media_spoilers or (False,) * count

    async def reject_if_needed(self, update: Update) -> bool:
        if self.authorized(update):
            return False
        if (
            update.effective_message
            and update.effective_chat
            and update.effective_chat.type == "private"
        ):
            await update.effective_message.reply_text("无权限。")
        return True

    async def reject_owner_if_needed(self, update: Update) -> bool:
        if self.owner_only(update):
            return False
        if (
            update.effective_message
            and update.effective_chat
            and update.effective_chat.type == "private"
        ):
            await update.effective_message.reply_text("无权限。")
        return True

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_needed(update):
            return
        await update.effective_message.reply_text(
            "发送 X 或 Pixiv 作品链接生成干净预览。\n\n"
            "/text <链接>：生成带原帖文字的预览\n"
            "/text：回复预览后生成带文字版\n"
            "/spoiler：回复预览后添加遮罩\n"
            "/combine：依次回复至少两个预览，再单独发送一次生成合并预览\n"
            "/id：查看自己的 Telegram 用户 ID\n\n"
            "在其他聊天中提及本 bot 并附上 X 或 Pixiv 链接，可获取访客预览；加 s 可添加媒体遮罩，加 t 可附带原帖文字。"
            + (
                "\n\n管理员：/pick <序号>（选取媒体）；"
                "/publish、/publish_spoiler（回复预览发布到频道）；"
                "/republish（重发已发布的内容）；"
                "/allow <用户 ID>、/revoke <用户 ID>、/allowlist"
                if self.owner_only(update)
                else ""
            )
        )

    async def show_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat and update.effective_chat.type == "private" and update.effective_user:
            await update.effective_message.reply_text(f"你的 Telegram 用户 ID：{update.effective_user.id}")

    async def guest_preview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.guest_message
        if message is None or not message.guest_query_id:
            return
        query = message.text or message.caption or ""
        # Replies to a guest answer are delivered as guest messages too; only explicit mentions are requests.
        if f"@{context.bot.username}".lower() not in query.lower():
            return
        started = time.monotonic()
        spoiler = bool(re.search(r"(?<!\S)s(?!\S)", query, re.I))
        mode: DraftMode = "text" if re.search(r"(?<!\S)t(?!\S)", query, re.I) else "clean"

        user = message.from_user
        if (
            user is None
            or message.sender_chat is not None
            or (user.id != self.config.owner_id and not self.storage.is_allowed(user.id))
        ):
            result = self._guest_notice("无权限。")
        else:
            references = _extract_message_references(message)
            if not references and message.reply_to_message:
                references = _extract_message_references(message.reply_to_message)
            reference = references[0] if references else None

            if reference is None:
                result = self._guest_notice("请提及本 bot 并附上 X 或 Pixiv 作品链接，或回复含链接的消息。")
            else:
                try:
                    client = self.fx if reference.provider == "x" else self.pixiv
                    post = await client.get_post(reference.post_id)
                except UnsupportedContentError:
                    result = self._guest_notice("暂不支持 Pixiv 动图（ugoira）。")
                except ExtractError as exc:
                    LOGGER.info("Guest extraction failed for %s:%s: %s", reference.provider, reference.post_id, exc)
                    result = self._guest_notice("无法读取这条内容。")
                else:
                    if post.media:
                        staged: list[Message] = []
                        try:
                            staged, media = await send_draft(
                                context.bot,
                                user.id,
                                Draft(0, user.id, post, "clean", "pending"),
                                silent=True,
                                spoiler=spoiler,
                                local_bot_api=bool(self.config.bot_api_base),
                                http_client=self.media_client,
                            )
                            result = self._guest_media_result(
                                post, media, mode=mode, spoiler=spoiler
                            )
                            await context.bot.answer_guest_query(message.guest_query_id, result)
                        except (TelegramError, SendError, httpx.HTTPError) as exc:
                            detail = str(exc) if isinstance(exc, TelegramError) else type(exc).__name__
                            LOGGER.warning(
                                "Guest media reply failed after %.1fs: %s",
                                time.monotonic() - started,
                                detail,
                            )
                            await self._answer_guest_notice(
                                context, message.guest_query_id, "媒体处理失败，请在 bot 私聊中重试。"
                            )
                        finally:
                            for staged_message in reversed(staged):
                                try:
                                    await context.bot.delete_message(user.id, staged_message.message_id)
                                except TelegramError as exc:
                                    LOGGER.warning(
                                        "Guest media cleanup failed for chat %s message %s: %s",
                                        user.id,
                                        staged_message.message_id,
                                        type(exc).__name__,
                                    )
                        return
                    result = self._guest_result(post, mode=mode)

        try:
            await context.bot.answer_guest_query(message.guest_query_id, result)
        except TelegramError as exc:
            LOGGER.warning("Guest reply failed: %s", type(exc).__name__)

    async def inline_preview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        inline_query = update.inline_query
        if inline_query is None:
            return
        user = inline_query.from_user
        if user is None or (
            user.id != self.config.owner_id and not self.storage.is_allowed(user.id)
        ):
            await self._answer_inline(inline_query, [])
            return

        query = inline_query.query or ""
        spoiler = bool(re.search(r"(?<!\S)s(?!\S)", query, re.I))
        mode: DraftMode = "text" if re.search(r"(?<!\S)t(?!\S)", query, re.I) else "clean"
        reference = extract_post_reference(query)
        if reference is None:
            await self._answer_inline(inline_query, [])
            return

        started = time.monotonic()
        try:
            client = self.fx if reference.provider == "x" else self.pixiv
            post = await client.get_post(reference.post_id)
        except (UnsupportedContentError, ExtractError) as exc:
            LOGGER.info(
                "Inline extraction failed for %s:%s: %s",
                reference.provider,
                reference.post_id,
                exc,
            )
            await self._answer_inline(inline_query, [])
            return

        clean_link = self._clean_link_result(post)
        if post.media:
            staged: list[Message] = []
            try:
                staged, media = await send_draft(
                    context.bot,
                    user.id,
                    Draft(0, user.id, post, "clean", "pending"),
                    silent=True,
                    spoiler=spoiler,
                    local_bot_api=bool(self.config.bot_api_base),
                    http_client=self.media_client,
                )
                media_result = self._guest_media_result(
                    post, media, mode=mode, spoiler=spoiler
                )
                await self._answer_inline(inline_query, [media_result, clean_link])
            except (TelegramError, SendError, httpx.HTTPError) as exc:
                detail = str(exc) if isinstance(exc, TelegramError) else type(exc).__name__
                LOGGER.warning(
                    "Inline media reply failed after %.1fs: %s",
                    time.monotonic() - started,
                    detail,
                )
                await self._answer_inline(inline_query, [clean_link])
            finally:
                for staged_message in reversed(staged):
                    try:
                        await context.bot.delete_message(user.id, staged_message.message_id)
                    except TelegramError as exc:
                        LOGGER.warning(
                            "Inline media cleanup failed for chat %s message %s: %s",
                            user.id,
                            staged_message.message_id,
                            type(exc).__name__,
                        )
            return

        await self._answer_inline(inline_query, [self._guest_result(post, mode=mode), clean_link])

    @staticmethod
    async def _answer_inline(inline_query, results: list[InlineQueryResult]) -> None:
        try:
            await inline_query.answer(results, cache_time=0, is_personal=True)
        except TelegramError as exc:
            LOGGER.warning("Inline reply failed: %s", type(exc).__name__)

    @staticmethod
    def _clean_link_result(post: Post) -> InlineQueryResultArticle:
        return InlineQueryResultArticle(
            id=f"link:{post.status_id}",
            title="仅发干净链接（关闭预览）",
            description=post.source_url,
            input_message_content=InputTextMessageContent(
                post.source_url,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
        )

    async def _answer_guest_notice(
        self, context: ContextTypes.DEFAULT_TYPE, query_id: str, text: str
    ) -> None:
        try:
            await context.bot.answer_guest_query(query_id, self._guest_notice(text))
        except TelegramError as exc:
            LOGGER.warning("Guest notice failed: %s", type(exc).__name__)

    @staticmethod
    def _guest_notice(text: str) -> InlineQueryResultArticle:
        return InlineQueryResultArticle(
            id="notice",
            title=text,
            input_message_content=InputTextMessageContent(
                text,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
        )

    @staticmethod
    def _guest_result(post: Post, *, mode: DraftMode = "clean") -> InlineQueryResultArticle:
        if post.article_url:
            title, note = article_title_and_note(post)
            rendered_post = post
            if mode == "text" and len(note) > 3000:
                rendered_post = replace(post, text=f"{title}\n\n{note[:3000]}…")
            message_text = text_messages(rendered_post, include_source=True, mode=mode)[0]
            return InlineQueryResultArticle(
                id=post.status_id,
                title=title,
                description=note[:100] or post.article_url,
                input_message_content=InputTextMessageContent(
                    message_text,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(url=post.article_url),
                ),
            )

        parts = [author_line(post)]
        if post.text:
            body = post.text[:3000]
            if len(post.text) > 3000:
                body += "…"
            parts.append(text_body(body))
        parts.append(source_link(post))
        return InlineQueryResultArticle(
            id=post.status_id,
            title=post.author_name or post.author_handle or "作品预览",
            description=post.text[:100] or post.source_url,
            input_message_content=InputTextMessageContent(
                "\n\n".join(parts),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
        )

    @staticmethod
    def _guest_media_result(
        post: Post,
        media: tuple[MediaAsset, ...],
        *,
        mode: DraftMode = "clean",
        spoiler: bool = False,
    ) -> InlineQueryResult:
        if len(media) != len(post.media) or any(not item.file_id for item in media):
            raise SendError("Guest media has no reusable Telegram file IDs")

        text_before, caption = media_caption(post, mode)
        if len(media) == 1 and not spoiler and text_before is None:
            item = media[0]
            if item.kind == "photo":
                return InlineQueryResultCachedPhoto(
                    id=post.status_id, photo_file_id=item.file_id,
                    caption=caption, parse_mode=ParseMode.HTML,
                )
            if item.kind == "video":
                return InlineQueryResultCachedVideo(
                    id=post.status_id, video_file_id=item.file_id,
                    title=post.author_name or "视频预览",
                    caption=caption, parse_mode=ParseMode.HTML,
                )
            return InlineQueryResultCachedMpeg4Gif(
                id=post.status_id, mpeg4_file_id=item.file_id,
                caption=caption, parse_mode=ParseMode.HTML,
            )

        payloads: list[dict[str, object]] = []
        for item in media:
            payload: dict[str, object] = {"type": item.kind, "media": item.file_id}
            if spoiler:
                payload["has_spoiler"] = True
            payloads.append(payload)
        blocks = rich_message_blocks(
            (post,), mode, payloads, slideshow=should_use_slideshow(media)
        )
        return InlineQueryResultArticle(
            id=post.status_id,
            title=post.author_name or "作品预览",
            # PTB 22.8 supports guest queries but does not model Bot API 10.3 rich content.
            input_message_content={"rich_message": {"blocks": blocks}},
        )

    async def manage_access(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_owner_if_needed(update):
            return

        message = update.effective_message
        command = message.text.split()[0].split("@", 1)[0].lower()
        if command == "/allowlist":
            users = self.storage.allowed_users()
            await message.reply_text(
                "管理员：" + str(self.config.owner_id) + "\n白名单："
                + ("\n" + "\n".join(str(user_id) for user_id in users) if users else "空")
            )
            return

        if (
            len(context.args) != 1
            or not context.args[0].isascii()
            or not context.args[0].isdigit()
            or len(context.args[0]) > 19
        ):
            await message.reply_text(f"用法：{command} <Telegram 用户 ID>。对方可向 bot 发送 /id 查看。")
            return
        user_id = int(context.args[0])
        if user_id <= 0 or user_id > 2**63 - 1:
            await message.reply_text("请输入有效的 Telegram 用户 ID。")
            return
        if user_id == self.config.owner_id:
            await message.reply_text("管理员权限由 OWNER_ID 配置，不能在白名单中修改。")
            return

        if command == "/allow":
            added = self.storage.allow_user(user_id)
            await message.reply_text(f"{user_id} " + ("已加入白名单。" if added else "已在白名单中。"))
        else:
            removed = self.storage.revoke_user(user_id)
            await message.reply_text(f"{user_id} " + ("已移出白名单。" if removed else "不在白名单中。"))

    async def preview_link(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_needed(update):
            return
        references = _extract_message_references(update.effective_message)
        await self._preview_references(update, context, references, "clean")

    async def text_preview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_needed(update):
            return

        message = update.effective_message
        reply = message.reply_to_message
        if reply:
            source = self.storage.find_by_message(message.chat_id, reply.message_id)
            if source and source.owner_id == update.effective_user.id:
                combined_options = (
                    {"other_posts": source.other_posts, "media_spoilers": source.media_spoilers}
                    if source.other_posts
                    else {}
                )
                await self._create_and_send(
                    update,
                    context,
                    source.post,
                    "text",
                    spoiler=self.replied_preview_has_spoiler(message, source),
                    **combined_options,
                )
                return

        references = _extract_message_references(message)
        command_text = " ".join(context.args)
        if command_text:
            for ref in extract_post_references(command_text):
                if ref not in references:
                    references.append(ref)
        if not references and reply is not None:
            references = _extract_message_references(reply)
        if not references:
            await message.reply_text("请在命令后附 X 或 Pixiv 作品链接，或回复一个预览发送 /text。")
            return
        await self._preview_references(update, context, references, "text")

    async def pick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_owner_if_needed(update):
            return

        message = update.effective_message
        reply = message.reply_to_message
        if not reply:
            await message.reply_text("请回复多媒体预览，再发送 /pick <序号>。")
            return

        draft = self.storage.find_by_message(message.chat_id, reply.message_id)
        if draft is None or draft.owner_id != update.effective_user.id:
            await message.reply_text("这不是可选取媒体的预览。")
            return
        media = [(post, asset) for post in draft.posts for asset in post.media]
        if len(media) < 2:
            await message.reply_text("这条预览没有多个媒体，无需选取。")
            return
        if len(context.args) != 1 or not context.args[0].isdigit():
            await message.reply_text(f"请输入 1 到 {len(media)} 之间的序号。")
            return

        index = int(context.args[0])
        if not 1 <= index <= len(media):
            await message.reply_text(f"请输入 1 到 {len(media)} 之间的序号。")
            return

        source_post, asset = media[index - 1]
        selected_post = replace(source_post, media=(asset,))
        await self._create_and_send(
            update,
            context,
            selected_post,
            draft.mode,
            spoiler=self.replied_media_spoilers(message, draft)[index - 1],
        )

    async def combine(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_needed(update):
            return

        async with self._user_lock(update.effective_user.id):
            message = update.effective_message
            reply = message.reply_to_message
            selected = self.storage.get_combine_selection(update.effective_user.id)
            if not reply:
                if len(selected) < 2:
                    if selected:
                        self.storage.clear_combine_selection(update.effective_user.id)
                        await message.reply_text("已取消合并选择。")
                    else:
                        await message.reply_text(
                            "请依次回复至少两个预览发送 /combine，选完后直接发送 /combine 生成预览。"
                        )
                    return

                posts = tuple(post for draft, _ in selected for post in draft.posts)
                media_spoilers = tuple(mask for _, masks in selected for mask in masks)
                if any(self.storage.published_for_draft(draft) for draft, _ in selected):
                    await message.reply_text("所选内容已有发布记录，请移除后再生成合并预览。")
                    return
                created = await self._create_and_send(
                    update,
                    context,
                    posts[0],
                    "clean",
                    other_posts=posts[1:],
                    media_spoilers=media_spoilers,
                )
                if created:
                    self.storage.clear_combine_selection(update.effective_user.id)
                return

            draft = self.storage.find_by_message(message.chat_id, reply.message_id)
            if draft is None or draft.owner_id != update.effective_user.id:
                await message.reply_text("这不是可合并的预览。")
                return

            if any(item.id == draft.id for item, _ in selected):
                selected = [(item, masks) for item, masks in selected if item.id != draft.id]
                self.storage.set_combine_selection(update.effective_user.id, selected)
                await message.reply_text(f"已移除这份预览，当前选中 {len(selected)} 份。")
                return
            statuses = {post.status_id for item, _ in selected for post in item.posts}
            if any(post.status_id in statuses for post in draft.posts):
                await message.reply_text("这份预览与已选内容包含相同来源，请选择不同的内容。")
                return
            if self.storage.published_for_draft(draft):
                await message.reply_text("所选内容已有发布记录，无法合并为新的待发布投稿。")
                return
            selected.append((draft, self.replied_media_spoilers(message, draft)))
            self.storage.set_combine_selection(update.effective_user.id, selected)
            await message.reply_text(
                f"已选中 {len(selected)} 份预览。继续回复其他预览发送 /combine；"
                "选完后直接发送 /combine 生成合并预览。"
            )

    async def publish(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._publish(update, context, spoiler=False, command="/publish")

    async def publish_spoiler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._publish(update, context, spoiler=True, command="/publish_spoiler")

    async def republish(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._publish(update, context, spoiler=False, command="/republish", repeat=True)

    async def spoiler(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self.reject_if_needed(update):
            return
        message = update.effective_message
        reply = message.reply_to_message
        if not reply:
            await message.reply_text("请回复要添加遮罩的预览，再发送 /spoiler。")
            return

        draft = self.storage.find_by_message(message.chat_id, reply.message_id)
        if draft is None or draft.owner_id != update.effective_user.id:
            await message.reply_text("这不是可添加遮罩的预览。")
            return
        if not any(post.media for post in draft.posts):
            await message.reply_text("这条预览没有媒体，无法添加遮罩。")
            return

        try:
            sent, cached_media = await send_draft(
                context.bot,
                message.chat_id,
                draft,
                spoiler=True,
                local_bot_api=bool(self.config.bot_api_base),
                http_client=self.media_client,
            )
        except (TelegramError, SendError, httpx.HTTPError) as exc:
            LOGGER.warning(
                "Spoiler preview failed for draft %s: %s", draft.id, type(exc).__name__
            )
            await message.reply_text("遮罩预览生成失败，媒体下载或 Telegram 上传没有成功。")
            return

        draft = self.storage.update_media(draft.id, cached_media)
        self.storage.map_messages(
            draft.id, message.chat_id, [item.message_id for item in sent], spoiler=True
        )

    async def _publish(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        spoiler: bool,
        command: str,
        repeat: bool = False,
    ) -> None:
        if await self.reject_owner_if_needed(update):
            return
        async with self._user_lock(update.effective_user.id):
            message = update.effective_message
            reply = message.reply_to_message
            if not reply:
                await message.reply_text(f"请回复你要发布的预览，再发送 {command}。")
                return

            draft = self.storage.find_by_message(message.chat_id, reply.message_id)
            if draft is None or draft.owner_id != update.effective_user.id:
                await message.reply_text("这不是可发布的预览。")
                return

            published = self.storage.published_for_draft(draft, exact=repeat)
            if repeat:
                if published is None:
                    await message.reply_text("这条内容尚未发布，请使用 /publish。")
                    return
            else:
                if published:
                    await message.reply_text(
                        "这条内容已经发布过；如需重发，请回复预览发送 /republish。"
                    )
                    return
                if not self.storage.claim_publish(draft.id):
                    await message.reply_text("这条内容正在发布，或已经发布过。")
                    return

            has_spoiler = spoiler or self.replied_preview_has_spoiler(message, draft)

            try:
                sent, _ = await send_draft(
                    context.bot,
                    self.config.channel_username,
                    draft,
                    silent=True,
                    spoiler=has_spoiler,
                    local_bot_api=bool(self.config.bot_api_base),
                    http_client=self.media_client,
                )
            except (TelegramError, SendError, httpx.HTTPError) as exc:
                if not repeat:
                    self.storage.publish_failed(draft.id)
                LOGGER.warning("Publish failed for draft %s: %s", draft.id, type(exc).__name__)
                await message.reply_text(
                    "重发失败，原发布记录保留；可以重试 /republish。"
                    if repeat
                    else "发布失败，频道权限或媒体上传可能有问题；没有记录为已发布，可以重试。"
                )
                return

            channel_ids = [item.message_id for item in sent]
            if repeat:
                self.storage.record_republication(draft.id, channel_ids, spoiler=has_spoiler)
            else:
                self.storage.publish_succeeded(draft.id, channel_ids)

    async def _preview_references(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        references: Sequence[PostReference],
        mode: DraftMode,
    ) -> None:
        if not references:
            await update.effective_message.reply_text("没有找到有效的 X 或 Pixiv 作品链接。")
            return
        selected = list(references[:MAX_PREVIEW_LINKS])
        skipped = len(references) - len(selected)
        multi = len(selected) > 1
        for reference in selected:
            try:
                client = self.fx if reference.provider == "x" else self.pixiv
                post = await client.get_post(reference.post_id)
            except UnsupportedContentError as exc:
                LOGGER.info(
                    "Unsupported content for %s:%s: %s",
                    reference.provider,
                    reference.post_id,
                    str(exc),
                )
                notice = (
                    f"暂不支持 Pixiv 动图（ugoira）（{reference.provider}:{reference.post_id}）。"
                    if multi
                    else "暂不支持 Pixiv 动图（ugoira）。"
                )
                await update.effective_message.reply_text(notice)
                continue
            except ExtractError as exc:
                LOGGER.info(
                    "Post extraction failed for %s:%s: %s",
                    reference.provider,
                    reference.post_id,
                    str(exc),
                )
                notice = (
                    f"无法读取这条内容（{reference.provider}:{reference.post_id}）。"
                    if multi
                    else "无法读取这条内容。"
                )
                await update.effective_message.reply_text(notice)
                continue
            await self._create_and_send(update, context, post, mode)
        if skipped > 0:
            await update.effective_message.reply_text(
                f"单条消息最多同时解析 {MAX_PREVIEW_LINKS} 个链接，其余 {skipped} 个已跳过。"
            )

    async def _create_and_send(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        post: Post,
        mode: DraftMode,
        *,
        spoiler: bool = False,
        other_posts: tuple[Post, ...] = (),
        media_spoilers: tuple[bool, ...] = (),
    ) -> bool:
        draft = self.storage.create_draft(
            update.effective_user.id,
            post,
            mode,
            other_posts=other_posts,
            media_spoilers=media_spoilers,
        )
        try:
            sent, cached_media = await send_draft(
                context.bot,
                update.effective_chat.id,
                draft,
                spoiler=spoiler,
                local_bot_api=bool(self.config.bot_api_base),
                http_client=self.media_client,
            )
        except (TelegramError, SendError, httpx.HTTPError) as exc:
            self.storage.delete_pending_draft(draft.id)
            LOGGER.warning("Preview failed for draft %s: %s", draft.id, type(exc).__name__)
            await update.effective_message.reply_text("预览生成失败，媒体下载或 Telegram 上传没有成功。")
            return False
        draft = self.storage.update_media(draft.id, cached_media)
        self.storage.map_messages(
            draft.id,
            update.effective_chat.id,
            [item.message_id for item in sent],
            spoiler=spoiler,
        )
        return True

    async def post_init(self, application: Application) -> None:
        commands = [
            BotCommand("text", "生成带原帖文字的预览"),
            BotCommand("spoiler", "回复预览并添加遮罩"),
            BotCommand("combine", "选取至少两个预览并组合"),
        ]
        await application.bot.set_my_commands(commands)
        await application.bot.set_my_commands(
            commands + [
                BotCommand("pick", "回复多媒体预览并选取一项"),
                BotCommand("publish", "回复预览并静默发布到频道"),
                BotCommand("publish_spoiler", "回复预览并加遮罩发布"),
                BotCommand("republish", "回复预览并重发已发布内容"),
                BotCommand("allow", "授权 Telegram 用户 ID"),
                BotCommand("revoke", "撤销 Telegram 用户权限"),
                BotCommand("allowlist", "查看白名单"),
                BotCommand("id", "查看自己的 Telegram 用户 ID"),
                BotCommand("help", "查看使用方法"),
            ],
            scope=BotCommandScopeChat(chat_id=self.config.owner_id),
        )
        identity = await application.bot.get_me()
        expected_id = int(self.config.bot_token.split(":", 1)[0])
        if identity.id != expected_id:
            raise RuntimeError("BOT_TOKEN does not belong to the expected bot")
        if self.config.ingest_listen:
            await self.start_ingest_server(application.bot)
        LOGGER.info("Bot started as @%s", identity.username)

    async def start_ingest_server(self, bot: Bot) -> None:
        assert self.config.ingest_listen is not None
        host, port = self.config.ingest_listen
        self._ingest_server = await asyncio.start_server(
            lambda reader, writer: self._handle_ingest_connection(bot, reader, writer),
            host=host,
            port=port,
        )
        LOGGER.info("Ingest HTTP endpoint listening on %s:%s", host, port)

    async def _handle_ingest_connection(
        self, bot: Bot, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            lines = head[:-4].decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) < 2:
                await self._write_http(writer, 400, {"ok": False, "error": "bad_request"})
                return
            method, raw_target = parts[0].upper(), parts[1]
            parsed_target = urlsplit(raw_target)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()

            if method != "POST" or parsed_target.path not in ("/ingest", "/fxt2tg/ingest"):
                await self._write_http(writer, 404, {"ok": False, "error": "not_found"})
                return

            auth = headers.get("authorization", "")
            token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
            if not self.config.ingest_token or not hmac.compare_digest(
                token.encode("utf-8"), self.config.ingest_token.encode("utf-8")
            ):
                await self._write_http(writer, 401, {"ok": False, "error": "unauthorized"})
                return

            length_raw = headers.get("content-length", "0")
            if not length_raw.isdigit() or int(length_raw) > 16384:
                await self._write_http(writer, 413, {"ok": False, "error": "payload_too_large"})
                return
            body_bytes = await asyncio.wait_for(
                reader.readexactly(int(length_raw)), timeout=5.0
            )
            text, mode, spoiler = self._parse_ingest_request(
                body_bytes.decode("utf-8", "replace"),
                headers.get("content-type", ""),
                parsed_target.query,
            )
            references = extract_post_references(text)
            if not references:
                await self._write_http(writer, 400, {"ok": False, "error": "invalid_link"})
                return
            if len(self._ingest_tasks) >= MAX_PENDING_INGEST:
                await self._write_http(writer, 429, {"ok": False, "error": "too_many_requests"})
                return

            selected = references[:MAX_PREVIEW_LINKS]
            skipped = len(references) - len(selected)
            if len(selected) == 1:
                coro = self.ingest_to_owner(bot, selected[0], mode=mode, spoiler=spoiler)
            else:
                coro = self._ingest_many_to_owner(
                    bot, selected, mode=mode, spoiler=spoiler, skipped=skipped
                )
            task = asyncio.create_task(coro)
            self._ingest_tasks.add(task)
            task.add_done_callback(self._ingest_tasks.discard)
            response_payload: dict[str, object] = {
                "ok": True,
                "provider": selected[0].provider,
                "post_id": selected[0].post_id,
            }
            if len(selected) > 1 or skipped > 0:
                response_payload["items"] = [
                    {"provider": item.provider, "post_id": item.post_id} for item in selected
                ]
                if skipped > 0:
                    response_payload["skipped"] = skipped
            await self._write_http(writer, 202, response_payload)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            await self._write_http(writer, 400, {"ok": False, "error": "bad_request"})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    @staticmethod
    def _parse_ingest_request(
        raw_body: str, content_type: str, query_string: str
    ) -> tuple[str, DraftMode, bool]:
        params = parse_qs(query_string)
        mode: DraftMode = "text" if params.get("mode") == ["text"] else "clean"
        spoiler = params.get("spoiler") in (["1"], ["true"])
        text = raw_body
        if content_type.lower().startswith("application/json") and raw_body.strip():
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                raise ValueError("JSON payload must be an object")
            text = str(payload.get("url") or payload.get("text") or "")
            if payload.get("mode") == "text":
                mode = "text"
            if payload.get("spoiler") is True:
                spoiler = True
        if re.search(r"(?<!\S)t(?!\S)", text, re.I):
            mode = "text"
        if re.search(r"(?<!\S)s(?!\S)", text, re.I):
            spoiler = True
        return text, mode, spoiler

    @staticmethod
    async def _write_http(
        writer: asyncio.StreamWriter, status: int, payload: dict[str, object]
    ) -> None:
        reasons = {
            202: "Accepted",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            413: "Payload Too Large",
            429: "Too Many Requests",
        }
        body = json.dumps(payload).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} {reasons.get(status, 'OK')}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + body)
        try:
            await writer.drain()
        except OSError:
            pass

    async def _ingest_many_to_owner(
        self,
        bot: Bot,
        references: Sequence[PostReference],
        *,
        mode: DraftMode = "clean",
        spoiler: bool = False,
        skipped: int = 0,
    ) -> None:
        for reference in references:
            await self.ingest_to_owner(bot, reference, mode=mode, spoiler=spoiler)
        if skipped > 0:
            try:
                await bot.send_message(
                    self.config.owner_id,
                    f"单次请求最多同时解析 {MAX_PREVIEW_LINKS} 个链接，其余 {skipped} 个已跳过。",
                    disable_notification=True,
                )
            except TelegramError:
                pass

    async def ingest_to_owner(
        self,
        bot: Bot,
        reference: PostReference,
        *,
        mode: DraftMode = "clean",
        spoiler: bool = False,
    ) -> None:
        async with self._ingest_semaphore:
            owner_id = self.config.owner_id
            try:
                client = self.fx if reference.provider == "x" else self.pixiv
                post = await client.get_post(reference.post_id)
            except UnsupportedContentError:
                try:
                    await bot.send_message(
                        owner_id, "暂不支持 Pixiv 动图（ugoira）。", disable_notification=True
                    )
                except TelegramError:
                    pass
                return
            except ExtractError as exc:
                LOGGER.info(
                    "Ingest extraction failed for %s:%s: %s",
                    reference.provider,
                    reference.post_id,
                    exc,
                )
                try:
                    await bot.send_message(
                        owner_id,
                        f"无法读取这条内容（{reference.provider}:{reference.post_id}）。",
                        disable_notification=True,
                    )
                except TelegramError:
                    pass
                return

            draft = self.storage.create_draft(owner_id, post, mode)
            try:
                sent, cached_media = await send_draft(
                    bot,
                    owner_id,
                    draft,
                    silent=True,
                    spoiler=spoiler,
                    local_bot_api=bool(self.config.bot_api_base),
                    http_client=self.media_client,
                )
            except (TelegramError, SendError, httpx.HTTPError) as exc:
                self.storage.delete_pending_draft(draft.id)
                LOGGER.warning("Ingest preview failed for draft %s: %s", draft.id, type(exc).__name__)
                try:
                    await bot.send_message(
                        owner_id,
                        "预览生成失败，媒体下载或 Telegram 上传没有成功。",
                        disable_notification=True,
                    )
                except TelegramError:
                    pass
                return
            draft = self.storage.update_media(draft.id, cached_media)
            self.storage.map_messages(
                draft.id,
                owner_id,
                [item.message_id for item in sent],
                spoiler=spoiler,
            )

    async def post_shutdown(self, application: Application) -> None:
        if self._ingest_server is not None:
            self._ingest_server.close()
            await self._ingest_server.wait_closed()
            self._ingest_server = None
        if self._ingest_tasks:
            await asyncio.gather(*tuple(self._ingest_tasks), return_exceptions=True)
        await self.media_client.aclose()
        await self.fx.close()
        await self.pixiv.close()
        await self.telegraph.close()
        self.storage.close()


def build_application(config: Config) -> Application:
    service = FxT2TGBot(config)
    builder = ApplicationBuilder().token(config.bot_token)
    if config.bot_api_base:
        # Keep PTB's local_mode off: the separate service cannot read our PrivateTmp paths.
        builder = builder.base_url(config.bot_api_base)
    application = (
        builder.concurrent_updates(MAX_CONCURRENT_UPDATES)
        .media_write_timeout(180.0)
        .read_timeout(600.0 if config.bot_api_base else 60.0)
        .post_init(service.post_init)
        .post_shutdown(service.post_shutdown)
        .build()
    )
    application.add_handler(MessageHandler(filters.UpdateType.GUEST_MESSAGE, service.guest_preview))
    application.add_handler(InlineQueryHandler(service.inline_preview))
    application.add_handler(CommandHandler(["start", "help"], service.start))
    application.add_handler(CommandHandler("id", service.show_id))
    application.add_handler(CommandHandler(["allow", "revoke", "allowlist"], service.manage_access))
    application.add_handler(CommandHandler("text", service.text_preview))
    application.add_handler(CommandHandler("pick", service.pick))
    application.add_handler(CommandHandler("combine", service.combine))
    application.add_handler(CommandHandler("publish_spoiler", service.publish_spoiler))
    application.add_handler(CommandHandler("republish", service.republish))
    application.add_handler(CommandHandler("spoiler", service.spoiler))
    application.add_handler(CommandHandler("publish", service.publish))
    application.add_handler(
        MessageHandler(
            (filters.TEXT & ~filters.COMMAND) | filters.CAPTION,
            service.preview_link,
        )
    )
    return application


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="fxt2tg",
        description="Telegram bot for X and Pixiv media previews, guest replies, and channel publishing.",
    )
    parser.add_argument("-V", "--version", action="version", version=__version__)
    parser.parse_args(argv)

    config = Config.from_env()
    configure_logging(config.bot_token, config.ingest_token)
    application = build_application(config)
    application.run_polling(
        allowed_updates=["message", "guest_message", "inline_query"],
        drop_pending_updates=False,
    )
