import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from aiogram.types import User
from sqlalchemy import select, update

from bot.storage import BotUser, DownloadRequest, Storage, activity_windows


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.temp_dir.name) / "bot.sqlite3", owner_id=100)
        await self.storage.open()

    async def asyncTearDown(self):
        await self.storage.close()
        self.temp_dir.cleanup()

    def make_user(self, user_id: int, first_name: str = "Test") -> User:
        return User(id=user_id, is_bot=False, first_name=first_name)

    async def test_roles_and_admin_promotion(self):
        self.assertTrue(await self.storage.is_admin(100))
        self.assertFalse(await self.storage.add_admin(200))

        await self.storage.touch(self.make_user(200))
        self.assertFalse(await self.storage.is_admin(200))
        self.assertTrue(await self.storage.add_admin(200))
        self.assertTrue(await self.storage.is_admin(200))
        self.assertFalse(await self.storage.add_admin(200))

    async def test_bans_for_unseen_ids_persist_and_user_ban_takes_priority(self):
        for target in (-200, 42, 42):
            await self.storage.set_ban(target, True)
        await self.storage.close()
        await self.storage.open()
        self.assertEqual(await self.storage.banned_target(42, -200), 42)
        self.assertEqual(await self.storage.banned_target(43, -200), -200)
        self.assertEqual(await self.storage.banned_target(42, 42), 42)
        await self.storage.set_ban(42, False)
        self.assertIsNone(await self.storage.banned_target(42, -201))
        self.assertEqual(await self.storage.banned_target(42, -200), -200)

    async def test_stats_count_users_and_requests(self):
        await self.storage.touch(self.make_user(200, "Пользователь"))
        request_id = await self.storage.begin(200, "youtube", {"height": 720, "kind": "video"})
        await self.storage.finish(request_id, "sent", "task-1", "file", 1024)
        request_id = await self.storage.begin(200, "youtube", {})
        await self.storage.finish(request_id, "failed", None, None, 0)

        stats = await self.storage.stats()
        self.assertIn("Пользователи: <b>2</b>", stats)
        self.assertIn("Активные сегодня: <b>1</b>", stats)
        self.assertIn("Активные за 7 дней: <b>1</b>", stats)
        self.assertIn("Скачивания: <b>1</b>", stats)
        self.assertIn("Ошибки: <b>1</b>", stats)

    async def test_users_report_lists_active_users_and_sent_downloads(self):
        await self.storage.touch(self.make_user(200, "<имя>"))
        request_id = await self.storage.begin(200, "youtube", {})
        await self.storage.finish(request_id, "sent", "task-1", "file", 1024)

        report = await self.storage.users()

        self.assertIn("Пользователи: <b>2</b>", report)
        self.assertIn("Активные сегодня: <b>1</b>", report)
        self.assertIn("Активные за 7 дней: <b>1</b>", report)
        self.assertIn("&lt;имя&gt; · <code>200</code> · скачиваний 1", report)
        self.assertNotIn("<code>100</code>", report)

    async def test_users_report_counts_only_successful_downloads_by_person_and_group(self):
        for user_id in (200, 201):
            await self.storage.touch(self.make_user(user_id))
        group_id = -1001234567890
        other_group_id = group_id - 1
        await self.storage.remember_group(group_id, "<Группа>")
        await self.storage.remember_group(other_group_id, "Вторая")
        today, week = activity_windows()

        async def record(user_id, group_id, status, finished_at=None):
            request_id = await self.storage.begin(user_id, "youtube", {}, group_id=group_id)
            await self.storage.finish(request_id, status, None, "file", 100)
            if finished_at is not None:
                async with self.storage._session() as session:
                    await session.execute(update(DownloadRequest).where(DownloadRequest.id == request_id)
                                          .values(finished_at=finished_at))
                    await session.commit()

        await record(200, None, "sent")
        await record(200, group_id, "sent")
        await record(201, group_id, "sent", today - timedelta(seconds=1))
        await record(201, other_group_id, "sent", week - timedelta(days=1))
        await record(200, group_id, "failed")
        await record(201, group_id, "cancelled")

        report = await self.storage.users()
        self.assertIn("Всего <b>4</b> · Сегодня <b>2</b> · За 7 дней <b>3</b>", report)
        self.assertIn("Скачивали сегодня <b>1</b> · За 7 дней <b>2</b>", report)
        self.assertIn("Всего групп <b>2</b> · Скачиваний <b>3</b>", report)
        self.assertIn("Скачивали сегодня <b>1</b> · За 7 дней <b>1</b>", report)
        self.assertIn(f"&lt;Группа&gt; · <code>{group_id}</code> · скачиваний 2", report)
        self.assertIn(f"Вторая · <code>{other_group_id}</code> · скачиваний 1", report)
        self.assertIn("<code>200</code> · скачиваний 2", report)
        self.assertIn("<code>201</code> · скачиваний 2", report)

    async def test_open_adds_group_to_an_existing_download_database(self):
        path = Path(self.temp_dir.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as old:
            old.executescript("""
                CREATE TABLE download_requests (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    platform VARCHAR(64) NOT NULL,
                    height INTEGER,
                    kind VARCHAR(32),
                    label VARCHAR(255),
                    fast BOOLEAN NOT NULL,
                    status VARCHAR(32) NOT NULL,
                    task_id VARCHAR(128),
                    mode VARCHAR(32),
                    size INTEGER NOT NULL,
                    created_at DATETIME NOT NULL,
                    finished_at DATETIME
                );
                INSERT INTO download_requests
                    (id, user_id, platform, fast, status, size, created_at, finished_at)
                VALUES (1, 100, 'youtube', 0, 'sent', 10, '2025-01-01', '2025-01-01');
            """)

        storage = Storage(path, owner_id=100)
        try:
            await storage.open()
            await storage.remember_group(-100, "Группа")
            new_id = await storage.begin(100, "youtube", {}, group_id=-100)
            async with storage._session() as session:
                old_request = await session.get(DownloadRequest, 1)
                new_request = await session.get(DownloadRequest, new_id)
            self.assertEqual(old_request.status, "sent")
            self.assertIsNone(old_request.group_id)
            self.assertEqual(new_request.group_id, -100)
        finally:
            await storage.close()

    async def test_group_auto_download_is_opt_in_persistent_and_per_chat(self):
        chat_id = -1001234567890
        self.assertFalse(await self.storage.auto_download_enabled(chat_id))
        await self.storage.set_chat_setting(chat_id, "auto_download", True)
        await self.storage.close()
        await self.storage.open()
        self.assertTrue(await self.storage.auto_download_enabled(chat_id))
        self.assertFalse(await self.storage.auto_download_enabled(chat_id - 1))
        await self.storage.set_chat_setting(chat_id, "auto_download", False)
        self.assertFalse(await self.storage.auto_download_enabled(chat_id))

    async def test_chat_settings_keep_old_autodownload_and_apply_new_defaults(self):
        path = Path(self.temp_dir.name) / "legacy-settings.sqlite3"
        with closing(sqlite3.connect(path)) as old:
            old.executescript("""
                CREATE TABLE chat_settings (chat_id INTEGER PRIMARY KEY, auto_download BOOLEAN NOT NULL);
                INSERT INTO chat_settings VALUES (-100, 1);
            """)
        storage = Storage(path, owner_id=100)
        try:
            await storage.open()
            settings = await storage.get_chat_settings(-100)
            self.assertTrue(settings.auto_download)
            self.assertTrue(settings.delete_source)
            self.assertTrue(settings.show_sender)
            self.assertTrue(settings.show_title)
            self.assertTrue(settings.show_source)
            await storage.set_chat_setting(-100, "show_sender", False)
            await storage.set_chat_setting(-100, "delete_source", False)
            await storage.set_chat_setting(-100, "show_title", False)
            await storage.set_chat_setting(-100, "show_source", False)
            await storage.close()
            await storage.open()
            settings = await storage.get_chat_settings(-100)
            self.assertTrue(settings.auto_download)
            self.assertFalse(settings.delete_source)
            self.assertFalse(settings.show_sender)
            self.assertFalse(settings.show_title)
            self.assertFalse(settings.show_source)
        finally:
            await storage.close()

    async def test_group_caption_settings_survive_reopen(self):
        chat_id = -1001234567890
        await self.storage.set_chat_setting(chat_id, "auto_download", True)
        self.assertEqual(await self.storage.list_groups(0, 9), [])
        await self.storage.remember_group(chat_id, "Тестовая группа")
        self.assertFalse(await self.storage.group_hides_caption(chat_id))
        self.assertTrue(await self.storage.set_group_caption_hidden(chat_id, True))
        await self.storage.remember_group(chat_id, "Тестовая группа")
        await self.storage.close()
        await self.storage.open()
        group, = await self.storage.list_groups(0, 9)
        self.assertEqual((group.chat_id, group.title), (chat_id, "Тестовая группа"))
        self.assertTrue(group.hide_caption)
        self.assertTrue(await self.storage.auto_download_enabled(chat_id))
        self.assertFalse(await self.storage.group_hides_caption(chat_id - 1))

    async def test_concurrent_touches_preserve_admin_role(self):
        await self.storage.touch(self.make_user(200))
        await self.storage.add_admin(200)
        await asyncio.gather(*(
            self.storage.touch(self.make_user(200, f"Обновление {index}"))
            for index in range(20)
        ))
        self.assertTrue(await self.storage.is_admin(200))

    async def test_open_cancels_requests_left_started(self):
        await self.storage.touch(self.make_user(200))
        request_id = await self.storage.begin(200, "youtube", {})
        await self.storage.close()
        await self.storage.open()

        async with self.storage._session() as session:
            request = await session.get(DownloadRequest, request_id)
            owner = await session.get(BotUser, 100)
        self.assertEqual(request.status, "cancelled")
        self.assertIsNotNone(request.finished_at)
        self.assertIsNone(owner.last_seen_at)


if __name__ == "__main__":
    unittest.main()
