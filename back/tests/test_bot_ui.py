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

    def test_choices_show_size_fast_and_selected_styles(self):
        keyboard = ui.choices([
            {"kind": "video", "label": "360p", "size": "~22 MB", "fast": True},
            {"kind": "audio", "label": "Audio High"},
        ], "abc", selected=0)
        first = keyboard.inline_keyboard[0][0]
        second = keyboard.inline_keyboard[1][0]
        download = keyboard.inline_keyboard[2][0]

        self.assertEqual(first.text, "360p (~22 МБ) │ Fast")
        self.assertEqual(first.callback_data, "pick:abc:0")
        self.assertEqual(first.style, "primary")
        self.assertEqual("MP3 High", second.text)
        self.assertEqual(download.callback_data, "get:abc")
        self.assertEqual(download.style, "success")

    def test_cancel_replace_and_retry_callbacks(self):
        self.assertEqual(ui.cancel("abc").inline_keyboard[0][0].style, "danger")
        replace_keyboard = ui.replace("abc").inline_keyboard
        self.assertEqual(len(replace_keyboard), 2)
        self.assertEqual(replace_keyboard[0][0].callback_data, "replace:abc")
        self.assertEqual(replace_keyboard[1][0].callback_data, "keep:abc")
        self.assertEqual(ui.retry("abc").inline_keyboard[0][0].callback_data, "retry:abc")


if __name__ == "__main__":
    unittest.main()
