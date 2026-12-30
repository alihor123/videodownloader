import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import CommandObject
from aiogram.types import BotFullInfo, CallbackQuery, Chat, ForumTopicCreated, InputMediaPhoto, Message, Update, User

from app import app
from bot import ui
from bot.handlers import Dialogs, Job, register_handlers
from bot.media_client import MediaClient, MediaError
from bot.storage import Storage
from config import settings
from media import tasks
from media.platforms import CONTENT_LINK_REQUIRED


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_ban_stops_downloads_and_blocks_group_and_user_requests(self):
        url = "https://youtu.be/uMDILUrRK-k"
        with tempfile.TemporaryDirectory() as folder:
            db = Storage(Path(folder) / "bot.db", owner_id=100)
            await db.open()
            self.addAsyncCleanup(db.close)
            dialogs = Dialogs(settings, db)
            group = Chat(id=-200, type="supergroup")
            user = User(id=42, is_bot=False, first_name="Alice")
            request = AsyncMock(chat=group, from_user=user)
            operator = AsyncMock(chat=group, from_user=user, sender_chat=None)
            await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="42"))
            self.assertIsNone(await db.banned_target(42, group.id))
            operator.answer.assert_not_awaited()
            operator.from_user = User(id=100, is_bot=False, first_name="Owner")
            old = AsyncMock(status=None, after_success=AsyncMock())
            dialogs.jobs[(group.id, user.id)] = old
            await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="42"))
            old.stop.assert_awaited_once()
            self.assertIsNone(old.after_success)
            self.assertFalse(dialogs.jobs)
            with patch.object(dialogs, "search", new_callable=AsyncMock) as search:
                await dialogs.download_link(request, url)
                request.answer.assert_awaited_once_with(ui.error(ui.USER_BLOCKED))
                query = AsyncMock(data="pick:old:0", message=request, from_user=user)
                await dialogs.callback(query)
                query.answer.assert_awaited_once_with(ui.USER_BLOCKED, show_alert=True)
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="unban", args="42"))
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="-200"))
                request.answer.reset_mock()
                await dialogs.download_link(request, url)
                request.answer.assert_awaited_once_with(ui.error(ui.GROUP_BLOCKED))
                search.assert_not_awaited()
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="unban", args="-200"))
                await dialogs.download_link(request, url)
                search.assert_awaited_once_with(request, url, False, False)
            await db.close()

    async def test_ban_by_username_uses_id_and_refuses_ambiguous_names(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Storage(Path(folder) / "bot.db", owner_id=100)
            await db.open()
            try:
                dialogs = Dialogs(settings, db)
                user = User(id=42, is_bot=False, first_name="Alice", username="Some_Name")
                operator = AsyncMock(from_user=user, sender_chat=None)
                await db.touch(user)
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="@SOME_NAME"))
                operator.answer.assert_not_awaited()
                self.assertIsNone(await db.banned_target(42, -200))

                operator.from_user = User(id=100, is_bot=False, first_name="Owner")
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="@SOME_NAME"))
                self.assertEqual(await db.banned_target(42, -200), 42)

                await db.touch(user.model_copy(update={"username": "New_Name"}))
                self.assertEqual(await db.banned_target(42, -200), 42)
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="UNBAN", args="@new_name"))
                self.assertIsNone(await db.banned_target(42, -200))

                await db.touch(user.model_copy(update={"id": 43, "username": "NEW_NAME"}))
                await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="@new_name"))
                self.assertIn("нескольких пользователей", operator.answer.await_args.args[0])
                self.assertIsNone(await db.banned_target(42, -200))
                self.assertIsNone(await db.banned_target(43, -200))

                await dialogs.ban_command(operator, CommandObject(prefix="/", command="ban", args="@missing"))
                self.assertIn("не найден в базе", operator.answer.await_args.args[0])
            finally:
                await db.close()

    async def test_ban_by_group_reply_ignores_topic_creation_messages(self):
        db = AsyncMock()
        db.is_admin.return_value = True
        dialogs = Dialogs(settings, db)
        dp = Dispatcher()
        register_handlers(dp, dialogs)
        now = datetime.now(timezone.utc)
        group = Chat(id=-200, type="supergroup")
        author = User(id=42, is_bot=False, first_name="Alice")
        target = Message(message_id=7, date=now, chat=group, from_user=author)
        operator = Message(message_id=8, date=now, chat=group, text="/ban", reply_to_message=target,
                           from_user=User(id=100, is_bot=False, first_name="Owner"))
        topic = ForumTopicCreated(name="Topic", icon_color=0)
        topic_message = target.model_copy(update={"forum_topic_created": topic})
        async with Bot("100:fake") as bot:
            with patch.object(Message, "answer", new_callable=AsyncMock):
                await dp.feed_update(bot, Update(update_id=1, message=operator))
                db.set_ban.assert_awaited_once_with(author.id, True)

                db.set_ban.reset_mock()
                unban = operator.model_copy(update={"text": "/unban"})
                await dp.feed_update(bot, Update(update_id=2, message=unban))
                db.set_ban.assert_awaited_once_with(author.id, False)

                db.set_ban.reset_mock()
                on_topic = operator.model_copy(update={"reply_to_message": topic_message})
                await dp.feed_update(bot, Update(update_id=3, message=on_topic))
                db.set_ban.assert_not_awaited()

    async def test_private_task_access_and_cancel(self):
        headers = {"Authorization": "Bearer test", "X-Telegram-User-Id": "123"}
        task_id = uuid4()
        endpoint = f"/api/telegram/download-tasks/{task_id}"
        with patch.object(settings, "telegram_api_secret", "test"), patch.object(tasks, "TASKS", {}), patch.object(tasks, "QUEUES", {}):
            with patch("media.router.TASKS", tasks.TASKS):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    self.assertEqual((await api.get(endpoint)).status_code, 401)
                    silent = await api.post("/api/telegram/download-tasks", headers=headers, json={
                        "url": "https://youtu.be/uMDILUrRK-k", "format": {"height": 720, "kind": "video_only"},
                    })
                    self.assertEqual(silent.status_code, 400)
                    response = await api.post("/api/telegram/download-tasks", headers=headers, json={
                        "url": "https://youtu.be/uMDILUrRK-k", "task_id": task_id.hex,
                        "format": {"height": 720, "kind": "video"},
                    })
                    self.assertEqual(response.status_code, 200)
                    for suffix in ("", "/download"):
                        other = dict(headers, **{"X-Telegram-User-Id": "456"})
                        self.assertEqual((await api.get(endpoint + suffix, headers=other)).status_code, 404)
                        public = endpoint.replace("telegram", "media")
                        self.assertEqual((await api.get(public + suffix)).status_code, 404)
                    self.assertEqual((await api.delete(public)).status_code, 404)
                    self.assertEqual((await api.delete(endpoint, headers=other)).status_code, 404)
                    self.assertEqual((await api.delete(endpoint, headers=headers)).json()["status"], "cancelled")

    async def test_downloads_apply_caption_setting_and_clean_temp_file(self):
        for kind, mode, hidden in (("video", "fast", False), ("video", "file", False),
                                   ("audio", "file", False), ("video", "file", True)):
            with self.subTest(kind=kind, mode=mode, hidden=hidden), tempfile.TemporaryDirectory() as folder:
                config = SimpleNamespace(telegram_data_dir=Path(folder), telegram_cloud_mode=False)
                message = AsyncMock()
                message.from_user.id = 42
                message.chat.type = "supergroup" if hidden else "private"
                message.chat.id = -100 if hidden else 42
                item = {"kind": kind, "ext": "m4a" if kind == "audio" else "mp4", "height": 128, "fast": mode == "fast"}
                job = Job(message, "https://youtu.be/uMDILUrRK-k", selected=0, items=[item])
                job.status = AsyncMock()
                job.info = {"platform": "youtube", "title": "Проверка"}
                db = AsyncMock()
                db.begin.return_value = 1
                db.group_hides_caption.return_value = hidden
                db.get_chat_settings.return_value = SimpleNamespace(show_sender=True, show_title=True, show_source=True)
                message.from_user = User(id=42, is_bot=False, first_name="Test", username="tester")

                def respond(request):
                    if request.url.path.endswith("/handoff"):
                        path = Path(folder) / ("result." + item["ext"])
                        path.write_bytes(b"video")
                        return httpx.Response(200, json={"filename": path.name})
                    if request.method == "POST":
                        return httpx.Response(200, json={"status": "ready", "delivery_mode": mode})
                    return httpx.Response(200, content=b"video")

                with patch("bot.media_client.httpx.AsyncClient", return_value=httpx.AsyncClient(
                    transport=httpx.MockTransport(respond), base_url="http://test/api/telegram"
                )):
                    client = MediaClient(settings, 42)
                    async with client.http:
                        await job.download(client, db, config)
                self.assertEqual(client.limit, ui.LIMIT)
                media = job.status.edit_media.await_args.kwargs["media"]
                self.assertEqual(media.type, kind)
                original = f'<a href="{job.url}">Источник (youtube)</a>'
                self.assertEqual(
                    media.caption, f"<b>Проверка</b>\n\nОт @tester\n{original}" if hidden
                    else f"<b>Проверка</b>\n\n{original}\n\n{ui.CAPTION}",
                )
                message.answer_video.assert_not_awaited()
                message.answer_audio.assert_not_awaited()
                db.begin.assert_awaited_once_with(42, "youtube", item, group_id=-100 if hidden else None)
                db.finish.assert_awaited_once_with(1, "sent", client.task_id, mode, 5)
                self.assertEqual(list(Path(folder).iterdir()), [])

    async def test_quality_button_starts_download_and_edits_photo_caption(self):
        message = AsyncMock()
        status = AsyncMock()
        status.photo = [object()]
        status.message_id = 42
        job = Job(message, "https://youtu.be/uMDILUrRK-k", status=status, items=[{"kind": "video"}])
        dialogs = Dialogs(settings, AsyncMock())
        dialogs.jobs[(status.chat.id, 100)] = job
        query = AsyncMock()
        query.from_user.id = 100
        query.data = f"pick:{job.key}:0"
        query.message = status

        with patch.object(job, "execute", new_callable=AsyncMock) as execute:
            await dialogs.callback(query)
            await job.task
            execute.assert_awaited_once()

        self.assertEqual(job.selected, 0)
        status.edit_caption.assert_awaited_once()
        status.delete.assert_not_awaited()
        message.answer.assert_not_awaited()

    async def test_automatic_download_can_switch_to_manual_without_second_lookup(self):
        dialogs = Dialogs(settings, AsyncMock())
        message = AsyncMock()
        message.from_user.id = 42
        message.text = "https://youtu.be/uMDILUrRK-k"
        status = message.answer.return_value
        status.photo = None
        status.message_id = 123
        started = asyncio.Event()
        info = {"platform": "youtube", "formats": [
            {"kind": "video", "label": "720p", "short_side": 720, "size_bytes": 1024},
            {"kind": "video", "label": "360p", "short_side": 360, "fast": True, "size_bytes": 512},
        ]}

        async def preparing(url, item, report):
            await report("Скачиваем видео · 25%")
            started.set()
            await asyncio.Event().wait()

        with patch.object(MediaClient, "info", return_value=info) as lookup, \
                patch.object(MediaClient, "prepare", side_effect=preparing), \
                patch.object(MediaClient, "cancel") as cancel:
            await dialogs.message(message)
            job = dialogs.jobs[(message.chat.id, 42)]
            await asyncio.wait_for(started.wait(), timeout=3)
            self.assertEqual(job.selected, 1)
            buttons = status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([row[0].text for row in buttons], ["Выбрать качество", "Отмена"])
            query = AsyncMock()
            status.chat.id = message.chat.id
            query.message = status
            query.from_user.id = 42
            query.data = buttons[0][0].callback_data
            await dialogs.callback(query)
            cancel.assert_awaited_once()
            lookup.assert_awaited_once()
            self.assertTrue(job.manual)
            self.assertIsNone(job.selected)
            self.assertEqual(len(status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard), 2)
            status.delete.assert_not_awaited()
            dialogs.db.finish.assert_awaited_once()
            self.assertEqual(dialogs.db.finish.await_args.args[1], "cancelled")

    async def test_all_prefix_and_plain_text(self):
        dialogs = Dialogs(settings, AsyncMock())
        message = AsyncMock()
        message.from_user.id = 42
        url = "https://youtu.be/uMDILUrRK-k"
        info = {"formats": [{"kind": "video", "label": "720p", "short_side": 720, "size_bytes": 1024}]}
        with patch.object(MediaClient, "info", return_value=info) as lookup, \
                patch.object(Job, "download") as download:
            for prefix in ("all ", "All  ", "ALL\n"):
                message.text = prefix + url
                await dialogs.message(message)
                await dialogs.jobs[(message.chat.id, 42)].task
                lookup.assert_awaited_with(url)
                download.assert_not_awaited()
        for message.text in ("Привет", "all", url + " " + url):
            await dialogs.message(message)
            message.answer.assert_awaited_with("Пришлите одну ссылку на видео.")
        message.delete.assert_not_awaited()

    async def test_group_dispatch_and_rate_limit(self):
        db = AsyncMock()
        db.auto_download_enabled.return_value = False
        dialogs = Dialogs(settings, db)
        dialogs.group_commands.max_requests = 1
        dp = Dispatcher()
        register_handlers(dp, dialogs)
        bot = Bot("100:fake")
        bot._me = BotFullInfo.model_construct(id=100, is_bot=True, first_name="Bot", username="trueloaderbot")
        url = "https://youtu.be/uMDILUrRK-k"

        async def send(number, text, chat_id=-200, user_id=42, chat_type="group", sender_chat=None):
            await dp.feed_update(bot, Update(update_id=number, message=Message(
                message_id=number, date=datetime.now(timezone.utc), text=text,
                chat=Chat(id=chat_id, type=chat_type),
                from_user=User(id=user_id, is_bot=False, first_name="Test"),
                sender_chat=sender_chat,
            )))

        async with bot:
            with patch.object(Message, "answer", new_callable=AsyncMock) as answer, \
                    patch.object(Job, "execute", new_callable=AsyncMock) as execute:
                await send(1, url)
                await send(2, f"/dl@otherbot {url}")
                await send(3, "/users")
                await send(4, f"/dl {url}", sender_chat=Chat(id=-200, type="group"))
                answer.assert_not_awaited()

                await send(5, f"/dl {url}")
                await send(6, f"/dl@trueloaderbot {url}", chat_id=-300, chat_type="supergroup")
                await send(7, f"/dl@trueloaderbot all {url}", user_id=43, chat_id=-300, chat_type="supergroup")
                await send(8, f"DL {url}", user_id=44)
                await send(9, f"all {url}", user_id=45)
                await send(10, f"/all@trueloaderbot {url}", user_id=46)
                await send(11, f"dl {url}", chat_id=-300, chat_type="supergroup")
                await asyncio.gather(*(job.task for job in dialogs.jobs.values()))

                modes = {key: job.manual for key, job in dialogs.jobs.items()}
                self.assertEqual(modes, {
                    (-200, 42): False, (-300, 43): True,
                    (-200, 44): False, (-200, 45): True, (-200, 46): True,
                })
                self.assertEqual(execute.await_count, 5)
                self.assertEqual(answer.await_count, 5)

    async def test_private_settings_update_caption_preview_and_keep_group_preferences_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Storage(Path(folder) / "bot.db", owner_id=100)
            await db.open()
            try:
                dialogs = Dialogs(settings, db)
                dp = Dispatcher()
                register_handlers(dp, dialogs)
                private = Chat(id=42, type="private")
                group = Chat(id=-200, type="supergroup")
                user = User(id=42, is_bot=False, first_name="Test")
                command = Message(message_id=1, date=datetime.now(timezone.utc), chat=private, text="/settings", from_user=user)
                async with Bot("100:fake") as bot:
                    with (patch.object(Message, "answer", new_callable=AsyncMock) as answer,
                          patch.object(Message, "edit_text", new_callable=AsyncMock) as edit,
                          patch.object(CallbackQuery, "answer", new_callable=AsyncMock)):
                        await dp.feed_update(bot, Update(update_id=1, message=command))
                        self.assertIn("Источник (youtube)", answer.await_args.args[0])
                        self.assertEqual(len(answer.await_args.kwargs["reply_markup"].inline_keyboard), 3)
                        callback = CallbackQuery(id="click", from_user=user, chat_instance="sample", message=command,
                                                 data="caption:42:show_source:0")
                        await dp.feed_update(bot, Update(update_id=2, callback_query=callback))
                        self.assertNotIn("Источник (youtube)", edit.await_args.args[0])
                        self.assertIn(ui.CAPTION, edit.await_args.args[0])
                        await dp.feed_update(bot, Update(update_id=3, callback_query=callback.model_copy(
                            update={"data": "caption:43:show_title:0"},
                        )))
                        edit.assert_awaited_once()
                        self.assertTrue((await db.get_chat_settings(43)).show_title)

                url = "https://youtu.be/uMDILUrRK-k"
                self.assertNotIn(url, await Job(command, url).caption(db, "Видео"))
                self.assertIn(url, await Job(command.model_copy(update={"chat": group}), url).caption(db, "Видео"))
            finally:
                await db.close()

    async def test_text_post_is_preserved_when_all_footer_lines_are_disabled(self):
        db = AsyncMock()
        db.get_chat_settings.return_value = SimpleNamespace(show_sender=False, show_title=False, show_source=False)
        db.group_hides_caption.return_value = True
        message = AsyncMock(chat=Chat(id=-200, type="supergroup"))
        status = AsyncMock()
        job = Job(message, "https://x.com/author/status/123", status=status, info={"text": "Текст поста"})
        await job.deliver_text(db)
        self.assertEqual(status.edit_text.await_args.args[0], "Текст поста")

    async def test_group_settings_accept_both_admin_roles_and_block_signature_changes(self):
        db = AsyncMock()
        group = SimpleNamespace(chat_id=-200, title="Test", hide_caption=False)
        db.get_group.return_value = group
        db.get_chat_settings.return_value = SimpleNamespace(
            chat_id=-200, auto_download=True, delete_source=False, show_sender=True, show_title=True, show_source=True,
        )
        db.group_hides_caption.return_value = False
        db.set_chat_setting.side_effect = lambda _, key, enabled: setattr(db.get_chat_settings.return_value, key, enabled)
        db.is_admin.side_effect = lambda user_id: user_id == 44
        dialogs = Dialogs(settings, db)
        bot = AsyncMock(id=100)
        bot.get_chat_member.side_effect = lambda chat_id, user_id: SimpleNamespace(
            status="administrator" if user_id == 43 else "member"
        )
        chat = Chat(id=-200, type="supergroup", title="Test")
        message = AsyncMock(chat=chat, sender_chat=None)
        message.from_user = User(id=42, is_bot=False, first_name="Test")
        await dialogs.settings_command(message, bot)
        message.answer.assert_not_awaited()

        message.from_user = User(id=43, is_bot=False, first_name="Test")
        await dialogs.settings_command(message, bot)
        buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(len(buttons), 6)
        self.assertEqual(buttons[-1][0].text, "Закрыть")
        self.assertEqual(buttons[0][0].callback_data, "settings:-200:auto_download:0")

        query = AsyncMock(message=message)
        query.data = "settings:-200:auto_download:0"
        query.from_user = User(id=42, is_bot=False, first_name="Test")
        await dialogs.settings_callback(query, bot)
        db.set_chat_setting.assert_not_awaited()
        query.answer.assert_awaited_once_with()

        query.from_user = message.from_user
        await dialogs.settings_callback(query, bot)
        db.set_chat_setting.assert_awaited_once_with(-200, "auto_download", False)
        query.data = "settings:-200:show_title:0"
        await dialogs.settings_callback(query, bot)
        preview = query.message.edit_text.await_args.args[0]
        self.assertNotIn("Пример названия видео", preview)
        self.assertIn("Источник (youtube)", preview)
        self.assertIn(ui.CAPTION, preview)

        query.from_user = User(id=44, is_bot=False, first_name="Admin")
        query.data = "settings:-200:signature:0"
        await dialogs.settings_callback(query, bot)
        db.set_group_caption_hidden.assert_not_awaited()

        message.chat = Chat(id=44, type="private")
        await dialogs.settings_callback(query, bot)
        db.set_group_caption_hidden.assert_awaited_once_with(-200, True)

    async def test_close_settings_deletes_menu_without_sending_confirmation(self):
        db = AsyncMock()
        db.is_admin.return_value = False
        dialogs = Dialogs(settings, db)
        bot = AsyncMock()
        bot.get_chat_member.return_value = SimpleNamespace(status="member")
        query = AsyncMock(message=AsyncMock(chat=Chat(id=-200, type="supergroup")))
        query.from_user = User(id=42, is_bot=False, first_name="Test")
        await dialogs.close_settings(query, bot)
        query.message.delete.assert_not_awaited()

        bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
        await dialogs.close_settings(query, bot)
        query.message.delete.assert_awaited_once()
        query.answer.assert_awaited_with()
        query.message.answer.assert_not_awaited()
        query.message.edit_text.assert_not_awaited()

        db.is_admin.return_value = True
        query.message = AsyncMock(chat=Chat(id=42, type="private"))
        await dialogs.close_settings(query, bot)
        query.message.delete.assert_awaited_once()
        query.message.answer.assert_not_awaited()

    async def test_group_download_hint_reflects_auto_download_setting(self):
        db = AsyncMock()
        dialogs = Dialogs(settings, db)
        message = AsyncMock(chat=Chat(id=-200, type="supergroup"))
        db.auto_download_enabled.return_value = True
        await dialogs.download_link(message, "", delete_command=True)
        message.answer.assert_awaited_with("Отправьте ссылку на видео.")
        db.auto_download_enabled.return_value = False
        await dialogs.download_link(message, "", delete_command=True)
        message.answer.assert_awaited_with("Пришлите команду <code>/dl</code> и одну ссылку на видео.")

    async def test_dl_deletes_only_after_card_and_keeps_downloading_if_forbidden(self):
        for chat_type, chat_id in (("private", 42), ("supergroup", -200)):
            with self.subTest(chat_type=chat_type):
                bot = Bot("100:fake")
                bot._me = BotFullInfo.model_construct(id=100, is_bot=True, first_name="Bot", username="trueloaderbot")
                db = AsyncMock()
                db.get_chat_settings.return_value = SimpleNamespace(delete_source=True)
                dialogs = Dialogs(settings, db)
                dp = Dispatcher()
                register_handlers(dp, dialogs)
                chat = Chat(id=chat_id, type=chat_type)
                now = datetime.now(timezone.utc)
                user = User(id=42, is_bot=False, first_name="Test")
                name = "dl" if chat_type == "private" else "/dl@trueloaderbot"
                target = Message(message_id=6, date=now, chat=chat) if chat_type == "supergroup" else None
                command = Message(message_id=7, date=now, chat=chat, from_user=user,
                                  text=f"{name} https://youtu.be/uMDILUrRK-k", reply_to_message=target)
                status = Message(message_id=8, date=now, chat=chat)
                info = {"platform": "youtube", "formats": [
                    {"kind": "video", "label": "360p", "short_side": 360, "fast": True, "size_bytes": 512},
                ]}
                calls = []

                async def show_card(*args, **kwargs):
                    calls.append("card")

                async def delete_command(self):
                    calls.append(("delete", self.message_id))
                    if chat_type == "supergroup":
                        raise TelegramForbiddenError(method=None, message="not enough rights")

                async def download(*args, **kwargs):
                    calls.append("download")

                async with bot:
                    with (patch.object(Message, "answer", new=AsyncMock(return_value=status)) as answer,
                          patch.object(Message, "reply", new=AsyncMock(return_value=status)) as reply,
                          patch.object(Message, "edit_text", new=AsyncMock(side_effect=show_card)),
                          patch.object(Message, "delete", new=delete_command),
                          patch.object(MediaClient, "info", return_value=info),
                          patch.object(MediaClient, "cancel", new_callable=AsyncMock) as cancel,
                          patch.object(Job, "download", new=AsyncMock(side_effect=download))):
                        await dp.feed_update(bot, Update(update_id=1, message=command))
                        job = dialogs.jobs[(chat_id, 42)]
                        await job.task
                        self.assertEqual(calls, ["card", ("delete", 7), "download"])
                        answer.assert_awaited_once()
                        reply_parameters = answer.await_args.kwargs.get("reply_parameters")
                        if target:
                            self.assertEqual(reply_parameters.message_id, target.message_id)
                            self.assertTrue(reply_parameters.allow_sending_without_reply)
                        else:
                            self.assertIsNone(reply_parameters)
                        reply.assert_not_awaited()
                        self.assertIsNone(job.status)
                        cancel.assert_not_awaited()

    async def test_group_profile_is_ignored_and_dl_asks_for_a_post(self):
        db = AsyncMock()
        dialogs = Dialogs(settings, db)
        url = "https://x.com/author"
        message = AsyncMock(chat=Chat(id=-200, type="supergroup"), text=url,
                            from_user=User(id=42, is_bot=False, first_name="Test"), sender_chat=None)
        with patch.object(dialogs, "search", new_callable=AsyncMock) as search:
            await dialogs.group_link(message)
            db.auto_download_enabled.assert_not_awaited()
            message.answer.assert_not_awaited()
            await dialogs.handle_download_command(message, "dl", url)
            message.answer.assert_awaited_once_with(CONTENT_LINK_REQUIRED)
            search.assert_not_awaited()
            message.delete.assert_not_awaited()

    async def test_group_short_link_to_profile_removes_only_the_status(self):
        db = AsyncMock()
        db.auto_download_enabled.return_value = True
        dialogs = Dialogs(settings, db)
        url = "https://vm.tiktok.com/Example/"
        message = AsyncMock(chat=Chat(id=-200, type="supergroup"), text=url,
                            from_user=User(id=42, is_bot=False, first_name="Test"), sender_chat=None)
        with (patch.object(MediaClient, "info", side_effect=MediaError(CONTENT_LINK_REQUIRED)),
              patch.object(MediaClient, "cancel", new_callable=AsyncMock)):
            await dialogs.group_link(message)
            job = dialogs.jobs[(-200, 42)]
            await job.task
        message.answer.assert_awaited_once()
        message.answer.return_value.delete.assert_awaited_once()
        message.delete.assert_not_awaited()
        self.assertIsNone(job.status)

    async def test_album_replies_to_original_message_after_source_deletion(self):
        bot = Bot("100:fake")
        chat = Chat(id=-200, type="supergroup")
        now = datetime.now(timezone.utc)
        target = Message(message_id=6, date=now, chat=chat)
        command = Message(message_id=7, date=now, chat=chat, reply_to_message=target).as_(bot)
        job = Job(command, "https://instagram.com/p/Example")
        async with bot:
            with patch.object(Bot, "__call__", new=AsyncMock(return_value=[])) as send:
                await job.send_albums([InputMediaPhoto(media="photo1"), InputMediaPhoto(media="photo2")])
        request = send.await_args.args[0]
        self.assertEqual(request.reply_parameters.message_id, target.message_id)
        self.assertTrue(request.reply_parameters.allow_sending_without_reply)

    async def test_dl_request_stays_if_video_lookup_fails(self):
        dialogs = Dialogs(settings, AsyncMock())
        message = AsyncMock()
        message.chat.type = "private"
        message.chat.id = 42
        message.sender_chat = None
        message.from_user.id = 42
        message.from_user.is_bot = False
        with (patch.object(MediaClient, "info", side_effect=MediaError("Видео недоступно")),
              patch.object(MediaClient, "cancel", new_callable=AsyncMock)):
            await dialogs.command_download(message, CommandObject(
                prefix="/", command="dl", args="https://youtu.be/uMDILUrRK-k",
            ))
            await dialogs.jobs[(42, 42)].task
            message.delete.assert_not_awaited()

    async def test_group_buttons_require_original_chat_and_author(self):
        dialogs = Dialogs(settings, AsyncMock())
        message = AsyncMock()
        message.chat.type = "group"
        message.chat.id = -100
        message.chat.title = "Тестовая группа"
        message.from_user.id = 42
        message.text = "/dl https://youtu.be/uMDILUrRK-k"
        status = message.answer.return_value
        status.chat.type = "group"
        status.chat.id = -100
        status.message_id = 7
        status.photo = None
        with patch.object(Job, "execute", new_callable=AsyncMock):
            await dialogs.search(message, "https://youtu.be/uMDILUrRK-k", False)
            job = dialogs.jobs[(-100, 42)]
            await job.task
        dialogs.db.remember_group.assert_awaited_once_with(-100, "Тестовая группа")
        for user_id, chat_id in ((43, -100), (42, -101)):
            query = AsyncMock()
            query.from_user.id = user_id
            query.message.chat.type = "group"
            query.message.chat.id = chat_id
            query.message.message_id = 7
            query.data = f"cancel:{job.key}"
            await dialogs.callback(query)
            query.answer.assert_awaited_with("❌ Эта кнопка доступна автору запроса.")
        self.assertIn((-100, 42), dialogs.jobs)
        status.edit_text.assert_not_awaited()

        query = AsyncMock()
        query.from_user.id = 42
        query.message = status
        query.data = f"cancel:{job.key}"
        await dialogs.callback(query)
        status.delete.assert_awaited_once()
        status.edit_text.assert_not_awaited()
        self.assertNotIn((-100, 42), dialogs.jobs)

    async def test_users_report_requires_admin(self):
        db = AsyncMock()
        dialogs = Dialogs(settings, db)
        message = AsyncMock()
        message.from_user.id = 42
        db.is_admin.return_value = False
        for text in ("/users", "/stats", "/groups", "/add_admin 123", "/settings", "/ban", "/unban", "/STATS\t123"):
            message.text = text
            await dialogs.message(message)
        message.answer.assert_not_awaited()
        db.users.assert_not_awaited()
        db.stats.assert_not_awaited()
        db.list_groups.assert_not_awaited()
        db.add_admin.assert_not_awaited()

        message.text = "/users"
        db.is_admin.return_value = True
        db.users.return_value = "Список пользователей"
        await dialogs.message(message)
        db.users.assert_awaited_once()
        message.answer.assert_awaited_with("Список пользователей")

    async def test_group_settings_require_system_admin_on_command_and_button(self):
        db = AsyncMock()
        dialogs = Dialogs(settings, db)
        message = AsyncMock()
        message.from_user.id = 42
        message.text = "/groups"
        query = AsyncMock()
        query.from_user.id = 42
        query.data = "groups:0:-100"

        db.is_admin.return_value = False
        await dialogs.message(message)
        await dialogs.group_settings_callback(query, AsyncMock())
        query.answer.assert_awaited_once_with()
        db.list_groups.assert_not_awaited()
        db.set_group_caption_hidden.assert_not_awaited()

        db.is_admin.return_value = True
        db.get_group.return_value = SimpleNamespace(chat_id=-100, title="Группа", hide_caption=False)
        db.list_groups.return_value = [db.get_group.return_value]
        db.get_chat_settings.return_value = SimpleNamespace(
            chat_id=-100, auto_download=False, delete_source=False, show_sender=True, show_title=True, show_source=True,
        )
        await dialogs.message(message)
        markup = message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, query.data)
        await dialogs.group_settings_callback(query, AsyncMock())
        db.set_group_caption_hidden.assert_not_awaited()
        query.message.edit_text.assert_awaited_once()
        keyboard = query.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("settings:-100:signature:0", [row[0].callback_data for row in keyboard])

    async def test_oversize_stream(self):
        def respond(request):
            return httpx.Response(200, headers={"Content-Length": str(ui.LIMIT + 1)})

        with patch("bot.media_client.httpx.AsyncClient", return_value=httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://test/api/telegram"
        )):
            client = MediaClient(settings, 42)
            async with client.http:
                with self.assertRaises(MediaError):
                    await client.save(Path("unused"), AsyncMock())
