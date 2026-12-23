import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import uuid4
from zipfile import ZipFile

import httpx
from PIL import Image

from bot.handlers import Dialogs, Job
from bot.media_client import MediaClient
from config import settings
from media import router, tasks
from media.gallery import GalleryError, extract_gallery, gallery_metadata, write_gallery
from media.platforms import detect_platform, normalize_platform_url
from media.threads import instagram_attachment
from media.social_posts import vk_post


class AlbumTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        image = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, "PNG")
        self.png = image.getvalue()
        self.assets = [{"kind": "photo", "url": "https://cdninstagram.com/test.png"},
                       {"kind": "audio", "url": "https://cdninstagram.com/test.mp3"}]

    def write(self, *, telegram, track=200, limit=5000):
        def respond(request):
            if request.url.path.endswith("mp3"):
                return httpx.Response(track, headers={"Content-Type": "audio/mpeg"}, content=b"ID3test")
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=self.png)

        client = httpx.Client(transport=httpx.MockTransport(respond))
        path = self.dir / ("album" if telegram else "output.zip")
        with patch("media.gallery.httpx.Client", return_value=client):
            write_gallery(self.assets, path, "Пост", "instagram", None, limit, Mock(), telegram=telegram)
        return path

    def test_music_is_optional_and_web_zip_contains_audio(self):
        with ZipFile(self.write(telegram=False)) as archive:
            self.assertEqual(archive.namelist(), ["Пост/01.png", "Пост/music.mp3"])
        album = self.write(telegram=True, track=403)
        self.assertEqual([item.name for item in album.iterdir()], ["01.png"])

    def test_shared_budget_across_parallel_downloads(self):
        self.assets = self.assets[:1] * 3
        with self.assertRaises(GalleryError):
            self.write(telegram=True, limit=len(self.png) * 2)

    def test_extractors_preserve_order_and_append_only_music_for_photos(self):
        from gallery_dl.extractor.message import Message
        for platform, url, host, audio in [
            ("instagram", "https://www.instagram.com/p/abc/", "cdninstagram.com", {"audio_url": True}),
            ("tiktok", "https://www.tiktok.com/@abc/photo/123", "tiktokcdn.com", {"type": "audio"}),
            ("twitter", "https://x.com/abc/status/123", "pbs.twimg.com", None),
        ]:
            source = Mock(category=platform, subcategory="tweet" if platform == "twitter" else "post")

            def items():
                if platform == "tiktok":
                    yield Message.Directory, "", {"imagePost": {"images": [1]}, "music": {"playUrl": f"https://{host}/track"}}
                else:
                    yield Message.Directory, "", {"count": 2}
                yield Message.Url, f"https://{host}/photo.jpg", {"extension": "jpg"}
                if platform != "tiktok":
                    video_host = "video.twimg.com" if platform == "twitter" else host
                    yield Message.Url, f"https://{video_host}/video.mp4", {"extension": "mp4"}
                if audio and platform == "instagram":
                    track = f"https://{host}/track"
                    yield Message.Url, track, {"audio_url": track} if "audio_url" in audio else audio

            source.items.side_effect = items
            with (patch("gallery_dl.extractor.find", return_value=source),
                  patch("media.social_posts.TweetPost.from_url", return_value=source)):
                result = extract_gallery(url, platform)
            kinds = [asset["kind"] for asset in result["assets"]]
            self.assertEqual(kinds, ["photo"] + (["video"] if platform != "tiktok" else [])
                             + (["audio"] if audio else []))

    def test_attachment_rejects_non_instagram_destinations(self):
        for url in ["https://www.instagram.com.evil.example/reel/123/",
                    "https://l.facebook.com/l.php?u=https://example.com/p/123/",
                    "https://www.instagram.com/creator/"]:
            self.assertIsNone(instagram_attachment(url))

    def test_vk_only_reads_requested_post_and_keeps_mixed_order(self):
        source = Mock(root="https://vk.com", groups=("com", "-42", "8"))
        text = ("Подпись &amp; текст<br><BR />Сюжет [club42|Мегаполис].<br>"
                "[#alias|example.com/news...|https://example.com/news] #Новости")
        title = "Подпись & текст\n\nСюжет Мегаполис.\nhttps://example.com/news #Новости"
        item = {"owner_id": -42, "id": 8, "text": text, "attachments": [
            {"type": "video", "video": {"owner_id": -42, "id": 99}},
            {"type": "doc", "doc": {"ext": "gif", "preview": {"video": {"src": "https://vk.com/a.mp4"}}}},
            {"type": "photo", "photo": {"sizes": [{"url": "https://vk.com/p.jpg"}]}},
        ]}
        calls = [{"method": "wall.getById", "response": {"items": [{"owner_id": 42, "id": 8}, item]}}]
        source.request.return_value.text = json.dumps({"apiPrefetchCache": calls})
        resolve = Mock(return_value={"kind": "video", "url": "https://vk.com/v.mp4"})
        post = vk_post(source, resolve)
        source.request.assert_called_once_with("https://vk.com/wall-42_8", fatal=False)
        resolve.assert_called_once_with("https://vk.com/video-42_99")
        self.assertEqual([asset["kind"] for asset in post["assets"]], ["video", "animation", "photo"])
        self.assertEqual(post["title"], title)
        self.assertEqual(gallery_metadata({"wall": {"description": text}}, "vk"), (title, None))

    def test_vk_tries_alternate_domain_when_post_is_missing(self):
        item = {"owner_id": -42, "id": 8, "text": "Подпись"}
        page = json.dumps({"apiPrefetchCache": [
            {"method": "wall.getById", "response": {"items": [item]}},
        ]})
        for first, second in (("ru", "com"), ("com", "ru")):
            with self.subTest(first=first):
                url = f"https://vk.{first}/example?w=wall-42_8"
                self.assertEqual(normalize_platform_url(url, detect_platform(url)), f"https://vk.{first}/wall-42_8")
                source = Mock(groups=(first, "-42", "8"))
                source.request.side_effect = [Mock(ok=True, text="<html>VK</html>"), Mock(ok=True, text=page)]
                self.assertEqual(vk_post(source, Mock())["text"], "Подпись")
                self.assertEqual(source.request.call_args_list, [
                    call(f"https://vk.{first}/wall-42_8", fatal=False),
                    call(f"https://vk.{second}/wall-42_8", fatal=False),
                ])


class BotPostTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_link_waits_until_delivery(self):
        message = AsyncMock()
        message.chat.type = "private"
        message.chat.id = message.from_user.id = 42
        ready = asyncio.Event()
        dialogs = Dialogs(settings, AsyncMock())
        job = Job(message, "https://x.com/a/status/1", status=AsyncMock())
        dialogs.jobs[(42, 42)] = job

        async def running(*args):
            await ready.wait()
            job.status = None

        with patch.object(job, "execute", running), patch.object(dialogs, "search") as search:
            await job.start(settings, dialogs.db)
            url = "https://x.com/a/status/2"
            await dialogs.download_link(message, url)
            query = AsyncMock(message=job.prompt, data=f"queue:{job.key}")
            query.from_user.id = query.message.chat.id = 42
            await dialogs.callback(query)
            search.assert_not_awaited()
            ready.set()
            await job.task
            search.assert_awaited_once_with(message, url, False, False)

    async def test_old_card_is_removed_silently(self):
        message = AsyncMock()
        message.chat.type = "private"
        message.chat.id = message.from_user.id = 42
        dialogs = Dialogs(settings, AsyncMock())
        old = Job(message, "https://x.com/a/status/1", status=AsyncMock())
        dialogs.jobs[(42, 42)] = old
        with patch.object(Job, "start", new_callable=AsyncMock):
            await dialogs.search(message, "https://x.com/a/status/2", False)
        old.status.delete.assert_awaited_once()
        old.status.edit_text.assert_not_awaited()

    async def test_text_replaces_status_and_keeps_source_without_preview(self):
        message = AsyncMock()
        message.chat.type = "private"
        message.from_user.id = 42
        status = AsyncMock()
        job = Job(message, "https://x.com/a/status/1", status=status, delete_command=True)
        with patch.object(MediaClient, "info", return_value={"text": "<Текст>", "formats": []}):
            await job.execute(settings, AsyncMock())
        status.delete.assert_not_awaited()
        self.assertIsNone(job.status)
        sent = status.edit_text.await_args
        self.assertIn("&lt;Текст&gt;", sent.args[0])
        self.assertIn(job.url, sent.args[0])
        self.assertTrue(sent.kwargs["link_preview_options"].is_disabled)
        message.delete.assert_awaited_once()

    async def test_album_handoff_and_audio_after_photos(self):
        task = tasks.MediaTask(uuid4(), status="ready", format_kind="gallery",
                               telegram_user_id="42", result={"filename": "album"})
        with (tempfile.TemporaryDirectory() as work, patch.object(tasks, "TASK_ROOT", Path(work) / "tasks"),
              patch.object(settings, "telegram_data_dir", Path(work)), patch.object(router, "owned_task", return_value=task)):
            album = task.directory / "album"
            album.mkdir(parents=True)
            for name in ("01.jpg", "02.mp4", "music.m4a"):
                (album / name).write_bytes(b"test")
            result = await router.telegram_handoff(task.id, "42")
            self.assertFalse(task.directory.exists())
            path = Path(work) / result["filename"]
            message = Mock(bot=AsyncMock(side_effect=[[Mock(), Mock()], Mock()]))
            job = Job(message, "https://www.instagram.com/p/post", status=AsyncMock())
            await job.deliver_gallery(path, False, "Заголовок")
            sent = message.answer_media_group.call_args.args[0]
            self.assertEqual([item.type for item in sent], ["photo", "video"])
            self.assertEqual([item.caption for item in sent], ["Заголовок", None])
            self.assertTrue(message.answer_audio.call_args.args[0].endswith("music.m4a"))
            self.assertEqual(message.bot.await_args_list[0].args[0], message.answer_media_group.return_value)
            job.status.delete.assert_awaited_once()

    async def test_gif_is_not_sent_inside_photo_album(self):
        with tempfile.TemporaryDirectory() as work:
            for name in ("01.animation.mp4", "02.jpg", "03.jpg"):
                (Path(work) / name).write_bytes(b"test")
            message = Mock(bot=AsyncMock(side_effect=[Mock(), [Mock(), Mock()]]))
            job = Job(message, "https://vk.com/wall-1_2", status=AsyncMock())
            await job.deliver_gallery(Path(work), False, "Заголовок")
            self.assertEqual(message.answer_animation.call_args.kwargs["caption"], "Заголовок")
            self.assertEqual([item.type for item in message.answer_media_group.call_args.args[0]], ["photo", "photo"])
