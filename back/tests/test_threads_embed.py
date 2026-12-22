import unittest

from media.threads import ThreadsEmbed


class ThreadsEmbedTests(unittest.TestCase):
    def parse(self, html):
        parser = ThreadsEmbed()
        parser.feed(html)
        parser.close()
        return parser.result()

    def test_extracts_instagram_attachment_and_full_caption(self):
        result = self.parse("""
            <div class="OuterContainer OuterContainerFull">
                <div class="AvatarContainer"><img alt="@creator"></div>
                <a class="HeaderLink">Creator</a>
                <div class="BodyTextContainer">Полная подпись<br>вторая строка</div>
                <div class="LinkAttachmentOuterContainerWithImage">
                    <a href="https://l.facebook.com/l.php?u=https%3A%2F%2Fwww.instagram.com%2Freel%2FDhIIVJBRMik%2F&amp;h=test">Открыть ролик</a>
                </div>
            </div>
        """)
        self.assertEqual(result["text"], "Полная подпись\nвторая строка")
        self.assertEqual(result["title"], result["text"])
        self.assertEqual(result["uploader"], "Creator")
        self.assertEqual(result["assets"], [])
        self.assertEqual(result["attachment_url"], "https://www.instagram.com/reel/DhIIVJBRMik/")

    def test_ignores_text_urls_and_extracts_gif_and_mp4(self):
        result = self.parse("""
            <div class="OuterContainer OuterContainerFull">
                <div class="BodyTextContainer">Подпись https://www.instagram.com/reel/fake/</div>
                <div class="MediaScrollContainer">
                    <img src="https://cdninstagram.com/animation.gif">
                    <video src="https://cdninstagram.com/video.mp4"></video>
                </div>
            </div>
        """)
        self.assertNotIn("attachment_url", result)
        self.assertEqual(result["assets"], [
            {"kind": "photo", "url": "https://cdninstagram.com/animation.gif"},
            {"kind": "video", "url": "https://cdninstagram.com/video.mp4"},
        ])

    def test_clean_text_has_empty_assets_and_empty_post_has_no_text(self):
        result = self.parse("""
            <div class="OuterContainer OuterContainerFull">
                <div class="BodyTextContainer">Текстовый пост</div>
            </div>
        """)
        self.assertEqual(result["text"], "Текстовый пост")
        self.assertEqual(result["assets"], [])

        empty = self.parse('<div class="OuterContainer OuterContainerFull"></div>')
        self.assertIsNone(empty["title"])
        self.assertEqual(empty["assets"], [])
        self.assertNotIn("text", empty)


if __name__ == "__main__":
    unittest.main()
