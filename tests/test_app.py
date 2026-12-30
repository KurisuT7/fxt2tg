import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram import MessageEntity, Update
from telegram.error import BadRequest

from fxt2tg import __version__
from fxt2tg.app import (
    MAX_CONCURRENT_INGEST,
    MAX_CONCURRENT_UPDATES,
    MAX_PENDING_INGEST,
    MAX_PREVIEW_LINKS,
    FxT2TGBot,
    build_application,
    main,
)
from fxt2tg.config import Config
from fxt2tg.extractor import ExtractError, UnsupportedContentError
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
        await self.service.media_client.aclose()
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

        send.assert_awaited_once_with(
            context.bot,
            42,
            self.draft,
            spoiler=True,
            local_bot_api=False,
            http_client=self.service.media_client,
        )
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
            bot,
            "@channel",
            self.draft,
            silent=True,
            spoiler=False,
            local_bot_api=False,
            http_client=self.service.media_client,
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
            bot,
            "@channel",
            self.draft,
            silent=True,
            spoiler=True,
            local_bot_api=False,
            http_client=self.service.media_client,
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
            http_client=self.service.media_client,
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
        send.assert_awaited_once_with(
            bot,
            99,
            draft,
            spoiler=True,
            local_bot_api=False,
            http_client=self.service.media_client,
        )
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
                    await service.media_client.aclose()
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()

    async def test_http_ingest_rejects_non_ascii_bearer_token(self) -> None:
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
            loop = asyncio.get_running_loop()
            loop_exceptions: list[dict[str, object]] = []
            previous_handler = loop.get_exception_handler()
            loop.set_exception_handler(lambda _loop, context: loop_exceptions.append(context))
            try:
                await service.start_ingest_server(bot)
                assert service._ingest_server is not None
                port = service._ingest_server.sockets[0].getsockname()[1]

                for auth_header in (b"Bearer wrong-token", b"Bearer test\xff"):
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    try:
                        request = (
                            b"POST /ingest HTTP/1.1\r\n"
                            b"Host: 127.0.0.1\r\n"
                            b"Authorization: " + auth_header + b"\r\n"
                            b"Content-Length: 0\r\n\r\n"
                        )
                        writer.write(request)
                        await writer.drain()
                        response = await asyncio.wait_for(reader.read(), timeout=5.0)
                    finally:
                        writer.close()
                        await writer.wait_closed()
                    self.assertTrue(response.startswith(b"HTTP/1.1 401 "))
                    self.assertIn(b'"unauthorized"', response)

                await asyncio.sleep(0)
                self.assertEqual(loop_exceptions, [])
            finally:
                loop.set_exception_handler(previous_handler)
                if service._ingest_server is not None:
                    await service.post_shutdown(SimpleNamespace())
                else:
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()

    async def test_all_send_draft_callers_reuse_shared_media_client(self) -> None:
        self.assertIsInstance(self.service.media_client, httpx.AsyncClient)
        self.assertEqual(self.service.media_client.timeout, httpx.Timeout(90.0))
        self.assertTrue(self.service.media_client.follow_redirects)
        self.assertEqual(
            self.service.media_client.headers["user-agent"],
            f"FxT2TG/{__version__} (+Telegram bot)",
        )

        sent = [SimpleNamespace(message_id=801)]
        send_mock = AsyncMock(return_value=(sent, self.post.media))
        bot = AsyncMock(username="testbot")

        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)),
            patch("fxt2tg.app.send_draft", send_mock),
        ):
            # 1. guest_preview
            guest_msg = SimpleNamespace(
                guest_query_id="guest-shared",
                from_user=SimpleNamespace(id=42),
                sender_chat=None,
                text=f"@testbot {self.post.source_url}",
                caption=None,
                reply_to_message=None,
            )
            await self.service.guest_preview(
                SimpleNamespace(guest_message=guest_msg), SimpleNamespace(bot=bot)
            )

            # 2. inline_preview
            inline_query = SimpleNamespace(
                from_user=SimpleNamespace(id=42),
                query=self.post.source_url,
                answer=AsyncMock(),
            )
            await self.service.inline_preview(
                SimpleNamespace(inline_query=inline_query), SimpleNamespace(bot=bot)
            )

            # 3. spoiler
            spoiler_update, _ = self.update_for(
                42, "/spoiler", SimpleNamespace(message_id=100)
            )
            await self.service.spoiler(spoiler_update, SimpleNamespace(bot=bot))

            # 4. _publish
            publish_update, _ = self.update_for(
                42, "/publish", SimpleNamespace(message_id=100)
            )
            await self.service.publish(publish_update, SimpleNamespace(bot=bot))

            # 5. _create_and_send
            preview_update, _ = self.update_for(42, self.post.source_url)
            await self.service.preview_link(preview_update, SimpleNamespace(bot=bot))

            # 6. ingest_to_owner
            from fxt2tg.extractor import PostReference

            await self.service.ingest_to_owner(
                bot, PostReference("x", self.post.status_id)
            )

        self.assertEqual(send_mock.await_count, 6)
        for call in send_mock.await_args_list:
            self.assertIs(call.kwargs["http_client"], self.service.media_client)

    async def test_post_shutdown_closes_media_client_after_ingest_tasks(self) -> None:
        task_started = asyncio.Event()
        release_task = asyncio.Event()
        client_was_open_during_ingest = False

        async def pending_ingest() -> None:
            nonlocal client_was_open_during_ingest
            task_started.set()
            await release_task.wait()
            client_was_open_during_ingest = not self.service.media_client.is_closed

        task = asyncio.create_task(pending_ingest())
        self.service._ingest_tasks.add(task)
        task.add_done_callback(self.service._ingest_tasks.discard)
        await task_started.wait()

        shutdown_task = asyncio.create_task(self.service.post_shutdown(SimpleNamespace()))
        await asyncio.sleep(0)
        self.assertFalse(self.service.media_client.is_closed)
        release_task.set()
        await shutdown_task

        self.assertTrue(client_was_open_during_ingest)
        self.assertTrue(self.service.media_client.is_closed)

    def test_cli_version_exits_cleanly_without_env(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch.dict("os.environ", {}, clear=True), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(buf.getvalue().strip(), __version__)

    async def test_application_enables_bounded_concurrent_updates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            application = build_application(
                Config(
                    "123:token",
                    42,
                    "@channel",
                    Path(temp_dir),
                    "https://api.fxtwitter.com",
                )
            )
            try:
                self.assertIsInstance(application.concurrent_updates, int)
                self.assertGreater(application.concurrent_updates, 1)
                self.assertEqual(application.concurrent_updates, MAX_CONCURRENT_UPDATES)
                self.assertEqual(
                    application.update_processor.max_concurrent_updates, MAX_CONCURRENT_UPDATES
                )
            finally:
                await application.post_shutdown(application)

    async def test_concurrent_updates_do_not_block_other_users(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            application = build_application(
                Config(
                    "123:token",
                    42,
                    "@channel",
                    Path(temp_dir),
                    "https://api.fxtwitter.com",
                )
            )
            service: FxT2TGBot = application.handlers[0][0].callback.__self__
            service.storage.allow_user(99)

            preview_started = asyncio.Event()
            release_preview = asyncio.Event()
            id_replied = asyncio.Event()
            inline_answered = asyncio.Event()
            preview_finished = asyncio.Event()

            async def slow_send_draft(*args, **kwargs):
                preview_started.set()
                await release_preview.wait()
                preview_finished.set()
                return [SimpleNamespace(message_id=501)], self.post.media

            async def fake_do_post(endpoint, data=None, **kwargs):
                if endpoint == "getMe":
                    return {"id": 123, "is_bot": True, "first_name": "TestBot", "username": "testbot"}
                if endpoint == "setMyCommands":
                    return True
                if endpoint == "sendMessage":
                    if data and data.get("chat_id") == 99 and "99" in str(data.get("text", "")):
                        id_replied.set()
                    return {
                        "message_id": 600,
                        "date": 2,
                        "chat": {"id": data["chat_id"], "type": "private"},
                        "text": data.get("text", ""),
                    }
                if endpoint == "answerInlineQuery":
                    if data and data.get("inline_query_id") == "inline-b":
                        inline_answered.set()
                    return True
                return True

            with (
                patch.object(type(application.bot), "_do_post", AsyncMock(side_effect=fake_do_post)),
                patch.object(service.fx, "get_post", AsyncMock(return_value=self.post)),
                patch("fxt2tg.app.send_draft", AsyncMock(side_effect=slow_send_draft)),
            ):
                await application.initialize()
                await application.start()
                try:
                    slow_update = Update.de_json(
                        {
                            "update_id": 1,
                            "message": {
                                "message_id": 10,
                                "date": 1,
                                "chat": {"id": 42, "type": "private"},
                                "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                                "text": self.post.source_url,
                            },
                        },
                        application.bot,
                    )
                    id_update = Update.de_json(
                        {
                            "update_id": 2,
                            "message": {
                                "message_id": 11,
                                "date": 2,
                                "chat": {"id": 99, "type": "private"},
                                "from": {"id": 99, "is_bot": False, "first_name": "Guest"},
                                "text": "/id",
                                "entities": [{"offset": 0, "length": 3, "type": "bot_command"}],
                            },
                        },
                        application.bot,
                    )
                    inline_update = Update.de_json(
                        {
                            "update_id": 3,
                            "inline_query": {
                                "id": "inline-b",
                                "from": {"id": 99, "is_bot": False, "first_name": "Guest"},
                                "query": "not-a-link",
                                "offset": "",
                            },
                        },
                        application.bot,
                    )

                    await application.update_queue.put(slow_update)
                    await asyncio.wait_for(preview_started.wait(), timeout=2.0)

                    await application.update_queue.put(id_update)
                    await application.update_queue.put(inline_update)
                    await asyncio.wait_for(id_replied.wait(), timeout=2.0)
                    await asyncio.wait_for(inline_answered.wait(), timeout=2.0)

                    self.assertFalse(preview_finished.is_set())
                    release_preview.set()
                    await asyncio.wait_for(preview_finished.wait(), timeout=2.0)
                finally:
                    release_preview.set()
                    await application.stop()
                    await application.shutdown()
                    service.storage.close()

    async def test_concurrent_combine_serializes_same_user_without_duplicates_or_lost_selection(
        self,
    ) -> None:
        second_post = Post(
            "2222222222222222222",
            "https://x.com/b/status/2222222222222222222",
            "第二条",
            "B",
            "b",
            (MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-b"),),
        )
        third_post = Post(
            "3333333333333333333",
            "https://x.com/c/status/3333333333333333333",
            "第三条",
            "C",
            "c",
            (MediaAsset("photo", "https://pbs.twimg.com/c.jpg", file_id="photo-c"),),
        )
        second_draft = self.service.storage.create_draft(42, second_post, "clean")
        third_draft = self.service.storage.create_draft(42, third_post, "clean")
        self.service.storage.map_messages(second_draft.id, 42, [200])
        self.service.storage.map_messages(third_draft.id, 42, [300])
        context = SimpleNamespace(bot=object())

        for msg_id in (100, 200):
            sel_update, _ = self.update_for(42, "/combine", SimpleNamespace(message_id=msg_id))
            await self.service.combine(sel_update, context)

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        send_calls = 0

        async def slow_send_draft(*args, **kwargs):
            nonlocal send_calls
            send_calls += 1
            first_started.set()
            await release_first.wait()
            return (
                [SimpleNamespace(message_id=400), SimpleNamespace(message_id=401)],
                (*self.post.media, *second_post.media),
            )

        finish_1, finish_1_msg = self.update_for(42, "/combine")
        finish_2, finish_2_msg = self.update_for(42, "/combine")
        select_3, select_3_msg = self.update_for(42, "/combine", SimpleNamespace(message_id=300))

        with patch("fxt2tg.app.send_draft", AsyncMock(side_effect=slow_send_draft)):
            task_1 = asyncio.create_task(self.service.combine(finish_1, context))
            await asyncio.wait_for(first_started.wait(), timeout=2.0)

            task_2 = asyncio.create_task(self.service.combine(finish_2, context))
            task_3 = asyncio.create_task(self.service.combine(select_3, context))
            await asyncio.sleep(0)

            self.assertEqual(send_calls, 1)
            release_first.set()
            await asyncio.gather(task_1, task_2, task_3)

        self.assertEqual(send_calls, 1)
        finish_1_msg.reply_text.assert_not_awaited()
        finish_2_msg.reply_text.assert_awaited_once_with(
            "请依次回复至少两个预览发送 /combine，选完后直接发送 /combine 生成预览。"
        )
        select_3_msg.reply_text.assert_awaited_once()
        self.assertEqual(
            [draft.id for draft, _ in self.service.storage.get_combine_selection(42)],
            [third_draft.id],
        )
        self.assertEqual(self.service._user_locks, {})

    async def test_concurrent_combine_allows_different_users_in_parallel(self) -> None:
        self.service.storage.allow_user(99)
        post_b = Post(
            "2222222222222222222",
            "https://x.com/b/status/2222222222222222222",
            "第二条",
            "B",
            "b",
            (MediaAsset("photo", "https://pbs.twimg.com/b.jpg", file_id="photo-b"),),
        )
        draft_42_b = self.service.storage.create_draft(42, post_b, "clean")
        draft_99_a = self.service.storage.create_draft(99, self.post, "clean")
        draft_99_b = self.service.storage.create_draft(99, post_b, "clean")
        self.service.storage.map_messages(draft_42_b.id, 42, [200])
        self.service.storage.map_messages(draft_99_a.id, 99, [500])
        self.service.storage.map_messages(draft_99_b.id, 99, [501])
        context = SimpleNamespace(bot=object())

        for user_id, msg_ids in ((42, (100, 200)), (99, (500, 501))):
            for msg_id in msg_ids:
                u, _ = self.update_for(user_id, "/combine", SimpleNamespace(message_id=msg_id))
                await self.service.combine(u, context)

        entered: set[int] = set()
        both_entered = asyncio.Event()

        async def parallel_send_draft(_bot, chat_id, draft, **kwargs):
            entered.add(chat_id)
            if entered == {42, 99}:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)
            return (
                [SimpleNamespace(message_id=chat_id * 10), SimpleNamespace(message_id=chat_id * 10 + 1)],
                (*self.post.media, *post_b.media),
            )

        finish_42, _ = self.update_for(42, "/combine")
        finish_99, _ = self.update_for(99, "/combine")
        with patch("fxt2tg.app.send_draft", AsyncMock(side_effect=parallel_send_draft)):
            await asyncio.gather(
                self.service.combine(finish_42, context),
                self.service.combine(finish_99, context),
            )

        self.assertTrue(both_entered.is_set())
        self.assertEqual(self.service._user_locks, {})

    async def test_concurrent_publish_deduplicates_and_republish_serializes(self) -> None:
        duplicate_draft = self.service.storage.create_draft(42, self.post, "text")
        self.service.storage.map_messages(duplicate_draft.id, 42, [101])
        context = SimpleNamespace(bot=object())

        publish_started = asyncio.Event()
        release_publish = asyncio.Event()
        publish_calls = 0

        async def slow_publish(*args, **kwargs):
            nonlocal publish_calls
            publish_calls += 1
            publish_started.set()
            await release_publish.wait()
            return [SimpleNamespace(message_id=900 + publish_calls)], self.post.media

        pub_1, pub_1_msg = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        pub_2, pub_2_msg = self.update_for(42, "/publish", SimpleNamespace(message_id=100))
        pub_3, pub_3_msg = self.update_for(42, "/publish", SimpleNamespace(message_id=101))

        with patch("fxt2tg.app.send_draft", AsyncMock(side_effect=slow_publish)):
            t1 = asyncio.create_task(self.service.publish(pub_1, context))
            await asyncio.wait_for(publish_started.wait(), timeout=2.0)
            t2 = asyncio.create_task(self.service.publish(pub_2, context))
            t3 = asyncio.create_task(self.service.publish(pub_3, context))
            await asyncio.sleep(0)
            release_publish.set()
            await asyncio.gather(t1, t2, t3)

        self.assertEqual(publish_calls, 1)
        pub_1_msg.reply_text.assert_not_awaited()
        pub_2_msg.reply_text.assert_awaited_once_with(
            "这条内容已经发布过；如需重发，请回复预览发送 /republish。"
        )
        pub_3_msg.reply_text.assert_awaited_once_with(
            "这条内容已经发布过；如需重发，请回复预览发送 /republish。"
        )
        self.assertEqual(self.service._user_locks, {})

        active = 0
        max_active = 0
        repub_1_started = asyncio.Event()
        release_repub_1 = asyncio.Event()
        repub_calls = 0

        async def serialized_republish(*args, **kwargs):
            nonlocal active, max_active, repub_calls
            active += 1
            max_active = max(max_active, active)
            repub_calls += 1
            call_num = repub_calls
            try:
                if call_num == 1:
                    repub_1_started.set()
                    await release_repub_1.wait()
                return [SimpleNamespace(message_id=910 + call_num)], self.post.media
            finally:
                active -= 1

        repub_1, repub_1_msg = self.update_for(42, "/republish", SimpleNamespace(message_id=100))
        repub_2, repub_2_msg = self.update_for(42, "/republish", SimpleNamespace(message_id=100))

        with patch("fxt2tg.app.send_draft", AsyncMock(side_effect=serialized_republish)):
            r1 = asyncio.create_task(self.service.republish(repub_1, context))
            await asyncio.wait_for(repub_1_started.wait(), timeout=2.0)
            r2 = asyncio.create_task(self.service.republish(repub_2, context))
            await asyncio.sleep(0)
            self.assertEqual(repub_calls, 1)
            release_repub_1.set()
            await asyncio.gather(r1, r2)

        self.assertEqual(repub_calls, 2)
        self.assertEqual(max_active, 1)
        repub_1_msg.reply_text.assert_not_awaited()
        repub_2_msg.reply_text.assert_not_awaited()
        rows = self.service.storage._connection.execute(
            "SELECT channel_message_ids FROM republications ORDER BY id"
        ).fetchall()
        self.assertEqual([row["channel_message_ids"] for row in rows], ["[911]", "[912]"])
        self.assertEqual(self.service._user_locks, {})

    async def test_user_lock_cleans_up_after_cancellation_and_errors(self) -> None:
        held = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with self.service._user_lock(42):
                held.set()
                await release.wait()
                raise RuntimeError("boom")

        async def waiter() -> None:
            async with self.service._user_lock(42):
                pass

        holder_task = asyncio.create_task(holder())
        await asyncio.wait_for(held.wait(), timeout=2.0)
        waiter_task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        self.assertEqual(self.service._user_locks[42][1], 2)

        waiter_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter_task
        self.assertEqual(self.service._user_locks[42][1], 1)

        release.set()
        with self.assertRaises(RuntimeError):
            await holder_task
        self.assertEqual(self.service._user_locks, {})

    async def test_application_routes_captioned_media_forwards_to_preview_link(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            application = build_application(
                Config(
                    "123:token",
                    42,
                    "@channel",
                    Path(temp_dir),
                    "https://api.fxtwitter.com",
                )
            )
            try:
                captioned_update = Update.de_json(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 2,
                            "date": 2,
                            "chat": {"id": 42, "type": "private"},
                            "from": {"id": 42, "is_bot": False, "first_name": "Owner"},
                            "photo": [
                                {
                                    "file_id": "photo-1",
                                    "file_unique_id": "u1",
                                    "width": 100,
                                    "height": 100,
                                }
                            ],
                            "caption": "❙ Source",
                            "caption_entities": [
                                {
                                    "type": "text_link",
                                    "offset": 2,
                                    "length": 6,
                                    "url": self.post.source_url,
                                }
                            ],
                        },
                    },
                    application.bot,
                )
                preview_handler = application.handlers[0][-1]
                self.assertTrue(preview_handler.check_update(captioned_update))
            finally:
                await application.post_shutdown(application)

    async def test_preview_link_reads_caption_text_link_and_multiple_links_in_order(self) -> None:
        pixiv_post = Post(
            "pixiv:10000001",
            "https://www.pixiv.net/artworks/10000001",
            "Title",
            "Artist",
            "",
            (MediaAsset("photo", "https://i.pximg.net/1.png", file_id="pixiv-1"),),
            author_url="https://www.pixiv.net/users/54321",
        )
        # Emoji before link tests UTF-16 offset alignment between text and text_link entities.
        message = SimpleNamespace(
            text=None,
            entities=(),
            caption="🔥 Source 和 https://www.pixiv.net/artworks/10000001",
            caption_entities=(
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=3,
                    length=6,
                    url="https://fxtwitter.com/a/status/1234567890123456789",
                ),
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=12,
                    length=10,
                    url="https://x.com/a/status/1234567890123456789",
                ),
            ),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object())
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)) as fx_get,
            patch.object(
                self.service.pixiv, "get_post", AsyncMock(return_value=pixiv_post)
            ) as pixiv_get,
            patch.object(self.service, "_create_and_send", AsyncMock(return_value=True)) as create,
        ):
            await self.service.preview_link(update, context)

        fx_get.assert_awaited_once_with("1234567890123456789")
        pixiv_get.assert_awaited_once_with("10000001")
        self.assertEqual(
            [call.args[2] for call in create.await_args_list],
            [self.post, pixiv_post],
        )
        message.reply_text.assert_not_awaited()

    async def test_preview_link_caps_batch_and_continues_after_individual_failure(self) -> None:
        ids = [f"100000000000000000{i}" for i in range(1, MAX_PREVIEW_LINKS + 3)]
        text = " ".join(f"x/{item}" for item in ids)
        update, message = self.update_for(42, text)
        context = SimpleNamespace(bot=object())

        async def fake_get_post(status_id: str) -> Post:
            if status_id == ids[1]:
                raise ExtractError("upstream error")
            return replace(self.post, status_id=status_id, source_url=f"https://x.com/a/status/{status_id}")

        with (
            patch.object(self.service.fx, "get_post", AsyncMock(side_effect=fake_get_post)) as fx_get,
            patch.object(self.service, "_create_and_send", AsyncMock(return_value=True)) as create,
        ):
            await self.service.preview_link(update, context)

        self.assertEqual(fx_get.await_count, MAX_PREVIEW_LINKS)
        self.assertEqual(create.await_count, MAX_PREVIEW_LINKS - 1)
        replies = [call.args[0] for call in message.reply_text.await_args_list]
        self.assertEqual(
            replies,
            [
                f"无法读取这条内容（x:{ids[1]}）。",
                f"单条消息最多同时解析 {MAX_PREVIEW_LINKS} 个链接，其余 2 个已跳过。",
            ],
        )

    async def test_text_preview_supports_text_links_and_replied_non_draft_captions(self) -> None:
        message = SimpleNamespace(
            chat_id=42,
            text="/text 链接",
            entities=(
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=6,
                    length=2,
                    url="https://phixiv.net/artworks/10000001",
                ),
            ),
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42, type="private"),
            effective_message=message,
        )
        context = SimpleNamespace(bot=object(), args=["链接"])
        with (
            patch.object(self.service.pixiv, "get_post", AsyncMock(return_value=self.post)) as get_post,
            patch.object(self.service, "_create_and_send", AsyncMock(return_value=True)) as create,
        ):
            await self.service.text_preview(update, context)

        get_post.assert_awaited_once_with("10000001")
        create.assert_awaited_once_with(update, context, self.post, "text")

        replied_forward = SimpleNamespace(
            message_id=999,
            text=None,
            caption="❙ Source",
            caption_entities=(
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=2,
                    length=6,
                    url=self.post.source_url,
                ),
            ),
        )
        reply_update, reply_msg = self.update_for(42, "/text", replied_forward)
        reply_context = SimpleNamespace(bot=object(), args=[])
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)) as fx_get,
            patch.object(self.service, "_create_and_send", AsyncMock(return_value=True)) as create,
        ):
            await self.service.text_preview(reply_update, reply_context)

        fx_get.assert_awaited_once_with(self.post.status_id)
        create.assert_awaited_once_with(reply_update, reply_context, self.post, "text")
        reply_msg.reply_text.assert_not_awaited()

    async def test_guest_preview_reads_text_link_entities_on_message_and_reply(self) -> None:
        direct_msg = SimpleNamespace(
            guest_query_id="guest-entity",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text="@testbot 原帖",
            entities=(
                MessageEntity(
                    type=MessageEntity.TEXT_LINK,
                    offset=9,
                    length=2,
                    url=self.post.source_url,
                ),
            ),
            caption=None,
            caption_entities=(),
            reply_to_message=None,
        )
        bot = AsyncMock(username="testbot")
        with (
            patch.object(self.service.fx, "get_post", AsyncMock(return_value=self.post)) as get_post,
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=101)], self.post.media)),
            ),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=direct_msg), SimpleNamespace(bot=bot)
            )
        get_post.assert_awaited_once_with(self.post.status_id)

        reply_msg = SimpleNamespace(
            guest_query_id="guest-reply-entity",
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
            text="@testbot",
            entities=(),
            caption=None,
            caption_entities=(),
            reply_to_message=SimpleNamespace(
                text=None,
                entities=(),
                caption="❙ Source",
                caption_entities=(
                    MessageEntity(
                        type=MessageEntity.TEXT_LINK,
                        offset=2,
                        length=6,
                        url="https://www.pixiv.net/artworks/10000001",
                    ),
                ),
            ),
        )
        with (
            patch.object(
                self.service.pixiv, "get_post", AsyncMock(return_value=self.post)
            ) as pixiv_get,
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=102)], self.post.media)),
            ),
        ):
            await self.service.guest_preview(
                SimpleNamespace(guest_message=reply_msg), SimpleNamespace(bot=bot)
            )
        pixiv_get.assert_awaited_once_with("10000001")

    async def test_http_ingest_queues_multiple_links_with_cap(self) -> None:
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

                ids = [f"100000000000000000{i}" for i in range(1, MAX_PREVIEW_LINKS + 2)]
                payload_text = " ".join(f"https://fxtwitter.com/a/status/{item}" for item in ids)

                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False
                ) as client:
                    with (
                        patch.object(
                            service.fx, "get_post", AsyncMock(return_value=self.post)
                        ) as fx_get,
                        patch(
                            "fxt2tg.app.send_draft",
                            AsyncMock(return_value=(sent, self.post.media)),
                        ) as send_mock,
                    ):
                        resp = await client.post(
                            "/fxt2tg/ingest",
                            headers={"Authorization": "Bearer secret-ingest-token-1234"},
                            json={"text": payload_text},
                        )
                        self.assertEqual(resp.status_code, 202)
                        body = resp.json()
                        self.assertTrue(body["ok"])
                        self.assertEqual(body["provider"], "x")
                        self.assertEqual(body["post_id"], ids[0])
                        self.assertEqual(len(body["items"]), MAX_PREVIEW_LINKS)
                        self.assertEqual(body["skipped"], 1)
                        await service.post_shutdown(SimpleNamespace())

                    self.assertEqual(fx_get.await_count, MAX_PREVIEW_LINKS)
                    self.assertEqual(send_mock.await_count, MAX_PREVIEW_LINKS)
                    bot.send_message.assert_awaited_once()
                    self.assertIn("其余 1 个已跳过", bot.send_message.await_args.args[1])
            finally:
                if service._ingest_server is not None:
                    await service.post_shutdown(SimpleNamespace())
                else:
                    await service.media_client.aclose()
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()

    async def test_http_ingest_bounds_concurrency_and_drains_queued_tasks_on_shutdown(self) -> None:
        self.assertEqual(MAX_CONCURRENT_INGEST, 4)
        self.assertEqual(MAX_PENDING_INGEST, 64)
        total_requests = MAX_CONCURRENT_INGEST * 3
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
            active = 0
            peak_active = 0
            completed = 0
            client_open_for_all = True
            saturated = asyncio.Event()
            release = asyncio.Event()

            async def fake_get_post(status_id: str) -> Post:
                nonlocal active, peak_active, completed, client_open_for_all
                active += 1
                peak_active = max(peak_active, active)
                if active == MAX_CONCURRENT_INGEST:
                    saturated.set()
                try:
                    await release.wait()
                    client_open_for_all = client_open_for_all and not service.media_client.is_closed
                    completed += 1
                    return replace(
                        self.post,
                        status_id=status_id,
                        source_url=f"https://x.com/a/status/{status_id}",
                    )
                finally:
                    active -= 1

            try:
                await service.start_ingest_server(bot)
                assert service._ingest_server is not None
                port = service._ingest_server.sockets[0].getsockname()[1]

                with (
                    patch.object(service.fx, "get_post", AsyncMock(side_effect=fake_get_post)),
                    patch(
                        "fxt2tg.app.send_draft",
                        AsyncMock(return_value=([SimpleNamespace(message_id=501)], self.post.media)),
                    ),
                ):
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{port}", trust_env=False
                    ) as client:
                        responses = await asyncio.gather(
                            *(
                                client.post(
                                    "/ingest",
                                    headers={"Authorization": "Bearer secret-ingest-token-1234"},
                                    json={"url": f"https://x.com/a/status/10000000000000000{i:02d}"},
                                )
                                for i in range(total_requests)
                            )
                        )
                    self.assertEqual([r.status_code for r in responses], [202] * total_requests)
                    await asyncio.wait_for(saturated.wait(), timeout=2.0)
                    await asyncio.sleep(0)
                    self.assertEqual(peak_active, MAX_CONCURRENT_INGEST)
                    self.assertEqual(active, MAX_CONCURRENT_INGEST)

                    shutdown_task = asyncio.create_task(service.post_shutdown(SimpleNamespace()))
                    await asyncio.sleep(0)
                    self.assertFalse(service.media_client.is_closed)
                    release.set()
                    await asyncio.wait_for(shutdown_task, timeout=5.0)

                self.assertEqual(completed, total_requests)
                self.assertEqual(peak_active, MAX_CONCURRENT_INGEST)
                self.assertTrue(client_open_for_all)
                self.assertTrue(service.media_client.is_closed)
            finally:
                release.set()
                if service._ingest_server is not None:
                    await service.post_shutdown(SimpleNamespace())
                elif not service.media_client.is_closed:
                    await service.media_client.aclose()
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()

    async def test_http_ingest_returns_429_when_pending_queue_is_full(self) -> None:
        queue_cap = MAX_CONCURRENT_INGEST + 2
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
            release = asyncio.Event()

            async def slow_get_post(status_id: str) -> Post:
                await release.wait()
                return replace(
                    self.post,
                    status_id=status_id,
                    source_url=f"https://x.com/a/status/{status_id}",
                )

            try:
                await service.start_ingest_server(bot)
                assert service._ingest_server is not None
                port = service._ingest_server.sockets[0].getsockname()[1]

                with (
                    patch("fxt2tg.app.MAX_PENDING_INGEST", queue_cap),
                    patch.object(service.fx, "get_post", AsyncMock(side_effect=slow_get_post)),
                    patch(
                        "fxt2tg.app.send_draft",
                        AsyncMock(return_value=([SimpleNamespace(message_id=501)], self.post.media)),
                    ),
                ):
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{port}", trust_env=False
                    ) as client:
                        headers = {"Authorization": "Bearer secret-ingest-token-1234"}
                        for i in range(queue_cap):
                            resp = await client.post(
                                "/ingest",
                                headers=headers,
                                json={"url": f"https://x.com/a/status/20000000000000000{i:02d}"},
                            )
                            self.assertEqual(resp.status_code, 202)
                        self.assertEqual(len(service._ingest_tasks), queue_cap)

                        unauth = await client.post("/ingest", json={"url": self.post.source_url})
                        self.assertEqual(unauth.status_code, 401)

                        invalid = await client.post("/ingest", headers=headers, content="not-a-link")
                        self.assertEqual(invalid.status_code, 400)

                        rejected = await client.post(
                            "/ingest",
                            headers=headers,
                            json={"url": "https://x.com/a/status/2000000000000000099"},
                        )
                        self.assertEqual(rejected.status_code, 429)
                        self.assertEqual(rejected.json(), {"ok": False, "error": "too_many_requests"})
                        self.assertEqual(len(service._ingest_tasks), queue_cap)

                        release.set()
                        await asyncio.gather(*tuple(service._ingest_tasks))
                        await asyncio.sleep(0)
                        self.assertEqual(len(service._ingest_tasks), 0)

                        accepted = await client.post(
                            "/ingest",
                            headers=headers,
                            json={"url": "https://x.com/a/status/2000000000000000100"},
                        )
                        self.assertEqual(accepted.status_code, 202)
                    await service.post_shutdown(SimpleNamespace())
            finally:
                release.set()
                if service._ingest_server is not None:
                    await service.post_shutdown(SimpleNamespace())
                elif not service.media_client.is_closed:
                    await service.media_client.aclose()
                    await service.fx.close()
                    await service.pixiv.close()
                    await service.telegraph.close()
                    service.storage.close()

    async def test_http_ingest_releases_semaphore_slots_after_errors(self) -> None:
        from fxt2tg.extractor import PostReference

        bot = AsyncMock()
        with patch.object(
            self.service.fx,
            "get_post",
            AsyncMock(side_effect=ExtractError("upstream failure")),
        ):
            await asyncio.gather(
                *(
                    self.service.ingest_to_owner(bot, PostReference("x", f"30000000000000000{i:02d}"))
                    for i in range(MAX_CONCURRENT_INGEST)
                )
            )

        active = 0
        all_entered = asyncio.Event()

        async def barrier_get_post(status_id: str) -> Post:
            nonlocal active
            active += 1
            if active == MAX_CONCURRENT_INGEST:
                all_entered.set()
            await asyncio.wait_for(all_entered.wait(), timeout=2.0)
            return replace(
                self.post,
                status_id=status_id,
                source_url=f"https://x.com/a/status/{status_id}",
            )

        with (
            patch.object(self.service.fx, "get_post", AsyncMock(side_effect=barrier_get_post)),
            patch(
                "fxt2tg.app.send_draft",
                AsyncMock(return_value=([SimpleNamespace(message_id=501)], self.post.media)),
            ),
        ):
            await asyncio.gather(
                *(
                    self.service.ingest_to_owner(bot, PostReference("x", f"40000000000000000{i:02d}"))
                    for i in range(MAX_CONCURRENT_INGEST)
                )
            )
        self.assertTrue(all_entered.is_set())


if __name__ == "__main__":
    unittest.main()
