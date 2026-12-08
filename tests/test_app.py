import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler

from fxt2tg import __version__
from fxt2tg.app import FxT2TGBot, build_application, main
from fxt2tg.config import Config
from fxt2tg.extractor import UnsupportedContentError
from fxt2tg.models import MediaAsset, Post
from fxt2tg.sender import SendError


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_uses_local_bot_api_for_large_uploads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            application = build_application(
                Config(
                    "123:token",
                    42,
                    "@channel",
                    Path(temp_dir),
                    "https://api.fxtwitter.com",
                    "http://127.0.0.1:8081/bot",
                )
            )
            try:
                self.assertEqual(application.bot.base_url, "http://127.0.0.1:8081/bot123:token")
                self.assertEqual(application.bot.request._media_write_timeout, 180.0)
                self.assertEqual(application.bot.request._client_kwargs["timeout"].read, 600.0)
                guest_update = Update.de_json(
                    {
                        "update_id": 1,
                        "guest_message": {
                            "message_id": 1,
                            "date": 1,
                            "chat": {"id": -100123, "type": "supergroup", "title": "test"},
                            "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                            "guest_query_id": "query",
                            "text": "@testbot",
                        },
                    },
                    application.bot,
                )
                self.assertTrue(application.handlers[0][0].check_update(guest_update))
            finally:
                await application.post_shutdown(application)

    def update_for(self, user_id=42, text="", reply_to_message=None, chat_type="private"):
        message = SimpleNamespace(
            text=text,
            chat_id=user_id,
            reply_to_message=reply_to_message,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=user_id, type=chat_type),
            effective_message=message,
        )
        return update, message

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.service = FxT2TGBot(
            Config(
                bot_token="123:token",
                owner_id=42,
                channel_username="@channel",
                data_dir=Path(self.temp.name),
                fx_api_base="https://api.fxtwitter.com",
            )
        )
        self.post = Post(
            "1234567890123456789",
            "https://x.com/a/status/1234567890123456789",
            "正文",
            "A",
            "a",
            (MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="cached-photo"),),
        )
        self.draft = self.service.storage.create_draft(42, self.post, "clean")
        self.service.storage.map_messages(self.draft.id, 42, [100])

    async def asyncTearDown(self) -> None:
        await self.service.fx.close()
        await self.service.pixiv.close()
        await self.service.telegraph.close()
        self.service.storage.close()
        self.temp.cleanup()

    async def test_pixiv_link_uses_pixiv_extractor(self) -> None:
        message = SimpleNamespace(
            text="https://www.pixiv.net/artworks/10000001",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object())

        with (
            patch.object(self.service.pixiv, "get_post", AsyncMock(return_value=self.post)) as get_post,
            patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send,
        ):
            await self.service.preview_link(update, context)

        get_post.assert_awaited_once_with("10000001")
        create_and_send.assert_awaited_once_with(update, context, self.post, "clean")

    async def test_pixiv_ugoira_returns_specific_message(self) -> None:
        message = SimpleNamespace(
            text="https://www.pixiv.net/artworks/123",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object())

        with patch.object(
            self.service.pixiv,
            "get_post",
            AsyncMock(side_effect=UnsupportedContentError("Pixiv ugoira is not supported")),
        ):
            await self.service.preview_link(update, context)

        message.reply_text.assert_awaited_once_with("暂不支持 Pixiv 动图（ugoira）。")

    async def test_spoiler_only_sends_private_masked_preview(self) -> None:
        message = SimpleNamespace(
            chat_id=42,
            reply_to_message=SimpleNamespace(message_id=100),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object())
        sent = [SimpleNamespace(message_id=101)]
        send = AsyncMock(return_value=(sent, self.post.media))

        with patch("fxt2tg.app.send_draft", send):
            await self.service.spoiler(update, context)

        send.assert_awaited_once()
        self.assertEqual(send.await_args.args, (context.bot, 42, self.draft))
        self.assertTrue(send.await_args.kwargs["spoiler"])
        self.assertFalse(send.await_args.kwargs["local_bot_api"])
        markup = send.await_args.kwargs["reply_markup"]
        self.assertIsInstance(markup, InlineKeyboardMarkup)
        labels = [btn.text for row in markup.inline_keyboard for btn in row]
        self.assertEqual(labels, ["发布", "带正文", "合并"])
        self.assertIsNone(self.service.storage.published_for_status(self.post.status_id))
        self.assertEqual(self.service.storage.find_by_message(42, 101).id, self.draft.id)
        message.reply_text.assert_not_awaited()

    async def test_pick_creates_single_media_preview_in_original_mode(self) -> None:
        multi_post = Post(
            self.post.status_id,
            self.post.source_url,
            self.post.text,
            self.post.author_name,
            self.post.author_handle,
            (
                MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="photo-1"),
                MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-2"),
                MediaAsset("video", "https://video.twimg.com/c.mp4", file_id="video-3"),
            ),
        )
        draft = self.service.storage.create_draft(42, multi_post, "text")
        self.service.storage.map_messages(draft.id, 42, [200, 201, 202])
        message = SimpleNamespace(
            chat_id=42,
            reply_to_message=SimpleNamespace(message_id=201, has_media_spoiler=True),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object(), args=["2"])

        with patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send:
            await self.service.pick(update, context)

        selected_post = create_and_send.await_args.args[2]
        self.assertEqual(selected_post.media, (multi_post.media[1],))
        create_and_send.assert_awaited_once_with(
            update, context, selected_post, "text", spoiler=True
        )
        message.reply_text.assert_not_awaited()

    async def test_pick_rejects_out_of_range_index(self) -> None:
        multi_post = Post(
            self.post.status_id,
            self.post.source_url,
            self.post.text,
            self.post.author_name,
            self.post.author_handle,
            (
                MediaAsset("photo", "https://pbs.twimg.com/a.jpg"),
                MediaAsset("photo", "https://pbs.twimg.com/b.jpg"),
            ),
        )
        draft = self.service.storage.create_draft(42, multi_post, "clean")
        self.service.storage.map_messages(draft.id, 42, [200, 201])
        message = SimpleNamespace(
            chat_id=42,
            reply_to_message=SimpleNamespace(message_id=200),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object(), args=["3"])

        with patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send:
            await self.service.pick(update, context)

        create_and_send.assert_not_awaited()
        message.reply_text.assert_awaited_once_with("请输入 1 到 2 之间的序号。")

    async def test_combine_three_previews_preserves_order_and_individual_masks(self) -> None:
        pixiv = Post(
            "pixiv:123",
            "https://www.pixiv.net/artworks/123",
            "作品说明",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/b.jpg", file_id="pixiv-file"),),
        )
        third = Post(
            "987654321",
            "https://x.com/c/status/987654321",
            "第三条",
            "C",
            "c",
            (MediaAsset("photo", "https://pbs.twimg.com/c.jpg", file_id="third-file"),),
        )
        pixiv_draft = self.service.storage.create_draft(42, pixiv, "clean")
        third_draft = self.service.storage.create_draft(42, third, "clean")
        self.service.storage.map_messages(self.draft.id, 42, [101], spoiler=True)
        self.service.storage.map_messages(pixiv_draft.id, 42, [200])
        self.service.storage.map_messages(third_draft.id, 42, [300])
        context = SimpleNamespace(bot=object())

        for message_id in (101, 200, 200, 200, 300):
            update, _ = self.update_for(42, "/combine", SimpleNamespace(message_id=message_id))
            await self.service.combine(update, context)
        self.assertEqual(
            [draft.id for draft, _ in self.service.storage.get_combine_selection(42)],
            [self.draft.id, pixiv_draft.id, third_draft.id],
        )

        finish, finish_message = self.update_for(42, "/combine")
        sent = [SimpleNamespace(message_id=400 + index) for index in range(3)]
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=(sent, (*self.post.media, *pixiv.media, *third.media))),
        ) as send:
            await self.service.combine(finish, context)

        combined = self.service.storage.find_by_message(42, 401)
        self.assertEqual(combined.posts, (self.post, pixiv, third))
        self.assertEqual(combined.mode, "clean")
        self.assertEqual(combined.media_spoilers, (True, False, False))
        self.assertEqual(send.await_args.args[:2], (context.bot, 42))
        self.assertFalse(send.await_args.kwargs["spoiler"])
        self.assertEqual(self.service.storage.get_combine_selection(42), [])
        self.assertIsNone(self.service.storage.published_for_status(self.post.status_id))
        finish_message.reply_text.assert_not_awaited()

        pick, _ = self.update_for(42, "/pick 2", SimpleNamespace(message_id=401))
        with patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send:
            await self.service.pick(pick, SimpleNamespace(args=["2"]))
        self.assertEqual(create_and_send.await_args.args[2], pixiv)
        self.assertFalse(create_and_send.await_args.kwargs["spoiler"])

        masked_pick, _ = self.update_for(42, "/pick 1", SimpleNamespace(message_id=400))
        with patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send:
            await self.service.pick(masked_pick, SimpleNamespace(args=["1"]))
        self.assertTrue(create_and_send.await_args.kwargs["spoiler"])

        publish, _ = self.update_for(
            42, "/publish", SimpleNamespace(message_id=400, has_media_spoiler=True)
        )
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], (*self.post.media, *pixiv.media, *third.media))),
        ) as channel_send:
            await self.service.publish(publish, context)
        self.assertEqual(channel_send.await_args.args[1], "@channel")
        self.assertEqual(channel_send.await_args.args[2].media_spoilers, (True, False, False))
        self.assertFalse(channel_send.await_args.kwargs["spoiler"])

    async def test_allowed_user_can_combine_own_previews(self) -> None:
        self.service.storage.allow_user(99)
        other = Post(
            "987654321",
            "https://x.com/c/status/987654321",
            "第二条",
            "C",
            "c",
            (MediaAsset("photo", "https://pbs.twimg.com/c.jpg", file_id="other-file"),),
        )
        first = self.service.storage.create_draft(99, self.post, "clean")
        second = self.service.storage.create_draft(99, other, "clean")
        self.service.storage.map_messages(first.id, 99, [500])
        self.service.storage.map_messages(second.id, 99, [600])
        context = SimpleNamespace(bot=object())

        foreign, foreign_message = self.update_for(99, "/combine", SimpleNamespace(message_id=100))
        await self.service.combine(foreign, context)
        foreign_message.reply_text.assert_awaited_once_with("这不是可合并的预览。")

        for message_id in (500, 600):
            update, _ = self.update_for(99, "/combine", SimpleNamespace(message_id=message_id))
            await self.service.combine(update, context)
        finish, _ = self.update_for(99, "/combine")
        sent = [SimpleNamespace(message_id=700), SimpleNamespace(message_id=701)]
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=(sent, (*self.post.media, *other.media))),
        ):
            await self.service.combine(finish, context)

        combined = self.service.storage.find_by_message(99, 700)
        self.assertEqual(combined.owner_id, 99)
        self.assertEqual(combined.posts, (self.post, other))
        self.assertEqual(self.service.storage.get_combine_selection(99), [])

    async def test_revoked_user_cannot_combine(self) -> None:
        update, message = self.update_for(99, "/combine", SimpleNamespace(message_id=100))
        await self.service.combine(update, SimpleNamespace(bot=object()))
        message.reply_text.assert_awaited_once_with("无权限。")
        self.assertEqual(self.service.storage.get_combine_selection(99), [])

    async def test_only_owner_can_manage_whitelist(self) -> None:
        owner, message = self.update_for(text="/allow 99")
        await self.service.manage_access(owner, SimpleNamespace(args=["99"]))
        self.assertTrue(self.service.storage.is_allowed(99))
        message.reply_text.assert_awaited_once_with("99 已加入白名单。")

        guest, guest_message = self.update_for(99, "/allow 100")
        await self.service.manage_access(guest, SimpleNamespace(args=["100"]))
        self.assertFalse(self.service.storage.is_allowed(100))
        guest_message.reply_text.assert_awaited_once_with("无权限。")

        group, group_message = self.update_for(42, "/revoke 99", chat_type="group")
        await self.service.manage_access(group, SimpleNamespace(args=["99"]))
        self.assertTrue(self.service.storage.is_allowed(99))
        group_message.reply_text.assert_not_awaited()

        listing, listing_message = self.update_for(text="/allowlist")
        await self.service.manage_access(listing, SimpleNamespace(args=[]))
        listing_message.reply_text.assert_awaited_once_with("管理员：42\n白名单：\n99")

        revoke, revoke_message = self.update_for(text="/revoke 99")
        await self.service.manage_access(revoke, SimpleNamespace(args=["99"]))
        self.assertFalse(self.service.storage.is_allowed(99))
        revoke_message.reply_text.assert_awaited_once_with("99 已移出白名单。")

    async def test_owner_can_still_publish_own_preview(self) -> None:
        update, message = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ) as send:
            await self.service.publish(update, SimpleNamespace(bot=bot))
        send.assert_awaited_once_with(
            bot, "@channel", self.draft, silent=True, spoiler=False, local_bot_api=False
        )
        self.assertEqual(self.service.storage.published_for_status(self.post.status_id).id, self.draft.id)
        message.reply_text.assert_not_awaited()

    async def test_publish_preserves_replied_spoiler_preview(self) -> None:
        preview, _ = self.update_for(42, "/spoiler", SimpleNamespace(message_id=100))
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
        ):
            await self.service.spoiler(preview, SimpleNamespace(bot=object()))

        publish, message = self.update_for(
            42, "/publish", SimpleNamespace(message_id=101)
        )
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ) as send:
            await self.service.publish(publish, SimpleNamespace(bot=bot))

        send.assert_awaited_once_with(
            bot, "@channel", self.draft, silent=True, spoiler=True, local_bot_api=False
        )
        self.assertEqual(self.service.storage.published_for_status(self.post.status_id).id, self.draft.id)
        message.reply_text.assert_not_awaited()

    async def test_text_preview_keeps_spoiler_from_replied_preview(self) -> None:
        update, message = self.update_for(
            42, "/text", SimpleNamespace(message_id=100, has_media_spoiler=True)
        )
        context = SimpleNamespace(args=[])
        with patch.object(self.service, "_create_and_send", AsyncMock()) as create_and_send:
            await self.service.text_preview(update, context)
        create_and_send.assert_awaited_once_with(
            update, context, self.post, "text", spoiler=True
        )
        message.reply_text.assert_not_awaited()

    async def test_old_masked_preview_uses_telegram_spoiler_flag(self) -> None:
        update, _ = self.update_for(
            42, "/publish", SimpleNamespace(message_id=100, has_media_spoiler=True)
        )
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ) as send:
            await self.service.publish(update, SimpleNamespace(bot=object()))
        self.assertTrue(send.await_args.kwargs["spoiler"])

    async def test_republish_after_prior_publication_keeps_original_record(self) -> None:
        first, _ = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ):
            await self.service.publish(first, SimpleNamespace(bot=object()))

        preview, _ = self.update_for(42, "/spoiler", SimpleNamespace(message_id=100))
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
        ):
            await self.service.spoiler(preview, SimpleNamespace(bot=object()))

        masked_reply = SimpleNamespace(message_id=101, has_media_spoiler=True)
        blocked, blocked_message = self.update_for(42, "/publish_spoiler", masked_reply)
        await self.service.publish_spoiler(blocked, SimpleNamespace(bot=object()))
        blocked_message.reply_text.assert_awaited_once_with(
            "这条内容已经发布过；如需重发，请回复预览发送 /republish。"
        )

        retry, retry_message = self.update_for(42, "/republish", masked_reply)
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=901)], self.post.media)),
        ) as send:
            await self.service.republish(retry, SimpleNamespace(bot=bot))
        send.assert_awaited_once_with(
            bot,
            "@channel",
            self.service.storage.get_draft(self.draft.id),
            silent=True,
            spoiler=True,
            local_bot_api=False,
        )
        retry_message.reply_text.assert_not_awaited()
        self.assertEqual(self.service.storage.get_draft(self.draft.id).published_message_ids, (900,))
        rows = self.service.storage._connection.execute(
            "SELECT draft_id, channel_message_ids, has_spoiler FROM republications"
        ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(self.draft.id, "[901]", 1)])

    async def test_failed_republish_keeps_original_record(self) -> None:
        first, _ = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ):
            await self.service.publish(first, SimpleNamespace(bot=object()))

        retry, message = self.update_for(42, "/republish", SimpleNamespace(message_id=100))
        with patch("fxt2tg.app.send_draft", AsyncMock(side_effect=SendError("upload failed"))):
            await self.service.republish(retry, SimpleNamespace(bot=object()))
        message.reply_text.assert_awaited_once_with(
            "重发失败，原发布记录保留；可以重试 /republish。"
        )
        self.assertEqual(self.service.storage.get_draft(self.draft.id).published_message_ids, (900,))
        self.assertEqual(
            self.service.storage._connection.execute("SELECT COUNT(*) FROM republications").fetchone()[0],
            0,
        )

    async def test_republish_requires_an_existing_publication(self) -> None:
        update, message = self.update_for(42, "/republish", SimpleNamespace(message_id=100))
        with patch("fxt2tg.app.send_draft", AsyncMock()) as send:
            await self.service.republish(update, SimpleNamespace(bot=object()))
        send.assert_not_awaited()
        message.reply_text.assert_awaited_once_with("这条内容尚未发布，请使用 /publish。")

    async def test_allowed_user_can_preview_and_add_spoiler_but_cannot_publish(self) -> None:
        self.service.storage.allow_user(99)
        update, message = self.update_for(99, self.post.source_url)
        sent = [SimpleNamespace(message_id=101)]
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch("fxt2tg.app.send_draft", AsyncMock(return_value=(sent, self.post.media))) as send,
        ):
            await self.service.preview_link(update, SimpleNamespace(bot=object()))
        draft = self.service.storage.find_by_message(99, 101)
        self.assertEqual(draft.owner_id, 99)
        send.assert_awaited_once()
        message.reply_text.assert_not_awaited()

        spoiler_update, spoiler_message = self.update_for(
            99, "/spoiler", SimpleNamespace(message_id=101)
        )
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=102)], self.post.media)),
        ) as send:
            await self.service.spoiler(spoiler_update, SimpleNamespace(bot=bot))
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args, (bot, 99, draft))
        self.assertTrue(send.await_args.kwargs["spoiler"])
        self.assertFalse(send.await_args.kwargs["local_bot_api"])
        markup = send.await_args.kwargs["reply_markup"]
        self.assertIsInstance(markup, InlineKeyboardMarkup)
        labels = [btn.text for row in markup.inline_keyboard for btn in row]
        self.assertEqual(labels, ["带正文", "合并"])
        self.assertEqual(self.service.storage.find_by_message(99, 102).owner_id, 99)
        spoiler_message.reply_text.assert_not_awaited()

        for command in ("/publish", "/publish_spoiler", "/republish", "/pick 1"):
            denied, denied_message = self.update_for(
                99, command, SimpleNamespace(message_id=102)
            )
            with patch("fxt2tg.app.send_draft", AsyncMock()) as send:
                if command == "/publish":
                    await self.service.publish(denied, SimpleNamespace(bot=object()))
                elif command == "/publish_spoiler":
                    await self.service.publish_spoiler(denied, SimpleNamespace(bot=object()))
                elif command == "/republish":
                    await self.service.republish(denied, SimpleNamespace(bot=object()))
                else:
                    await self.service.pick(denied, SimpleNamespace(bot=object(), args=["1"]))
            send.assert_not_awaited()
            denied_message.reply_text.assert_awaited_once_with("无权限。")
        self.assertIsNone(self.service.storage.published_for_status(self.post.status_id))

        self.service.storage.revoke_user(99)
        revoked, revoked_message = self.update_for(99, self.post.source_url)
        with patch.object(self.service.fx, "get_post", AsyncMock()) as get_post:
            await self.service.preview_link(revoked, SimpleNamespace(bot=object()))
        get_post.assert_not_awaited()
        revoked_message.reply_text.assert_awaited_once_with("无权限。")

    async def test_user_cannot_use_another_users_draft(self) -> None:
        foreign_draft = self.service.storage.create_draft(99, self.post, "clean")
        update, message = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        with patch.object(self.service.storage, "find_by_message", return_value=foreign_draft):
            await self.service.publish(update, SimpleNamespace(bot=object()))
        self.assertIsNone(self.service.storage.published_for_status(self.post.status_id))
        message.reply_text.assert_awaited_once_with("这不是可发布的预览。")

    async def test_id_is_available_without_access(self) -> None:
        update, message = self.update_for(99, "/id")
        await self.service.show_id(update, SimpleNamespace())
        message.reply_text.assert_awaited_once_with("你的 Telegram 用户 ID：99")

    async def test_guest_mention_returns_preview_without_chat_membership(self) -> None:
        self.service.storage.allow_user(99)
        message = SimpleNamespace(
            guest_query_id="guest-query",
            from_user=SimpleNamespace(id=99),
            sender_chat=None,
            text=f"@testbot {self.post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)) as get_post,
            patch("fxt2tg.app.send_draft", AsyncMock(return_value=(
                [SimpleNamespace(message_id=101)], self.post.media
            ))) as send,
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )

        get_post.assert_awaited_once_with(self.post.status_id)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[1], 99)
        self.assertTrue(send.await_args.kwargs["silent"])
        bot.answer_guest_query.assert_awaited_once()
        query_id, result = bot.answer_guest_query.await_args.args
        self.assertEqual(query_id, "guest-query")
        self.assertEqual(result.type, "photo")
        self.assertEqual(result.photo_file_id, "cached-photo")
        self.assertIn(self.post.source_url, result.caption)
        bot.delete_message.assert_awaited_once_with(99, 101)
        self.assertIsNone(self.service.storage.find_by_message(99, 101))

    async def test_guest_text_only_post_disables_link_preview(self) -> None:
        text_post = replace(self.post, media=())
        message = SimpleNamespace(
            guest_query_id="guest-text-only",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text=f"@testbot {text_post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=text_post)) as get_post,
            patch("fxt2tg.app.send_draft", AsyncMock()) as send,
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )

        get_post.assert_awaited_once_with(text_post.status_id)
        send.assert_not_awaited()
        query_id, result = bot.answer_guest_query.await_args.args
        self.assertEqual(query_id, "guest-text-only")
        self.assertEqual(result.type, "article")
        self.assertIsNone(result.url)
        content = result.input_message_content
        self.assertIn("正文", content.message_text)
        self.assertIn(text_post.source_url, content.message_text)
        self.assertTrue(content.link_preview_options.is_disabled)

    async def test_guest_can_use_link_in_replied_message(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-reply",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text="@testbot",
            caption=None,
            reply_to_message=SimpleNamespace(text=self.post.source_url, caption=None),
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)) as get_post,
            patch("fxt2tg.app.send_draft", AsyncMock(return_value=(
                [SimpleNamespace(message_id=101)], self.post.media
            ))),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        get_post.assert_awaited_once_with(self.post.status_id)
        self.assertEqual(bot.answer_guest_query.await_args.args[0], "guest-reply")

    async def test_guest_reply_without_mention_is_ignored(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-reply-only",
            from_user=SimpleNamespace(id=99),
            sender_chat=None,
            text="nice",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        await self.service.guest_preview(SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot))
        bot.answer_guest_query.assert_not_awaited()

    async def test_guest_s_option_masks_replied_media(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-spoiler",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text="@testbot s",
            caption=None,
            reply_to_message=SimpleNamespace(text=self.post.source_url, caption=None),
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
            ) as send,
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        self.assertTrue(send.await_args.kwargs["spoiler"])
        result = bot.answer_guest_query.await_args.args[1]
        self.assertEqual(result.type, "article")
        blocks = result.input_message_content["rich_message"]["blocks"]
        self.assertTrue(blocks[0]["photo"]["has_spoiler"])
        self.assertEqual(blocks[1]["text"]["url"], self.post.source_url)

    async def test_guest_s_option_is_standalone_not_link_query(self) -> None:
        self.service.storage.allow_user(99)
        message = SimpleNamespace(
            guest_query_id="guest-plain",
            from_user=SimpleNamespace(id=99),
            sender_chat=None,
            text=f"@testbot {self.post.source_url}?s=12",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
            ) as send,
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        self.assertFalse(send.await_args.kwargs["spoiler"])
        self.assertEqual(bot.answer_guest_query.await_args.args[1].type, "photo")

    async def test_guest_t_option_adds_post_text(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-text",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text=f"@testbot t {self.post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
            ),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        result = bot.answer_guest_query.await_args.args[1]
        self.assertEqual(result.type, "photo")
        self.assertIn("正文", result.caption)
        self.assertIn(self.post.source_url, result.caption)

    async def test_guest_text_rich_result_lists_author_and_lines(self) -> None:
        media = (
            MediaAsset("photo", "https://example.com/a.jpg", file_id="photo-1"),
            MediaAsset("photo", "https://example.com/b.jpg", file_id="photo-2"),
        )
        post = Post(self.post.status_id, self.post.source_url, "第一行\n\n第二行", "A", "a", media)
        result = self.service._guest_media_result(post, media, mode="text", spoiler=True)
        blocks = result.input_message_content["rich_message"]["blocks"]
        self.assertTrue(blocks[0]["blocks"][0]["photo"]["has_spoiler"])
        self.assertEqual(blocks[1]["text"][0]["url"], "https://x.com/a")
        self.assertEqual([block["text"] for block in blocks[2:4]], ["第一行", "第二行"])
        self.assertEqual(blocks[4]["text"]["url"], self.post.source_url)

        long_post = replace(self.post, text="长" * 1100)
        result = self.service._guest_media_result(long_post, long_post.media, mode="text")
        self.assertEqual(result.type, "article")

    async def test_guest_rejects_unlisted_user_before_extraction(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-denied",
            from_user=SimpleNamespace(id=99),
            sender_chat=None,
            text=f"@testbot {self.post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with patch.object(self.service.fx, "get_post", AsyncMock()) as get_post:
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        get_post.assert_not_awaited()
        result = bot.answer_guest_query.await_args.args[1]
        self.assertEqual(result.input_message_content.message_text, "无权限。")

    async def test_guest_without_link_responds_with_usage(self) -> None:
        message = SimpleNamespace(
            guest_query_id="guest-usage",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text="@testbot",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        await self.service.guest_preview(
            SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
        )
        result = bot.answer_guest_query.await_args.args[1]
        self.assertIn("X 或 Pixiv 作品链接", result.input_message_content.message_text)

    async def test_guest_media_result_keeps_mixed_media_order(self) -> None:
        media = (
            MediaAsset("photo", "https://example.com/a.jpg", file_id="photo-1"),
            MediaAsset("video", "https://example.com/b.mp4", file_id="video-2"),
            MediaAsset("animation", "https://example.com/c.mp4", file_id="animation-3"),
            MediaAsset("photo", "https://example.com/d.jpg", file_id="photo-4"),
        )
        post = Post(self.post.status_id, self.post.source_url, "正文", "A", "a", media)
        result = self.service._guest_media_result(post, media)
        self.assertEqual(result.type, "article")
        blocks = result.input_message_content["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "collage")
        self.assertEqual([item["type"] for item in blocks[0]["blocks"]], ["photo", "video"])
        self.assertEqual(blocks[1]["animation"]["media"], "animation-3")
        self.assertEqual(blocks[2]["photo"]["media"], "photo-4")
        self.assertEqual(blocks[3]["text"]["url"], self.post.source_url)
        self.assertEqual(result.to_dict()["input_message_content"]["rich_message"]["blocks"], blocks)

    async def test_guest_video_and_animation_use_cached_media(self) -> None:
        for kind, expected_type, field in (
            ("video", "video", "video_file_id"),
            ("animation", "mpeg4_gif", "mpeg4_file_id"),
        ):
            asset = MediaAsset(kind, "https://example.com/m.mp4", file_id="cached-id")
            post = Post(self.post.status_id, self.post.source_url, "", "A", "a", (asset,))
            result = self.service._guest_media_result(post, (asset,))
            self.assertEqual(result.type, expected_type)
            self.assertEqual(getattr(result, field), "cached-id")

    async def test_guest_large_pixiv_work_keeps_every_page(self) -> None:
        media = tuple(
            MediaAsset(
                "photo",
                f"https://i.pximg.net/{index}.jpg",
                file_id=f"page-{index}",
                referer="https://www.pixiv.net/",
            )
            for index in range(12)
        )
        post = Post("pixiv:123", "https://www.pixiv.net/artworks/123", "", "Artist", "", media)
        result = self.service._guest_media_result(post, media)
        blocks = result.input_message_content["rich_message"]["blocks"]
        self.assertEqual(blocks[0]["type"], "slideshow")
        self.assertEqual(
            [item["photo"]["media"] for item in blocks[0]["blocks"]],
            [f"page-{index}" for index in range(12)],
        )
        self.assertEqual(blocks[1]["text"]["url"], post.source_url)

    async def test_failed_guest_answer_still_deletes_staged_media(self) -> None:
        message = SimpleNamespace(
            guest_query_id="failed-answer",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text=f"@testbot {self.post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        bot.answer_guest_query.side_effect = [BadRequest("failed"), None]
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch("fxt2tg.app.send_draft", AsyncMock(return_value=(
                [SimpleNamespace(message_id=201), SimpleNamespace(message_id=202)],
                self.post.media,
            ))),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        self.assertEqual(bot.answer_guest_query.await_count, 2)
        self.assertEqual(
            [call.args for call in bot.delete_message.await_args_list],
            [(42, 202), (42, 201)],
        )

    async def test_guest_media_failure_answers_without_leaving_staging_messages(self) -> None:
        message = SimpleNamespace(
            guest_query_id="failed-media",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text=f"@testbot {self.post.source_url}",
            caption=None,
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch("fxt2tg.app.send_draft", AsyncMock(side_effect=SendError("upload failed"))),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=message), SimpleNamespace(bot=bot)
            )
        result = bot.answer_guest_query.await_args.args[1]
        self.assertIn("媒体处理失败", result.input_message_content.message_text)
        bot.delete_message.assert_not_awaited()

    async def test_guest_help_and_menu_do_not_show_owner_commands(self) -> None:
        self.service.storage.allow_user(99)
        guest, guest_message = self.update_for(99, "/help")
        await self.service.start(guest, SimpleNamespace())
        help_text = guest_message.reply_text.await_args.args[0]
        self.assertIn("/text", help_text)
        self.assertIn("/spoiler", help_text)
        self.assertNotIn("发布", help_text)
        self.assertNotIn("/publish", help_text)
        self.assertNotIn("/republish", help_text)
        self.assertNotIn("/pick", help_text)
        self.assertIn("/combine", help_text)

        bot = AsyncMock(username="testbot")
        bot.get_me.return_value = SimpleNamespace(id=123, username="testbot")
        await self.service.post_init(SimpleNamespace(bot=bot))
        self.assertEqual(bot.set_my_commands.await_count, 2)
        guest_commands = bot.set_my_commands.await_args_list[0].args[0]
        owner_commands = bot.set_my_commands.await_args_list[1].args[0]
        self.assertEqual([command.command for command in guest_commands], ["text", "spoiler", "combine"])
        self.assertEqual(guest_commands[1].description, "回复预览并添加遮罩")
        self.assertIn("publish", [command.command for command in owner_commands])
        self.assertIn("republish", [command.command for command in owner_commands])
        self.assertEqual(len({command.command for command in owner_commands}), len(owner_commands))
        self.assertEqual(bot.set_my_commands.await_args_list[1].kwargs["scope"].chat_id, 42)

    async def test_article_private_preview_publish_and_guest_reply(self) -> None:
        article_post = Post(
            "1000000000000000030",
            "https://x.com/author/status/1000000000000000030",
            "Example Article Title\n\nExtra comment",
            "Example Author",
            "author",
            (),
            article_url="https://telegra.ph/Example-Article-Title-01-01",
        )
        update, _ = self.update_for(42, article_post.source_url)
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=701, photo=None, video=None, animation=None)
        with patch.object(self.service.fx, "get_post", AsyncMock(return_value=article_post)):
            await self.service.preview_link(update, SimpleNamespace(bot=bot))

        preview_kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(preview_kwargs["link_preview_options"].url, article_post.article_url)
        self.assertIn(article_post.article_url, preview_kwargs["text"])
        self.assertNotIn("Extra comment", preview_kwargs["text"])

        publish, _ = self.update_for(42, "/publish", SimpleNamespace(message_id=701))
        bot.send_message.reset_mock()
        bot.send_message.return_value = SimpleNamespace(message_id=950, photo=None, video=None, animation=None)
        await self.service.publish(publish, SimpleNamespace(bot=bot))
        channel_kwargs = bot.send_message.await_args.kwargs
        self.assertEqual(channel_kwargs["chat_id"], "@channel")
        self.assertTrue(channel_kwargs["disable_notification"])
        self.assertEqual(channel_kwargs["link_preview_options"].url, article_post.article_url)

        for query_text, expect_comment in (
            (f"@testbot {article_post.source_url}", False),
            (f"@testbot t {article_post.source_url}", True),
        ):
            guest_msg = SimpleNamespace(
                guest_query_id="guest-article",
                from_user=SimpleNamespace(id=42),
                sender_chat=None,
                text=query_text,
                caption=None,
                reply_to_message=None,
            )
            guest_bot = AsyncMock(username="testbot")
            with patch.object(self.service.fx, "get_post", AsyncMock(return_value=article_post)):
                await self.service.guest_preview(
                    SimpleNamespace(guest_message=guest_msg), SimpleNamespace(bot=guest_bot)
                )
            result = guest_bot.answer_guest_query.await_args.args[1]
            content = result.input_message_content
            self.assertEqual(content.link_preview_options.url, article_post.article_url)
            self.assertIn(article_post.article_url, content.message_text)
            self.assertEqual("Extra comment" in content.message_text, expect_comment)

    async def test_inline_query_returns_preview_and_clean_link_without_preview(self) -> None:
        inline_query = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            query="https://x.com/a/status/1234567890123456789?a=track&s=12",
            answer=AsyncMock(),
        )
        bot = AsyncMock()
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=301)], self.post.media)),
            ),
        ):
            await self.service.inline_preview(
                SimpleNamespace(inline_query=inline_query), SimpleNamespace(bot=bot)
            )
        results = inline_query.answer.await_args.args[0]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].type, "photo")
        self.assertEqual(results[1].id, f"link:{self.post.status_id}")
        self.assertEqual(results[1].input_message_content.message_text, self.post.source_url)
        self.assertTrue(results[1].input_message_content.link_preview_options.is_disabled)
        self.assertTrue(inline_query.answer.await_args.kwargs["is_personal"])
        self.assertEqual(inline_query.answer.await_args.kwargs["cache_time"], 0)
        bot.delete_message.assert_awaited_once_with(42, 301)

    async def test_inline_query_rejects_unlisted_user(self) -> None:
        inline_query = SimpleNamespace(
            from_user=SimpleNamespace(id=99),
            query=self.post.source_url,
            answer=AsyncMock(),
        )
        with patch.object(self.service.fx, "get_post", AsyncMock()) as get_post:
            await self.service.inline_preview(
                SimpleNamespace(inline_query=inline_query), SimpleNamespace(bot=AsyncMock())
            )
        get_post.assert_not_awaited()
        inline_query.answer.assert_awaited_once_with([], cache_time=0, is_personal=True)

    async def test_http_ingest_authenticates_and_creates_silent_owner_draft(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = FxT2TGBot(
                Config(
                    bot_token="123:token",
                    owner_id=42,
                    channel_username="@channel",
                    data_dir=Path(temp_dir),
                    fx_api_base="https://api.fxtwitter.com",
                    ingest_listen=("127.0.0.1", 0),
                    ingest_token="secret-ingest-token-1234",
                )
            )
            bot = AsyncMock()
            sent = [SimpleNamespace(message_id=501)]
            try:
                await service.start_ingest_server(bot)
                assert service._ingest_server is not None
                port = service._ingest_server.sockets[0].getsockname()[1]

                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False
                ) as client:
                    unauth = await client.post("/fxt2tg/ingest", content=self.post.source_url)
                    self.assertEqual(unauth.status_code, 401)

                    bad_link = await client.post(
                        "/fxt2tg/ingest",
                        headers={"Authorization": "Bearer secret-ingest-token-1234"},
                        content="hello",
                    )
                    self.assertEqual(bad_link.status_code, 400)

                    with (
                        patch.object(service.fx, "get_post", AsyncMock(return_value=self.post)),
                        patch(
                            "fxt2tg.app.send_draft",
                            AsyncMock(return_value=(sent, self.post.media)),
                        ) as send_mock,
                    ):
                        ok = await client.post(
                            "/fxt2tg/ingest",
                            headers={"Authorization": "Bearer secret-ingest-token-1234"},
                            json={
                                "url": "https://x.com/a/status/1234567890123456789?a=x&s=12",
                                "mode": "text",
                            },
                        )
                        self.assertEqual(ok.status_code, 202)
                        await service.post_shutdown(SimpleNamespace())

                    send_mock.assert_awaited_once()
                    self.assertTrue(send_mock.await_args.kwargs["silent"])
                    draft_sent = send_mock.await_args.args[2]
                    self.assertEqual(draft_sent.mode, "text")
            finally:
                if service._ingest_server is not None:
                    await service.post_shutdown(SimpleNamespace())
                else:
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()


    def test_cli_version_exits_cleanly_without_env(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch.dict("os.environ", {}, clear=True), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(buf.getvalue().strip(), __version__)

    def callback_update_for(
        self,
        user_id: int,
        data: str,
        *,
        message_id: int = 100,
        chat_type: str = "private",
        has_media_spoiler: bool = False,
        message_present: bool = True,
    ):
        message = (
            SimpleNamespace(
                chat_id=user_id,
                message_id=message_id,
                has_media_spoiler=has_media_spoiler,
            )
            if message_present
            else None
        )
        query = SimpleNamespace(
            data=data,
            message=message,
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=user_id, type=chat_type),
            effective_message=message,
            callback_query=query,
        )
        return update, query

    @staticmethod
    def _button_pairs(markup: InlineKeyboardMarkup) -> list[tuple[str, str]]:
        return [
            (button.text, button.callback_data)
            for row in markup.inline_keyboard
            for button in row
        ]

    async def test_application_registers_callback_handler_and_polling_update_type(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = Config(
                "123:token",
                42,
                "@channel",
                Path(temp_dir),
                "https://api.fxtwitter.com",
            )
            application = build_application(config)
            try:
                self.assertTrue(
                    any(
                        isinstance(handler, CallbackQueryHandler)
                        for handler in application.handlers[0]
                    )
                )
            finally:
                await application.post_shutdown(application)

        fake_app = SimpleNamespace(run_polling=AsyncMock())
        fake_app.run_polling = lambda **kwargs: fake_app.__dict__.setdefault("polling_kwargs", kwargs)
        with (
            patch("fxt2tg.app.Config.from_env", return_value=self.service.config),
            patch("fxt2tg.app.configure_logging"),
            patch("fxt2tg.app.build_application", return_value=fake_app),
        ):
            main([])
        self.assertIn("callback_query", fake_app.polling_kwargs["allowed_updates"])

    async def test_keyboard_layouts_and_callback_data_byte_limits(self) -> None:
        multi_post = replace(
            self.post,
            media=tuple(
                MediaAsset("photo", f"https://pbs.twimg.com/{i}.jpg", file_id=f"f-{i}")
                for i in range(12)
            ),
        )
        multi_draft = self.service.storage.create_draft(42, multi_post, "clean")

        # Owner clean multi-media unmasked
        owner_kb = self.service._build_preview_keyboard(multi_draft, 42, has_spoiler=False)
        owner_pairs = self._button_pairs(owner_kb)
        self.assertEqual(
            [text for text, _ in owner_pairs],
            ["发布", "遮罩发布", "带正文", "加遮罩", "选取", "合并"],
        )
        for _, data in owner_pairs:
            self.assertLessEqual(len(data.encode("utf-8")), 64)

        # Allowlisted user clean multi-media unmasked (no owner actions)
        guest_kb = self.service._build_preview_keyboard(multi_draft, 99, has_spoiler=False)
        guest_pairs = self._button_pairs(guest_kb)
        self.assertEqual([text for text, _ in guest_pairs], ["带正文", "加遮罩", "合并"])
        for _, data in guest_pairs:
            self.assertLessEqual(len(data.encode("utf-8")), 64)

        # Text-only post omits Spoiler and Publish + Spoiler
        text_only_draft = self.service.storage.create_draft(
            42, replace(self.post, media=()), "text"
        )
        text_kb = self.service._build_preview_keyboard(text_only_draft, 42, has_spoiler=False)
        self.assertEqual([text for text, _ in self._button_pairs(text_kb)], ["发布", "合并"])

        # Paginated pick keyboard stays under 64 bytes
        pick_p0 = self.service._build_pick_keyboard(multi_draft, 12, page=0)
        p0_pairs = self._button_pairs(pick_p0)
        self.assertEqual(
            [text for text, _ in p0_pairs],
            ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "返回", "下一页 ›"],
        )
        pick_p1 = self.service._build_pick_keyboard(multi_draft, 12, page=1)
        p1_pairs = self._button_pairs(pick_p1)
        self.assertEqual([text for text, _ in p1_pairs], ["11", "12", "‹ 上一页", "返回"])
        for _, data in p0_pairs + p1_pairs:
            self.assertLessEqual(len(data.encode("utf-8")), 64)

    async def test_callback_publish_updates_keyboard_and_blocks_duplicates(self) -> None:
        update, query = self.callback_update_for(42, f"a:p:{self.draft.id}", message_id=100)
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=900)], self.post.media)),
        ) as send:
            await self.service.handle_callback(update, SimpleNamespace(bot=bot))

        send.assert_awaited_once_with(
            bot, "@channel", self.draft, silent=True, spoiler=False, local_bot_api=False
        )
        self.assertNotIn("reply_markup", send.await_args.kwargs)
        query.answer.assert_awaited_once_with("已发布到频道。")
        edited_markup = query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [text for text, _ in self._button_pairs(edited_markup)],
            ["已发布", "重发", "带正文", "加遮罩", "合并"],
        )

        # Repeated tap on Publish is blocked by permanent deduplication.
        repeat_update, repeat_query = self.callback_update_for(
            42, f"a:p:{self.draft.id}", message_id=100
        )
        with patch("fxt2tg.app.send_draft", AsyncMock()) as send_again:
            await self.service.handle_callback(repeat_update, SimpleNamespace(bot=bot))
        send_again.assert_not_awaited()
        repeat_query.answer.assert_awaited_once_with("这条内容已经发布过，如需重发请点「重发」。")

        # Tapping Republish reposts and records republication.
        repub_update, repub_query = self.callback_update_for(
            42, f"a:r:{self.draft.id}", message_id=100
        )
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=901)], self.post.media)),
        ) as repub_send:
            await self.service.handle_callback(repub_update, SimpleNamespace(bot=bot))
        repub_send.assert_awaited_once()
        repub_query.answer.assert_awaited_once_with("已重发到频道。")
        rows = self.service.storage._connection.execute(
            "SELECT draft_id, channel_message_ids, has_spoiler FROM republications"
        ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(self.draft.id, "[901]", 0)])

    async def test_callback_publish_spoiler_and_published_noop(self) -> None:
        update, query = self.callback_update_for(42, f"a:ps:{self.draft.id}", message_id=100)
        bot = object()
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=910)], self.post.media)),
        ) as send:
            await self.service.handle_callback(update, SimpleNamespace(bot=bot))
        send.assert_awaited_once_with(
            bot, "@channel", self.draft, silent=True, spoiler=True, local_bot_api=False
        )
        query.answer.assert_awaited_once_with("已加遮罩发布到频道。")

        noop_update, noop_query = self.callback_update_for(
            42, f"a:n:{self.draft.id}", message_id=100
        )
        await self.service.handle_callback(noop_update, SimpleNamespace(bot=bot))
        noop_query.answer.assert_awaited_once_with("这条内容已发布。")

    async def test_callback_pick_flow_and_companion_album_mapping(self) -> None:
        album_post = replace(
            self.post,
            media=(
                MediaAsset("photo", "https://pbs.twimg.com/a.jpg", file_id="photo-1"),
                MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-2"),
                MediaAsset("video", "https://video.twimg.com/c.mp4", file_id="video-3"),
            ),
        )
        bot = AsyncMock()
        bot.send_media_group.return_value = [
            SimpleNamespace(message_id=201, photo=[SimpleNamespace(file_id="p1")], video=None, animation=None),
            SimpleNamespace(message_id=202, photo=[SimpleNamespace(file_id="p2")], video=None, animation=None),
            SimpleNamespace(message_id=203, photo=None, video=SimpleNamespace(file_id="v3"), animation=None),
        ]
        bot.send_message.return_value = SimpleNamespace(
            message_id=204, photo=None, video=None, animation=None
        )
        created = await self.service._send_new_draft(
            bot, 42, 42, album_post, "text", spoiler=True
        )
        self.assertTrue(created)
        # Companion message (204) is mapped to the same draft and has_spoiler=True.
        companion_draft = self.service.storage.find_by_message(42, 204)
        self.assertIsNotNone(companion_draft)
        self.assertEqual(companion_draft.id, self.service.storage.find_by_message(42, 201).id)
        self.assertTrue(self.service.storage.message_has_spoiler(42, 204))
        self.assertTrue(bot.send_message.await_args.kwargs["disable_notification"])

        # Open pick menu on the companion control message
        open_update, open_query = self.callback_update_for(
            42, f"a:k:{companion_draft.id}:0", message_id=204
        )
        await self.service.handle_callback(open_update, SimpleNamespace(bot=bot))
        pick_markup = open_query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [text for text, _ in self._button_pairs(pick_markup)],
            ["1", "2", "3", "返回"],
        )

        # Pick item 2 -> sends single-media preview in original mode & spoiler
        pick_update, pick_query = self.callback_update_for(
            42, f"a:i:{companion_draft.id}:2", message_id=204
        )
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=210)], (album_post.media[1],))),
        ) as pick_send:
            await self.service.handle_callback(pick_update, SimpleNamespace(bot=bot))
        picked_draft = pick_send.await_args.args[2]
        self.assertEqual(picked_draft.post.media, (replace(album_post.media[1], file_id="p2"),))
        self.assertEqual(picked_draft.mode, "text")
        self.assertTrue(pick_send.await_args.kwargs["spoiler"])
        self.assertIsInstance(pick_send.await_args.kwargs["reply_markup"], InlineKeyboardMarkup)
        pick_query.answer.assert_awaited_once_with("已提取第 2 项媒体。")

        # Back restores main action menu
        back_update, back_query = self.callback_update_for(
            42, f"a:b:{companion_draft.id}", message_id=204
        )
        await self.service.handle_callback(back_update, SimpleNamespace(bot=bot))
        restored_markup = back_query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [text for text, _ in self._button_pairs(restored_markup)],
            ["发布", "选取", "合并"],
        )
        back_query.answer.assert_awaited_once_with("已返回操作菜单。")

    async def test_callback_combine_toggle_merge_and_cancel(self) -> None:
        second_post = Post(
            "987654321",
            "https://x.com/b/status/987654321",
            "第二条",
            "B",
            "b",
            (MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-2"),),
        )
        second_draft = self.service.storage.create_draft(42, second_post, "clean")
        self.service.storage.map_messages(second_draft.id, 42, [200], spoiler=True)
        bot = object()

        # Select first draft
        u1, q1 = self.callback_update_for(42, f"a:c:{self.draft.id}", message_id=100)
        await self.service.handle_callback(u1, SimpleNamespace(bot=bot))
        q1.answer.assert_awaited_once_with("已选中 1 份，请再选择其他预览。")
        kb1 = q1.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        self.assertIn("✓ 已选合并(1)", [t for t, _ in self._button_pairs(kb1)])
        self.assertIn("取消合并", [t for t, _ in self._button_pairs(kb1)])
        self.assertNotIn("生成合并(1)", [t for t, _ in self._button_pairs(kb1)])

        # Select second draft -> Merge button appears
        u2, q2 = self.callback_update_for(42, f"a:c:{second_draft.id}", message_id=200)
        await self.service.handle_callback(u2, SimpleNamespace(bot=bot))
        q2.answer.assert_awaited_once_with("已选中 2 份，可点击「生成合并」。")
        kb2 = q2.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        labels2 = [t for t, _ in self._button_pairs(kb2)]
        self.assertIn("✓ 已选合并(2)", labels2)
        self.assertIn("生成合并(2)", labels2)

        # Merge selected drafts
        um, qm = self.callback_update_for(42, f"a:m:{second_draft.id}", message_id=200)
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(
                return_value=(
                    [SimpleNamespace(message_id=300), SimpleNamespace(message_id=301)],
                    (*self.post.media, *second_post.media),
                )
            ),
        ) as merge_send:
            await self.service.handle_callback(um, SimpleNamespace(bot=bot))
        merged = merge_send.await_args.args[2]
        self.assertEqual(merged.posts, (self.post, second_post))
        self.assertEqual(merged.media_spoilers, (False, True))
        self.assertEqual(self.service.storage.get_combine_selection(42), [])
        qm.answer.assert_awaited_once_with("已生成合并预览。")

        # Select and cancel
        u3, _ = self.callback_update_for(42, f"a:c:{self.draft.id}", message_id=100)
        await self.service.handle_callback(u3, SimpleNamespace(bot=bot))
        ux, qx = self.callback_update_for(42, f"a:x:{self.draft.id}", message_id=100)
        await self.service.handle_callback(ux, SimpleNamespace(bot=bot))
        self.assertEqual(self.service.storage.get_combine_selection(42), [])
        qx.answer.assert_awaited_once_with("已取消合并选择。")

    async def test_callback_text_and_spoiler_actions(self) -> None:
        bot = object()
        ut, qt = self.callback_update_for(42, f"a:t:{self.draft.id}", message_id=100)
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=150)], self.post.media)),
        ) as text_send:
            await self.service.handle_callback(ut, SimpleNamespace(bot=bot))
        self.assertEqual(text_send.await_args.args[2].mode, "text")
        self.assertIsInstance(text_send.await_args.kwargs["reply_markup"], InlineKeyboardMarkup)
        qt.answer.assert_awaited_once_with("已生成带正文预览。")

        us, qs = self.callback_update_for(42, f"a:s:{self.draft.id}", message_id=100)
        with patch(
            "fxt2tg.app.send_draft",
            AsyncMock(return_value=([SimpleNamespace(message_id=151)], self.post.media)),
        ) as spoiler_send:
            await self.service.handle_callback(us, SimpleNamespace(bot=bot))
        self.assertTrue(spoiler_send.await_args.kwargs["spoiler"])
        self.assertTrue(self.service.storage.message_has_spoiler(42, 151))
        qs.answer.assert_awaited_once_with("已生成遮罩预览。")

    async def test_callback_security_and_stale_message_handling(self) -> None:
        self.service.storage.allow_user(99)
        guest_draft = self.service.storage.create_draft(99, self.post, "clean")
        self.service.storage.map_messages(guest_draft.id, 99, [500])
        bot = object()

        # Spoofed owner-only callbacks from allowlisted user are rejected.
        for data in (
            f"a:p:{guest_draft.id}",
            f"a:ps:{guest_draft.id}",
            f"a:r:{guest_draft.id}",
            f"a:k:{guest_draft.id}:0",
            f"a:i:{guest_draft.id}:1",
        ):
            update, query = self.callback_update_for(99, data, message_id=500)
            with patch("fxt2tg.app.send_draft", AsyncMock()) as send:
                await self.service.handle_callback(update, SimpleNamespace(bot=bot))
            send.assert_not_awaited()
            query.answer.assert_awaited_once_with("无权限。")

        # Unauthorized user is rejected.
        unauth_u, unauth_q = self.callback_update_for(777, f"a:t:{self.draft.id}", message_id=100)
        await self.service.handle_callback(unauth_u, SimpleNamespace(bot=bot))
        unauth_q.answer.assert_awaited_once_with("无权限。")

        # Foreign draft ownership check blocks cross-user manipulation.
        self.service.storage.map_messages(self.draft.id, 99, [501])
        foreign_u, foreign_q = self.callback_update_for(99, f"a:t:{self.draft.id}", message_id=501)
        await self.service.handle_callback(foreign_u, SimpleNamespace(bot=bot))
        foreign_q.answer.assert_awaited_once_with("无权限操作这条预览。")

        # Stale / unmapped message returns toast error.
        stale_u, stale_q = self.callback_update_for(42, f"a:t:{self.draft.id}", message_id=999)
        await self.service.handle_callback(stale_u, SimpleNamespace(bot=bot))
        stale_q.answer.assert_awaited_once_with("这条预览已失效。")

        # Uneditable message during keyboard update returns graceful toast.
        unedit_u, unedit_q = self.callback_update_for(42, f"a:c:{self.draft.id}", message_id=100)
        unedit_q.edit_message_reply_markup.side_effect = BadRequest("Message to edit not found")
        await self.service.handle_callback(unedit_u, SimpleNamespace(bot=bot))
        unedit_q.answer.assert_awaited_once_with("消息已过期，无法更新按钮。")


if __name__ == "__main__":
    unittest.main()
