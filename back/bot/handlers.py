import asyncio
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from html import escape
from uuid import uuid4

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand, BotCommandScopeAllGroupChats, CallbackQuery, FSInputFile,
    InputMediaAnimation, InputMediaAudio, InputMediaDocument, InputMediaPhoto, InputMediaVideo,
    LinkPreviewOptions, Message, ReplyParameters, User,
)

from fastapi import HTTPException

from media.platforms import CONTENT_LINK_REQUIRED, content_link_kind
from rate_limiter import RateLimiter

from . import ui
from .media_client import FileTooLarge, MediaClient, MediaError
from .storage import Storage


logger = logging.getLogger(__name__)
LINK = re.compile(r"(?:(all)\s+)?(https?://[^\s]+)", re.IGNORECASE)
BARE_DOWNLOAD = re.compile(r"\s*(dl|all)\s+((?:all\s+)?https?://\S+)\s*\Z", re.IGNORECASE)
GROUP_LINK = re.compile(r"\s*https?://\S+\s*\Z", re.IGNORECASE)
GROUP_CHAT_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
GROUP_ACTION = re.compile(r"groups:([0-9]{1,6})(?::(-[0-9]{1,16}))?")
SETTINGS_ACTION = re.compile(r"settings:(-[0-9]{1,16}):(auto_download|delete_source|show_sender|show_title|show_source|signature):([01])")
CAPTION_ACTION = re.compile(r"caption:([0-9]{1,16}):(show_title|show_source):([01])")
BAN_TARGET = re.compile(r"-?[1-9][0-9]{0,15}|@[a-z0-9_]{1,32}", re.IGNORECASE | re.ASCII)


async def download_block(db, user_id, chat_id):
    target = await db.banned_target(user_id, chat_id)
    if target == user_id:
        return ui.USER_BLOCKED
    if target == chat_id:
        return ui.GROUP_BLOCKED
    return None


async def remove(message):
    if message:
        with suppress(TelegramAPIError):
            await message.delete()


@dataclass
class Job:
    message: Message
    url: str
    manual: bool = False
    delete_command: bool = False
    key: str = field(default_factory=lambda: uuid4().hex[:16])
    task: asyncio.Task | None = None
    info: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    selected: int | None = None
    pending: tuple[Message, str, bool, bool] | None = None
    after_success: Callable[[], Awaitable[None]] | None = None
    prompt: Message | None = None
    status: Message | None = None
    next_edit: float = 0
    last_text: str = ""
    sending: bool = False
    touched: float = field(default_factory=time.monotonic)

    @property
    def busy(self):
        return self.task and not self.task.done()

    @property
    def reply_options(self):
        target = self.message.reply_to_message
        if self.message.chat.type in GROUP_CHAT_TYPES and isinstance(target, Message):
            return {"reply_parameters": ReplyParameters(message_id=target.message_id, allow_sending_without_reply=True)}
        return {}

    async def edit_status(self, text, markup=None):
        if self.status is None:
            self.status = await self.message.answer(text, reply_markup=markup, **self.reply_options)
        elif self.status.photo:
            await self.status.edit_caption(caption=text, reply_markup=markup)
        else:
            await self.status.edit_text(text, reply_markup=markup)

    def progress_text(self, text):
        item = self.items[self.selected]
        return f"{ui.card(self.info)}\n\n<b>{escape(ui.format_label(item))}</b>\n⏳ {escape(text)}"

    async def report(self, text):
        now = time.monotonic()
        if now < self.next_edit or self.last_text == text:
            return
        self.next_edit = now + 3
        try:
            await self.edit_status(self.progress_text(text), ui.cancel(self.key, self.can_choose_quality()))
            self.last_text = text
        except TelegramRetryAfter as error:
            self.next_edit = now + error.retry_after
        except TelegramAPIError:
            logger.warning("Не удалось обновить прогресс")

    async def clear_prompt(self):
        prompt = self.prompt
        self.prompt = self.pending = None
        await remove(prompt)

    async def stop(self):
        if self.busy:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.clear_prompt()

    async def show_choices(self):
        self.manual = True
        self.selected = None
        await self.show_card(ui.card(self.info), ui.choices(self.items, self.key))

    async def show_card(self, caption, markup):
        if not self.status.photo and self.info.get("thumbnail"):
            try:
                self.status = await self.status.edit_media(
                    media=InputMediaPhoto(media=self.info["thumbnail"], caption=caption),
                    reply_markup=markup,
                )
                return
            except TelegramBadRequest:
                pass
        await self.edit_status(caption, markup)

    def can_choose_quality(self):
        if self.manual or self.selected is None:
            return False
        item = self.items[self.selected]
        return item["kind"] != "gallery" and not item.get("original")

    async def deliver_gallery(self, path, cloud, caption):
        def upload(file):
            return FSInputFile(file) if cloud else file.as_uri()

        files = list(path.iterdir())
        audio = next((file for file in files if file.suffix in {".mp3", ".m4a"}), None)
        if audio:
            files.remove(audio)
        files.sort(key=lambda file: int(file.name.partition(".")[0]))
        types = {".mp4": InputMediaVideo, ".gif": InputMediaAnimation, ".animation.mp4": InputMediaAnimation}
        media = [
            types.get("".join(file.suffixes), InputMediaPhoto)(
                media=upload(file), caption=caption if index == 0 else None, parse_mode="HTML",
            )
            for index, file in enumerate(files)
        ]
        if len(media) == 1:
            await self.status.edit_media(media=media[0], request_timeout=1800)
        else:
            await self.send_albums(media)
            await remove(self.status)
        if audio:
            # Если Telegram отклонил дорожку, оставляем уже доставленный альбом.
            with suppress(TelegramAPIError):
                await self.message.bot(
                    self.message.answer_audio(upload(audio), **self.reply_options), request_timeout=1800,
                )

    async def send_albums(self, media):
        sent = []
        reply_options = self.reply_options
        try:
            while media:
                # GIF отправляется отдельно. В альбоме Telegram принимает 2–10 фото и видео.
                count = next((i for i, item in enumerate(media) if isinstance(item, InputMediaAnimation)), len(media))
                if count < 2:
                    item = media.pop(0)
                    send = {"animation": self.message.answer_animation, "video": self.message.answer_video,
                            "photo": self.message.answer_photo}[item.type]
                    method = send(item.media, caption=item.caption, parse_mode="HTML", **reply_options)
                    sent.append(await self.message.bot(method, request_timeout=1800))
                else:
                    size = 9 if count == 11 else min(count, 10)
                    album = self.message.answer_media_group(media[:size], **reply_options)
                    sent.extend(await self.message.bot(album, request_timeout=1800))
                    del media[:size]
        except (Exception, asyncio.CancelledError):
            for message in sent:
                await remove(message)
            raise

    async def caption(self, db, title):
        sender = None
        show_signature = True
        chat = self.message.chat
        preferences = await db.get_chat_settings(chat.id)
        if chat.type in GROUP_CHAT_TYPES:
            if preferences.show_sender:
                sender = self.message.from_user
            show_signature = not await db.group_hides_caption(chat.id)
        return ui.media_caption(
            title, sender, source_url=self.url, platform=self.info.get("platform"),
            show_signature=show_signature, show_title=preferences.show_title, show_source=preferences.show_source,
        )

    async def delete_source(self, db):
        if self.delete_command:
            self.delete_command = False
            chat = self.message.chat
            if chat.type not in GROUP_CHAT_TYPES or (await db.get_chat_settings(chat.id)).delete_source:
                await remove(self.message)

    async def deliver_text(self, db):
        footer = await self.caption(db, None)
        text = self.info["text"]
        # Сохраняем весь текст и переносы, даже если пост длиннее одного сообщения.
        chunks = []
        while text:
            chunk = text.encode("utf-16-le")[:6000].decode("utf-16-le", errors="ignore")
            chunks.append(escape(chunk))
            text = text[len(chunk):]
        if footer:
            chunks[-1] += "\n\n" + footer
        self.sending = True
        preview = LinkPreviewOptions(is_disabled=True)
        for index, chunk in enumerate(chunks):
            if index:
                await self.message.answer(chunk, link_preview_options=preview, **self.reply_options)
            else:
                await self.status.edit_text(chunk, link_preview_options=preview)
        self.status = None
        await self.delete_source(db)

    async def deliver(self, path, item, cloud, caption):
        self.sending = True
        with suppress(TelegramAPIError):
            await self.edit_status("📤 Отправляем в Telegram…")
        if item["kind"] == "gallery":
            await self.deliver_gallery(path, cloud, caption)
            return
        # Локальный Bot API сам читает файл по пути.
        media = FSInputFile(path) if cloud else path.as_uri()
        options = dict(media=media, caption=caption, parse_mode="HTML")
        if item["kind"] == "audio":
            title = self.info.get("title")
            result = InputMediaAudio(title=title[:128] if title else None, **options)
        elif item["kind"] == "animation":
            result = InputMediaAnimation(**options)
        elif path.suffix == ".mp4":
            result = InputMediaVideo(supports_streaming=True, **options)
        else:
            result = InputMediaDocument(**options)
        await self.status.edit_media(media=result, request_timeout=1800)

    async def download(self, client, db, settings):
        item = self.items[self.selected]
        chat = self.message.chat
        group_id = chat.id if chat.type in GROUP_CHAT_TYPES else None
        record = await db.begin(self.message.from_user.id, self.info["platform"], item, group_id=group_id)
        result = "failed"
        try:
            await client.prepare(self.url, item, self.report)
            path = settings.telegram_data_dir / f"{client.task_id}.mp4"
            try:
                if client.mode == "file":
                    path = await client.handoff(settings.telegram_data_dir)
                else:
                    await client.save(path, self.report)
                if client.size > client.limit:
                    raise FileTooLarge()
                caption = await self.caption(db, self.info.get("title"))
                if reason := await download_block(db, self.message.from_user.id, chat.id):
                    raise MediaError(reason)
                await self.deliver(path, item, settings.telegram_cloud_mode, caption)
                result = "sent"
            finally:
                if path.is_dir() and path.name == f"{client.task_id}.album":
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        finally:
            await db.finish(record, result, client.task_id, client.mode, client.size)

    async def execute(self, settings, db):
        if reason := await download_block(db, self.message.from_user.id, self.message.chat.id):
            await self.edit_status(ui.error(reason))
            return
        client = MediaClient(settings, self.message.from_user.id)
        self.last_text = ""
        self.next_edit = 0
        try:
            async with client.http:
                try:
                    if self.selected is None:
                        self.info = await client.info(self.url)
                        self.items = ui.formats(self.info, client.limit)
                        if not self.items:
                            if self.info.get("text"):
                                await self.deliver_text(db)
                                return
                            raise MediaError(ui.TOO_LARGE if self.info.get("formats") else "Нет доступных форматов.")
                        if len(self.items) == 1 and (self.items[0]["kind"] == "gallery" or self.items[0].get("original")):
                            self.selected = 0
                        elif not self.manual:
                            self.selected = ui.automatic_index(
                                self.items, self.info.get("source_platform") or self.info.get("platform"), self.url,
                            )
                        if self.selected is None:
                            await self.show_choices()
                        else:
                            text = "Готовим вложения…" if self.items[self.selected]["kind"] == "gallery" else "Готовим файл…"
                            await self.show_card(self.progress_text(text), ui.cancel(self.key, self.can_choose_quality()))
                        await self.delete_source(db)
                        if self.selected is None:
                            return
                    await self.download(client, db, settings)
                    self.status = None
                except (Exception, asyncio.CancelledError):
                    await client.cancel()
                    raise
        except Exception as error:
            if isinstance(error, MediaError):
                reason = str(error)
                if reason == CONTENT_LINK_REQUIRED:
                    if self.message.chat.type in GROUP_CHAT_TYPES and GROUP_LINK.fullmatch(self.message.text or ""):
                        await remove(self.status)
                        self.status = None
                    else:
                        await self.edit_status(reason)
                    return
            else:
                logger.warning("Ошибка обработки %s (%s)", client.task_id, type(error).__name__)
                reason = "Не удалось завершить загрузку. Попробуй ещё раз."
            await self.edit_status(ui.error(reason), ui.retry(self.key, bool(self.items)))
        finally:
            self.touched = time.monotonic()
            self.sending = False

    async def start(self, settings, db):
        text = "🔎 Получаем информацию…"
        if self.selected is not None:
            text = self.progress_text("Готовим файл…")
        await self.edit_status(text, ui.cancel(self.key, self.can_choose_quality()))
        self.task = asyncio.create_task(self.run(settings, db))
        self.task.add_done_callback(self.on_done)

    async def run(self, settings, db):
        await self.execute(settings, db)
        # При выборе качества или ошибке карточка остаётся активной.
        if self.status is None and self.after_success:
            await self.after_success()

    def on_done(self, task):
        if not task.cancelled() and task.exception():
            logger.warning("Не удалось ответить в Telegram (%s)", type(task.exception()).__name__)


class Dialogs:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.jobs: dict[tuple[int, int], Job] = {}
        self.group_commands = RateLimiter(
            settings.info_rate_limit_requests, settings.info_rate_limit_period_sec,
        )

    def expire(self):
        for key, job in list(self.jobs.items()):
            if not job.busy and time.monotonic() - job.touched > 3600:
                self.jobs.pop(key)

    async def search(self, message, url, manual, delete_command=False):
        self.expire()
        key = (message.chat.id, message.from_user.id)
        old = self.jobs.get(key)
        if old:
            await old.stop()
            if old.status:
                await remove(old.status)
        if message.chat.type in GROUP_CHAT_TYPES and message.chat.title:
            await self.db.remember_group(message.chat.id, message.chat.title)
        job = Job(message, url, manual=manual, delete_command=delete_command)
        self.jobs[key] = job
        await job.start(self.settings, self.db)

    async def message(self, message: Message):
        user_id = message.from_user.id
        await self.db.touch(message.from_user)
        text = (message.text or "").strip()
        command, *args = text.split(maxsplit=1) or [""]
        command = command.split("@", 1)[0].lower()
        if command in {"/start", "/help"}:
            text = ui.HELP if command == "/help" else ui.WELCOME
            return await message.answer(text, link_preview_options=LinkPreviewOptions(is_disabled=True))
        if command in {"/stats", "/users", "/groups"}:
            if not await self.db.is_admin(user_id):
                return
            if command == "/groups":
                return await self.show_groups(message.answer, page=0)
            report = await self.db.users() if command == "/users" else await self.db.stats()
            return await message.answer(report)
        if command == "/add_admin":
            if user_id != self.settings.telegram_owner_id:
                return
            argument = args[0] if args else ""
            if not argument.isdecimal() or len(argument) > 16:
                return await message.answer(ui.error("Укажи числовой Telegram ID.") + "\n<code>/add_admin 123456789</code>")
            added = await self.db.add_admin(int(argument))
            result = "✅ Права выданы." if added else ui.error("Пользователь уже админ или ещё не запускал бота.")
            return await message.answer(result)
        if command in {"/settings", "/ban", "/unban"}:
            return
        await self.download_link(message, text)

    async def show_groups(self, respond, page: int):
        size = ui.GROUP_PAGE_SIZE
        groups = await self.db.list_groups(page * size, size + 1)
        markup = ui.group_choices(groups[:size], page, len(groups) > size)
        if not groups and page == 0:
            return await respond("Группы появятся в списке после первого запроса на скачивание.", reply_markup=markup)
        await respond("<b>Настройки групп</b>\nВыбери группу из списка.", reply_markup=markup)

    async def group_settings_callback(self, query: CallbackQuery, bot: Bot):
        if not await self.db.is_admin(query.from_user.id):
            return await query.answer()
        action = GROUP_ACTION.fullmatch(query.data or "")
        if not action:
            return await query.answer(ui.error("Эта кнопка уже устарела."))
        page, chat_id = action.groups()
        group = await self.db.get_group(int(chat_id)) if chat_id else None
        if chat_id and group is None:
            return await query.answer(ui.error("Группа не найдена."))
        await query.answer()
        with suppress(TelegramBadRequest):
            if group:
                await self.show_chat_settings(
                    query.message.edit_text, bot, group.chat_id, title=group.title,
                    show_signature=not group.hide_caption,
                )
            else:
                await self.show_groups(query.message.edit_text, int(page))

    async def ban_command(self, message: Message, command: CommandObject):
        user = message.from_user
        if not user or message.sender_chat or not await self.db.is_admin(user.id):
            return
        enabled = command.command.lower() == "ban"
        address = (command.args or "").strip()
        reply = message.reply_to_message
        if BAN_TARGET.fullmatch(address):
            if address.startswith("@"):
                matches = await self.db.find_user_ids_by_username(address[1:])
                if not matches:
                    return await message.answer(ui.error("Пользователь с таким ником не найден в базе бота."))
                if len(matches) > 1:
                    return await message.answer(ui.error("Ник совпадает у нескольких пользователей. Укажи ID или ответь на сообщение."))
                target = matches[0]
            else:
                target = int(address)
        elif (not address and message.chat.type in GROUP_CHAT_TYPES and reply
              and reply.from_user and not reply.from_user.is_bot and not reply.sender_chat and not reply.forum_topic_created):
            target = reply.from_user.id
        else:
            name = "/ban" if enabled else "/unban"
            return await message.answer(
                f"<code>{name} ID</code> или <code>{name} @username</code>\n"
                f"В группе можно отправить <code>{name}</code> ответом на сообщение пользователя."
            )
        await self.db.set_ban(target, enabled)
        if enabled:
            # У пользователя могут быть задачи из нескольких чатов.
            affected = [self.jobs.pop(key) for key in list(self.jobs) if target in key]
            reason = ui.USER_BLOCKED if target > 0 else ui.GROUP_BLOCKED
            for job in affected:
                job.after_success = None
                await job.stop()
                if job.status:
                    with suppress(TelegramAPIError):
                        await job.edit_status(ui.error(reason))
        result = "Скачивание заблокировано" if enabled else "Блокировка снята"
        await message.answer(f"✅ {result}. ID <code>{target}</code>.")

    async def command_download(self, message: Message, command: CommandObject):
        await self.handle_download_command(message, command.command, command.args or "")

    async def bare_download(self, message: Message, bare: re.Match):
        name, text = bare.groups()
        await self.handle_download_command(message, name, text)

    async def handle_download_command(self, message: Message, name: str, text: str):
        if not message.from_user or message.from_user.is_bot or message.sender_chat:
            return
        if message.chat.type in GROUP_CHAT_TYPES:
            # Частые команды от одного пользователя не должны засорять чат ответами.
            try:
                self.group_commands.check(message.from_user.id)
            except HTTPException:
                return

        await self.db.touch(message.from_user)
        name = name.lower()
        if name == "all":
            text = f"all {text}"
        await self.download_link(message, text, delete_command=name == "dl")

    async def group_link(self, message: Message):
        url = message.text.strip()
        if len(url) > 2048 or not content_link_kind(url):
            return
        if await self.db.auto_download_enabled(message.chat.id):
            await self.handle_download_command(message, "dl", url)

    async def can_manage_chat(self, bot: Bot, chat_id: int, user: User | None) -> bool:
        if user is None or user.is_bot:
            return False
        if await self.db.is_admin(user.id):
            return True
        member = await bot.get_chat_member(chat_id, user.id)
        return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}

    async def show_personal_settings(self, respond, chat_id: int):
        chat = await self.db.get_chat_settings(chat_id)
        await respond(
            "⚙️ <b>Настройки подписи</b>\n\n" + ui.caption_preview(chat),
            reply_markup=ui.chat_settings_choices(chat), link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    async def show_chat_settings(self, respond, bot: Bot, chat_id: int, *, title: str, show_signature=None):
        chat = await self.db.get_chat_settings(chat_id)
        text = f"⚙️ <b>Настройки группы</b>\n{escape(title[:100])}"
        if chat.delete_source:
            with suppress(TelegramAPIError):
                member = await bot.get_chat_member(chat_id, bot.id)
                can_delete = member.status == ChatMemberStatus.CREATOR or (
                    member.status == ChatMemberStatus.ADMINISTRATOR and (
                        member.can_delete_messages or (await bot.get_chat(chat_id)).type == ChatType.GROUP
                    )
                )
                if not can_delete:
                    text += "\n\nДля автоудаления дай боту право «Удаление сообщений»."
        signature = show_signature if show_signature is not None else not await self.db.group_hides_caption(chat_id)
        await respond(
            text + "\n\n" + ui.caption_preview(chat, show_signature=signature),
            reply_markup=ui.chat_settings_choices(chat, show_signature),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    async def settings_command(self, message: Message, bot: Bot):
        chat = message.chat
        if chat.type == ChatType.PRIVATE:
            if message.from_user and message.from_user.id == chat.id:
                await self.db.touch(message.from_user)
                await self.show_personal_settings(message.answer, chat.id)
            return
        try:
            if message.sender_chat:
                allowed = message.sender_chat.id == chat.id
            else:
                allowed = await self.can_manage_chat(bot, chat.id, message.from_user)
        except TelegramAPIError:
            return
        if not allowed:
            return
        await self.show_chat_settings(message.answer, bot, chat.id, title=chat.title or "Группа")

    async def close_settings(self, query: CallbackQuery, bot: Bot):
        await query.answer()
        chat = query.message.chat
        with suppress(TelegramAPIError):
            if chat.type == ChatType.PRIVATE:
                allowed = (chat.id == query.from_user.id if query.data == "close_caption"
                           else await self.db.is_admin(query.from_user.id))
            else:
                allowed = await self.can_manage_chat(bot, chat.id, query.from_user)
            if allowed:
                await remove(query.message)

    async def personal_settings_callback(self, query: CallbackQuery):
        action = CAPTION_ACTION.fullmatch(query.data or "")
        chat_id = query.message.chat.id
        if not action or chat_id != query.from_user.id or chat_id != int(action[1]):
            return await query.answer()
        await self.db.set_chat_setting(chat_id, action[2], action[3] == "1")
        await query.answer()
        with suppress(TelegramBadRequest):
            await self.show_personal_settings(query.message.edit_text, chat_id)

    async def settings_callback(self, query: CallbackQuery, bot: Bot):
        chat = query.message.chat
        private = chat.type == ChatType.PRIVATE
        try:
            if private:
                allowed = await self.db.is_admin(query.from_user.id)
            else:
                allowed = await self.can_manage_chat(bot, chat.id, query.from_user)
        except TelegramAPIError:
            return await query.answer()
        if not allowed:
            return await query.answer()

        action = SETTINGS_ACTION.fullmatch(query.data or "")
        if not action:
            return await query.answer(ui.error("Эта кнопка уже устарела."))
        chat_id, setting, enabled = action.groups()
        chat_id = int(chat_id)
        group = None
        if private:
            group = await self.db.get_group(chat_id)
            if group is None:
                return await query.answer(ui.error("Группа не найдена."))
        elif chat.id != chat_id or setting == "signature":
            return await query.answer(ui.error("Эта кнопка недоступна в группе."))

        show_signature = not group.hide_caption if group else None
        enabled = enabled == "1"
        if setting == "signature":
            if not await self.db.set_group_caption_hidden(chat_id, not enabled):
                return await query.answer(ui.error("Группа не найдена."))
            show_signature = enabled
        else:
            await self.db.set_chat_setting(chat_id, setting, enabled)
        await query.answer()
        with suppress(TelegramBadRequest):
            await self.show_chat_settings(
                query.message.edit_text, bot, chat_id,
                title=group.title if group else chat.title or "Группа", show_signature=show_signature,
            )

    async def download_link(self, message: Message, text: str, *, delete_command=False):
        match = LINK.fullmatch(text.strip())
        if not match or len(match[2]) > 2048:
            chat = message.chat
            if chat.type in GROUP_CHAT_TYPES:
                if await self.db.auto_download_enabled(chat.id):
                    return await message.answer("Отправьте ссылку на видео.")
                if delete_command:
                    return await message.answer("Пришлите команду <code>/dl</code> и одну ссылку на видео.")
            return await message.answer("Пришлите одну ссылку на видео.")
        manual, url = match.groups()

        if reason := await download_block(self.db, message.from_user.id, message.chat.id):
            return await message.answer(ui.error(reason))
        if not content_link_kind(url):
            return await message.answer(CONTENT_LINK_REQUIRED)
        job = self.jobs.get((message.chat.id, message.from_user.id))
        if job and job.after_success:
            return await message.answer("Следующая ссылка уже в очереди. Дождись загрузки.")
        if job and job.busy:
            await job.clear_prompt()
            job.pending = (message, url, bool(manual), delete_command)
            job.prompt = await message.answer(
                "Сейчас идёт загрузка. Начать новую?", reply_markup=ui.replace(job.key),
            )
            return
        await self.search(message, url, bool(manual), delete_command)

    async def callback(self, query: CallbackQuery):
        action, _, data = query.data.partition(":")
        if action in {"home", "help"} and query.message.chat.type == ChatType.PRIVATE:
            await self.db.touch(query.from_user)
            await query.answer()
            text = ui.HELP if action == "help" else ui.WELCOME
            if query.message.html_text != text or query.message.reply_markup:
                with suppress(TelegramBadRequest):
                    await query.message.edit_text(text, link_preview_options=LinkPreviewOptions(is_disabled=True))
            return

        key, _, index = data.partition(":")
        dialog_key = (query.message.chat.id, query.from_user.id)
        if action in {"pick", "retry", "choose", "reset", "queue", "replace"}:
            if reason := await download_block(self.db, query.from_user.id, query.message.chat.id):
                return await query.answer(reason, show_alert=True)
        job = self.jobs.get(dialog_key)
        prompt = action in {"replace", "keep", "queue"}
        current = (job.prompt if prompt else job.status) if job else None
        if not current or key != job.key or current.message_id != query.message.message_id:
            text = ("Эта кнопка доступна автору запроса."
                    if query.message.chat.type in GROUP_CHAT_TYPES else "Эта кнопка уже устарела.")
            return await query.answer(ui.error(text))
        await self.db.touch(query.from_user)
        job.touched = time.monotonic()
        if job.sending and not prompt:
            return await query.answer("Файл уже отправляется.")
        await query.answer()
        # За время ответа на нажатие могла начаться отправка файла.
        if not prompt and (job.sending or job.status is None):
            return
        if prompt:
            if action == "queue" and job.pending:
                pending = job.pending

                async def start_next():
                    if self.jobs.get(dialog_key) is job:
                        self.jobs.pop(dialog_key)
                        await self.search(*pending)

                job.after_success = start_next
                if not job.busy and job.status is None:
                    await start_next()
                await job.clear_prompt()
            elif action == "replace" and job.pending:
                await self.search(*job.pending)
            else:
                await job.clear_prompt()
        elif action == "choose" and not job.manual and job.items:
            await job.stop()
            job.key = uuid4().hex[:16]
            await job.show_choices()
        elif action == "cancel":
            await job.stop()
            self.jobs.pop(dialog_key, None)
            await remove(job.status)
        elif not job.busy:
            if action == "pick" and index.isdecimal() and int(index) < len(job.items):
                job.selected = int(index)
                await job.start(self.settings, self.db)
            elif action == "reset" and job.items:
                await job.show_choices()
            elif action == "retry":
                await job.start(self.settings, self.db)


def register_handlers(dp: Dispatcher, dialogs: Dialogs):
    chat_filter = F.chat.type.in_(GROUP_CHAT_TYPES | {ChatType.PRIVATE})
    dp.message.register(dialogs.ban_command, chat_filter, Command("ban", "unban", ignore_case=True))
    dp.message.register(dialogs.command_download, chat_filter, Command("dl", "all", ignore_case=True))
    dp.message.register(dialogs.bare_download, chat_filter, F.text.regexp(BARE_DOWNLOAD).as_("bare"))
    group_filter = F.chat.type.in_(GROUP_CHAT_TYPES)
    dp.message.register(
        dialogs.settings_command, chat_filter, Command("settings", ignore_case=True),
    )
    dp.message.register(dialogs.group_link, group_filter, F.text.regexp(GROUP_LINK))
    dp.message.register(dialogs.message, F.chat.type == ChatType.PRIVATE)
    dp.callback_query.register(
        dialogs.group_settings_callback, F.message.chat.type == ChatType.PRIVATE, F.data.startswith("groups:"),
    )
    dp.callback_query.register(
        dialogs.settings_callback, F.message.chat.type.in_(GROUP_CHAT_TYPES | {ChatType.PRIVATE}),
        F.data.startswith("settings:"),
    )
    dp.callback_query.register(
        dialogs.personal_settings_callback, F.message.chat.type == ChatType.PRIVATE, F.data.startswith("caption:"),
    )
    dp.callback_query.register(
        dialogs.close_settings, F.message.chat.type.in_(GROUP_CHAT_TYPES | {ChatType.PRIVATE}),
        F.data == "close_settings",
    )
    dp.callback_query.register(
        dialogs.close_settings, F.message.chat.type == ChatType.PRIVATE, F.data == "close_caption",
    )
    dp.callback_query.register(
        dialogs.callback, F.message.chat.type.in_(GROUP_CHAT_TYPES | {ChatType.PRIVATE}), F.data,
    )


async def run(settings):
    db = Storage(settings.telegram_data_dir / "bot.db", settings.telegram_owner_id)
    session = None
    if not settings.telegram_cloud_mode:
        server = TelegramAPIServer.from_base("http://127.0.0.1:8081", is_local=True)
        session = AiohttpSession(api=server)
    bot = Bot(settings.telegram_bot_token, session=session,
              default=DefaultBotProperties(parse_mode="HTML"))
    dialogs = Dialogs(settings, db)
    dp = Dispatcher()
    register_handlers(dp, dialogs)
    async with bot:
        try:
            await db.open()
            await bot.set_my_commands([
                BotCommand(command="start", description="Главное меню"),
                BotCommand(command="help", description="Как скачать видео"),
                BotCommand(command="settings", description="Настройки подписи"),
            ])
            await bot.set_my_commands(
                [
                    BotCommand(command="dl", description="Скачать видео по ссылке"),
                    BotCommand(command="settings", description="Настройки бота в группе"),
                ],
                scope=BotCommandScopeAllGroupChats(),
            )
            await dp.start_polling(bot, handle_signals=False, close_bot_session=False, handle_as_tasks=False)
        finally:
            active = [job.stop() for job in dialogs.jobs.values() if job.busy]
            await asyncio.gather(*active, return_exceptions=True)
            await db.close()
