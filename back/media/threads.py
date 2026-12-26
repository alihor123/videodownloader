"""Вложения поста из публичного iframe Threads."""
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from media.formats import clean_post_title
from media.platforms import THREADS_POST_PATH


HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}


class ThreadsEmbed(HTMLParser):
    """Берём вложения основного поста, без аватара и предыдущих постов ветки."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.assets = []
        self.caption = []
        self.name = []
        self.username = None
        self.attachment_url = None

    def inside(self, *classes):
        return any(set(classes).intersection(attrs) for _, attrs in self.stack)

    def main_post(self):
        return self.inside("OuterContainerFull") and sum("OuterContainer" in attrs for _, attrs in self.stack) == 1

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        styles = (values.get("class") or "").split()
        if self.main_post():
            if (tag == "a" and self.inside("LinkAttachmentOuterContainerWithImage")
                    and self.attachment_url is None):
                self.attachment_url = instagram_attachment(values.get("href") or "")
            link = values.get("src")
            kind = None
            if tag == "img" and self.inside("MediaScrollContainer", "SoloMediaContainer"):
                kind = "photo"
            elif tag == "video" or tag == "source" and any(name == "video" for name, _ in self.stack):
                if self.inside("MediaScrollContainer", "SoloMediaContainer"):
                    kind = "video"
            if kind and link:
                asset = {"kind": kind, "url": link}
                if asset not in self.assets:
                    self.assets.append(asset)
            if tag == "img" and self.inside("AvatarContainer"):
                self.username = values.get("alt")
            if tag == "br" and self.inside("BodyTextContainer"):
                self.caption.append("\n")
        if tag not in {"meta", "link", "img", "source", "br", "hr", "input", "area", "embed", "base", "wbr"}:
            self.stack.append((tag, styles))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.main_post():
            return
        if self.inside("BodyTextContainer"):
            self.caption.append(data)
        elif self.inside("HeaderLink"):
            self.name.append(data)

    def result(self):
        name = "".join(self.name).strip() or self.username
        text = clean_post_title("".join(self.caption), name, self.username)
        result = {"title": text, "uploader": name, "assets": self.assets}
        if text and not self.assets:
            result["text"] = text
        if self.attachment_url:
            result["attachment_url"] = self.attachment_url
        return result


def instagram_attachment(href):
    """Распаковываем параметр u локально, не запрашивая редирект Facebook."""
    try:
        parsed = urlsplit(href)
        if parsed.netloc.lower() == "l.facebook.com" and parsed.path == "/l.php":
            parsed = urlsplit(parse_qs(parsed.query).get("u", [""])[0])
        if (parsed.scheme == "https" and parsed.netloc.lower() in {"instagram.com", "www.instagram.com"}
                and re.fullmatch(r"/(?:reels?|p)/[A-Za-z0-9_-]+/?", parsed.path)):
            return "https://www.instagram.com" + parsed.path
    except ValueError:
        return None


def extract_threads_post(url, proxy):
    """Используем тот же /embed/, который встраивается на внешние сайты."""
    path = urlsplit(url).path
    if not THREADS_POST_PATH.fullmatch(path.rstrip("/")):
        return None
    path = path.rstrip("/").removesuffix("/embed")
    url = "https://www.threads.com" + path + ("/" if path.startswith("/share/") else "/embed/")

    with httpx.Client(proxy=proxy, timeout=12, follow_redirects=False, trust_env=False) as client:
        for _ in range(4):
            with client.stream("GET", url) as response:
                if response.has_redirect_location:
                    next_url = urlsplit(urljoin(url, response.headers["Location"]))
                    if (next_url.scheme != "https" or next_url.netloc.lower() not in HOSTS
                            or not THREADS_POST_PATH.fullmatch(next_url.path.rstrip("/"))):
                        return None
                    path = next_url.path.rstrip("/").removesuffix("/embed")
                    url = next_url._replace(path=path + "/embed/", query="", fragment="").geturl()
                    continue
                response.raise_for_status()
                if path.startswith("/share/"):
                    return None
                document = bytearray()
                for chunk in response.iter_bytes(64 * 1024):
                    document.extend(chunk)
                    if len(document) > 1024 * 1024:
                        return None
                post = ThreadsEmbed()
                post.feed(document.decode(response.encoding or "utf-8", errors="replace"))
                post.close()
                result = post.result()
                return result if post.assets or post.attachment_url or result.get("text") else None
    return None
