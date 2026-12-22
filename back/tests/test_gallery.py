from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import httpx
from PIL import Image

from media.gallery import instagram_gallery, is_gallery_asset_url, write_gallery
from media.threads import ThreadsEmbed


class GalleryTests(unittest.TestCase):
    def test_threads_ignores_avatar_and_other_posts(self):
        parser = ThreadsEmbed()
        parser.feed("""
            <div class="OuterContainer">
                <div class="SoloMediaContainer"><img src="parent.jpg"></div>
            </div>
            <div class="OuterContainer OuterContainerFull">
                <div class="AvatarContainer"><img src="avatar.jpg" alt="creator"></div>
                <a class="HeaderLink">Creator</a>
                <span class="BodyTextContainer">Подпись<br>к альбому</span>
                <div class="MediaScrollContainer">
                    <video><source src="actual.mp4"></video><img src="actual.jpg">
                </div>
            </div>
        """)
        self.assertEqual(parser.result(), {
            "title": "Подпись\nк альбому",
            "uploader": "Creator",
            "assets": [{"kind": "video", "url": "actual.mp4"}, {"kind": "photo", "url": "actual.jpg"}],
        })

    def test_instagram_keeps_original_photo_and_omits_author_placeholder(self):
        original = "https://cdninstagram.com/larger.jpg"
        info = {"_type": "playlist", "channel": "creator", "description": "@Creator", "entries": [
            {"formats": [], "thumbnails": [
                {"width": 200, "height": 200, "url": "https://cdninstagram.com/small.jpg"},
                {"width": 400, "height": 400, "url": original},
            ]},
            {"formats": [{"height": 720, "url": "https://cdninstagram.com/original.mp4"}]},
        ]}
        gallery = instagram_gallery(info)
        self.assertIsNone(gallery["title"])
        self.assertEqual(gallery["assets"], [
            {"kind": "photo", "url": original},
            {"kind": "video", "url": "https://cdninstagram.com/original.mp4"},
        ])

    def test_zip_contains_one_folder_and_preserves_post_order(self):
        image = BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, "PNG")
        png = image.getvalue()

        def respond(request):
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png)

        urls = ["https://pbs.twimg.com/b.png", "https://pbs.twimg.com/a.png"]
        assets = [{"kind": "photo", "url": url} for url in urls]
        client = httpx.Client(transport=httpx.MockTransport(respond))
        with TemporaryDirectory() as work, patch("media.gallery.httpx.Client", return_value=client):
            path = Path(work) / "output.zip"
            progress = []
            write_gallery(assets, path, "Подпись", "twitter", None, 10000,
                          lambda done, total: progress.append((done, total)))
            with ZipFile(path) as archive:
                self.assertEqual(archive.namelist(), ["Подпись/01.png", "Подпись/02.png"])
                self.assertEqual(archive.read("Подпись/01.png"), png)
            self.assertEqual(progress, [(1, 2), (2, 2)])
        self.assertFalse(is_gallery_asset_url("https://pbs.twimg.com.evil.example/a.png", "twitter"))
