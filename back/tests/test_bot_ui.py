import unittest

from aiogram.types import User

from bot import ui


class BotUiTests(unittest.TestCase):
    def test_welcome_uses_trueloader_and_colon_separators(self):
        self.assertIn("trueloader", ui.WELCOME)
        self.assertNotIn("videoloader", ui.WELCOME)
        self.assertIn("/dl@trueloaderbot ссылка</code>: скачать", ui.WELCOME)

    def test_formats_filters_large_and_keeps_unknown_size(self):
        result = ui.formats({"formats": [
            {"kind": "video", "label": "720p", "size_bytes": ui.LIMIT},
            {"kind": "audio", "label": "Audio High"},
            {"kind": "video_only", "label": "1080p", "size_bytes": 100},
            {"kind": "video", "label": "1080p", "size_bytes": ui.LIMIT + 1},
            {"kind": "other", "size_bytes": 1},
        ]})

        self.assertEqual([item["label"] for item in result], ["720p", "Audio High"])
        self.assertEqual([item["size_bytes"] for item in result], [ui.LIMIT, 0])

    def test_automatic_priority_uses_fast_then_highest_resolution_in_range(self):
        priority = [(720, True), (540, True), (480, True), (360, True),
                    (720, False), (576, False), (480, False), (360, False)]
        items = [{"kind": "video", "label": "Строка для кнопки", "fast": fast,
                  "height": 1280, "short_side": resolution, "size_bytes": 100}
                 for resolution, fast in reversed(priority)]
        while items:
            self.assertEqual(ui.automatic_index(items), len(items) - 1)
            items.pop()

    def test_manual_choice_when_preferred_size_is_large_or_unknown(self):
        video = {"kind": "video", "short_side": 720, "size_bytes": ui.AUTO_LIMIT}
        smaller = {"kind": "video", "short_side": 360, "size_bytes": 100}
        self.assertEqual(ui.automatic_index([video, smaller]), 0)
        for size in (0, ui.AUTO_LIMIT + 1):
            self.assertIsNone(ui.automatic_index([dict(video, size_bytes=size), smaller]))
        self.assertIsNone(ui.automatic_index([
            dict(video, short_side=721, fast=True), dict(video, short_side=359),
            dict(video, kind="audio"), {"kind": "video", "label": "720p"},
        ]))

    def test_unknown_size_is_automatic_for_supported_short_video_platforms(self):
        item = {"kind": "video", "short_side": 540, "size_bytes": 0}
        self.assertEqual(ui.AUTO_LIMIT, 50 * 1024 * 1024)
        for platform in ("instagram", "tiktok", "twitter"):
            self.assertEqual(ui.automatic_index([item], platform), 0)
            self.assertIsNone(ui.automatic_index([dict(item, short_side=721)], platform))
            self.assertIsNone(ui.automatic_index([dict(item, size_bytes=ui.AUTO_LIMIT + 1)], platform))
        for platform in ("youtube", "rutube", None):
            self.assertIsNone(ui.automatic_index([item], platform))

    def test_vk_unknown_size_autodownload_requires_a_clip_link(self):
        item = {"kind": "video", "short_side": 540, "size_bytes": 0}
        for url in (
            "https://vk.com/clip30014565_456240946",
            "https://vkvideo.ru/clip-74006511_456247211/",
            "https://vk.com/clips-74006511?z=clip-74006511_456247211",
            "https://m.vk.com/clips?z=clip-74006511_456247211%2Ffeed",
        ):
            self.assertEqual(ui.automatic_index([item], "vk", url), 0)
            self.assertIsNone(ui.automatic_index([dict(item, size_bytes=ui.AUTO_LIMIT + 1)], "vk", url))
            self.assertIsNone(ui.automatic_index([dict(item, short_side=1080)], "vk", url))

        for url in (
            "https://vk.com/video276849682_170681728",
            "https://vk.com/clips-74006511",
            "https://vk.com/clips?z=video-74006511_456247211",
            "https://example.com/clip30014565_456240946",
        ):
            self.assertIsNone(ui.automatic_index([item], "vk", url))

    def test_cloud_limit(self):
        item = {"kind": "video", "size_bytes": ui.CLOUD_LIMIT + 1}
        self.assertEqual(ui.formats({"formats": [item]}, ui.CLOUD_LIMIT), [])
        self.assertEqual(ui.formats({"formats": [item]}), [item])

    def test_media_caption_omits_missing_title_and_optional_lines(self):
        sender = User(id=42, is_bot=False, first_name="Имя", username="tester")
        self.assertEqual(ui.media_caption("<Клип>", sender), "<b>&lt;Клип&gt;</b>\n\nОт @tester\n\n" + ui.CAPTION)
        self.assertEqual(ui.media_caption(None, sender, show_signature=False), "От @tester")
        self.assertIsNone(ui.media_caption(" ", show_signature=False))

    def test_media_caption_links_to_original_after_sender(self):
        sender = User(id=42, is_bot=False, first_name="Имя", username="tester")
        url = 'https://youtu.be/example?x=1&y="2"'
        link = '<a href="https://youtu.be/example?x=1&amp;y=&quot;2&quot;">https://youtu.be/example?x=1&amp;y=&quot;2&quot;</a>'
        self.assertEqual(
            ui.media_caption("Клип", sender, source_url=url),
            f"<b>Клип</b>\n\nОт @tester\n{link}\n\n{ui.CAPTION}",
        )
        self.assertEqual(ui.media_caption(None, source_url=url, show_signature=False), link)

    def test_long_original_url_keeps_full_target_and_fits_caption(self):
        title = "🎬" * 300
        url = "https://youtu.be/example?" + "x" * 1300
        caption = ui.media_caption(title, source_url=url, show_signature=False)
        prefix = f'<b>{title}</b>\n\n<a href="{url}">'
        self.assertTrue(caption.startswith(prefix))
        self.assertTrue(caption.endswith("…</a>"))
        visible_link = caption.removeprefix(prefix).removesuffix("</a>")
        self.assertLessEqual(len((title + "\n\n" + visible_link).encode("utf-16-le")) // 2, 1024)

    def test_card_escapes_html_and_stays_within_caption_limit(self):
        result = ui.card({"title": "<Видео>", "uploader": "Автор & друг"})

        self.assertIn("&lt;Видео&gt;", result)
        self.assertIn("Автор &amp; друг", result)
        self.assertLessEqual(len(result), 1024)

    def test_error_escapes_html_and_uses_plain_text(self):
        self.assertEqual(ui.error("<ошибка>"), "❌ &lt;ошибка&gt;")

    def test_choices_show_only_formats_with_size_and_fast(self):
        keyboard = ui.choices([
            {"kind": "video", "label": "360p", "size": "~22 MB", "fast": True},
            {"kind": "audio", "label": "Audio High"},
        ], "abc")
        first = keyboard.inline_keyboard[0][0]
        second = keyboard.inline_keyboard[1][0]
        self.assertEqual(len(keyboard.inline_keyboard), 2)

        self.assertEqual(first.text, "360p (~22 МБ) │ Fast")
        self.assertEqual(first.callback_data, "pick:abc:0")
        self.assertEqual("MP3 High", second.text)

    def test_cancel_replace_and_retry_callbacks(self):
        self.assertEqual(ui.cancel("abc").inline_keyboard[0][0].style, "danger")
        replace_keyboard = ui.replace("abc").inline_keyboard
        self.assertEqual([row[0].callback_data for row in replace_keyboard],
                         ["queue:abc", "replace:abc", "keep:abc"])
        self.assertEqual(ui.retry("abc", True).inline_keyboard[0][0].callback_data, "retry:abc")


if __name__ == "__main__":
    unittest.main()
