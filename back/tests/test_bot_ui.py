import unittest

from bot import ui


class BotUiTests(unittest.TestCase):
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

    def test_automatic_priority_uses_visible_quality(self):
        priority = [
            ("720p", True), ("480p", True), ("360p", True),
            ("720p", False), ("480p", False), ("360p", False),
        ]
        items = [{"kind": "video", "label": label, "fast": fast, "height": 1280, "size_bytes": 100}
                 for label, fast in reversed(priority)]
        while items:
            self.assertEqual(ui.automatic_index(items), len(items) - 1)
            items.pop()

    def test_manual_choice_when_preferred_size_is_large_or_unknown(self):
        video = {"kind": "video", "label": "720p", "size_bytes": ui.AUTO_LIMIT}
        smaller = {"kind": "video", "label": "360p", "size_bytes": 100}
        self.assertEqual(ui.automatic_index([video, smaller]), 0)
        for size in (0, ui.AUTO_LIMIT + 1):
            self.assertIsNone(ui.automatic_index([dict(video, size_bytes=size), smaller]))
        self.assertIsNone(ui.automatic_index([
            dict(video, label="1080p", fast=True), dict(video, label="240p"),
            dict(video, kind="audio"),
        ]))

    def test_cloud_limit(self):
        item = {"kind": "video", "size_bytes": ui.CLOUD_LIMIT + 1}
        self.assertEqual(ui.formats({"formats": [item]}, ui.CLOUD_LIMIT), [])
        self.assertEqual(ui.formats({"formats": [item]}), [item])

    def test_card_escapes_html_and_stays_within_caption_limit(self):
        result = ui.card({"title": "<Видео>", "uploader": "Автор & друг"})

        self.assertIn("&lt;Видео&gt;", result)
        self.assertIn("Автор &amp; друг", result)
        self.assertLessEqual(len(result), 1024)

    def test_error_escapes_html_in_quote(self):
        self.assertEqual(ui.error("<ошибка>"), "❌ <blockquote>&lt;ошибка&gt;</blockquote>")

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
        self.assertEqual(len(replace_keyboard), 2)
        self.assertEqual(replace_keyboard[0][0].callback_data, "replace:abc")
        self.assertEqual(replace_keyboard[1][0].callback_data, "keep:abc")
        self.assertEqual(ui.retry("abc", True).inline_keyboard[0][0].callback_data, "retry:abc")


if __name__ == "__main__":
    unittest.main()
