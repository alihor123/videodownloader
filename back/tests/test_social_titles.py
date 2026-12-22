import unittest

from media.formats import get_display_title


class SocialTitleTests(unittest.TestCase):
    def test_instagram_ignores_author_only_and_extractor_stub(self):
        info = {"title": "Video by @creator", "description": "creator",
                "uploader": "creator", "uploader_id": "creator"}
        self.assertIsNone(get_display_title(info, "instagram", telegram=True))

    def test_x_ignores_author_only_and_extractor_stub(self):
        info = {"title": "Post by @creator", "description": "https://t.co/Ab123",
                "uploader": "creator"}
        self.assertIsNone(get_display_title(info, "twitter", telegram=True))

    def test_vk_clip_ignores_author_title_but_keeps_real_caption(self):
        info = {"title": "creator", "description": "Видео от автора", "uploader": "creator"}
        self.assertEqual(get_display_title(info, "vk", telegram=True,
                                           url="https://vk.com/clip-123_456"), "Видео от автора")
        info["description"] = "creator"
        self.assertIsNone(get_display_title(info, "vk", telegram=True,
                                            url="https://vk.com/clip-123_456"))

    def test_regular_vk_video_keeps_title(self):
        info = {"title": "creator", "uploader": "creator"}
        self.assertEqual(get_display_title(info, "vk", telegram=True,
                                           url="https://vk.com/video123_456"), "creator")


if __name__ == "__main__":
    unittest.main()
