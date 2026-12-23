"""Фотопосты и подготовка ZIP внутри обычной задачи скачивания."""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Lock
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx

from media.formats import clean_post_title, vk_post_text
from media.platforms import detect_platform


GALLERY_EXTRACTORS = {
    "instagram": {"post", "reel"},
    "tiktok": {"post", "vmpost"},
    "twitter": {"tweet"},
    "vk": {"wall-post"},
}
ASSET_HOSTS = {
    "instagram": ("cdninstagram.com", "fbcdn.net"),
    "threads": ("cdninstagram.com", "fbcdn.net", "fbsbx.com"),
    "tiktok": ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com",
               "byteoversea.com", "ibytedtos.com", "ibyteimg.com", "muscdn.com"),
    "twitter": ("pbs.twimg.com", "video.twimg.com"),
    "vk": ("userapi.com", "vkuserphoto.ru", "vk-cdn.net", "vk.com", "vk.ru",
           "vkuser.net", "vkvideo.ru", "okcdn.ru"),
}
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "avif", "gif"}
IMAGE_CONTENT_TYPES = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/avif": "avif", "image/gif": "gif",
}


class GalleryError(ValueError):
    """Сообщение, пригодное для показа пользователю."""


def is_photo_post(url, platform):
    """Явные фотоссылки обрабатываем сразу, без лишнего запроса видео."""
    path = urlsplit(url).path
    return ((platform == "tiktok" and re.match(r"/@[^/]+/photo/\d+/?$", path))
            or (platform == "twitter" and re.fullmatch(r"/(?:[^/]+|i/web)/status/\d+/?", path))
            or (platform == "vk" and re.match(r"/wall-?\d+_\d+/?$", path)))


def is_gallery_asset_url(url, platform):
    try:
        target = urlsplit(url)
        host = target.hostname or ""
        return (target.scheme == "https" and target.port in {None, 443}
                and not (target.username or target.password)
                and any(host == domain or host.endswith("." + domain)
                        for domain in ASSET_HOSTS.get(platform, ())))
    except ValueError:
        return False


def gallery_metadata(data, platform):
    if platform == "vk":
        return vk_post_text(data.get("wall", {}).get("description")), None
    if platform == "twitter":
        text = re.sub(r"(?:\s+|^)https?://t\.co/\w+$", "", data.get("content") or "")
        author = data.get("author") or data.get("user") or {}
        nick = author.get("nick") if isinstance(author, dict) else author
        handle = (author.get("screen_name") or author.get("name")) if isinstance(author, dict) else author
        return clean_post_title(text, nick, handle), nick or handle
    if platform == "tiktok":
        author = data.get("author") or {}
        return clean_post_title(data.get("desc"), author.get("uniqueId"), author.get("nickname")), (
            author.get("nickname") or author.get("uniqueId")
        )
    return clean_post_title(data.get("description"), data.get("username"), data.get("fullname")), (
        data.get("fullname") or data.get("username")
    )


def extract_gallery(url, platform, proxy=None, cookie_file=None, resolve_video=None):
    """Читает вложения только из отдельного поста, сохраняя их порядок."""
    from gallery_dl import config, extractor
    from gallery_dl.extractor.message import Message
    from media.social_posts import TweetPost, vk_post

    allowed = GALLERY_EXTRACTORS.get(platform)
    if not allowed:
        return None
    section = ("extractor", platform)
    for option, value in {
        "proxy": proxy, "cookies": cookie_file, "timeout": 12, "retries": 0,
        "audio": "merged" if platform == "instagram" else False,
        "videos": "merged", "previews": False, "covers": False, "text-tweets": True,
        "quoted": False, "cards": False, "twitpic": False,
    }.items():
        config.set(section, option, value)
    if platform == "instagram":
        config.set(section, "sleep-request", 1)
    # gallery-dl пишет в stderr, worker передаёт пользователю только свои сообщения.
    logging.getLogger("gallery-dl").setLevel(logging.CRITICAL)

    for _ in range(2):
        if detect_platform(url)["id"] != platform:
            return None
        source = TweetPost.from_url(url) if platform == "twitter" else extractor.find(url)
        if not source or source.category != platform or source.subcategory not in allowed:
            return None
        source.initialize()
        if platform == "vk" and resolve_video:
            post = vk_post(source, resolve_video)
            if post and all(is_gallery_asset_url(asset["url"], platform) for asset in post["assets"]):
                return post
        assets = []
        audio = None
        text_only = False
        title = author = None
        redirect = None
        with closing(source.items()) as items:
            for event, link, data in items:
                if event == Message.Directory:
                    title, author = gallery_metadata(data, platform)
                    text_only = platform == "twitter" and data.get("count") == 0
                    # playUrl может отсутствовать даже при наличии блока music.
                    if platform == "tiktok" and data.get("imagePost"):
                        track = (data.get("music") or {}).get("playUrl")
                        if track and is_gallery_asset_url(track, platform):
                            audio = {"kind": "audio", "url": track}
                elif event == Message.Queue and source.subcategory == "vmpost":
                    redirect = link
                    break
                elif event == Message.Url and is_gallery_asset_url(link, platform):
                    ext = (data.get("extension") or "").lower()
                    if data.get("type") == "audio" or data.get("audio_url") == link:
                        audio = {"kind": "audio", "url": link}
                    elif ext == "mp4" or data.get("video_url") == link:
                        assets.append({"kind": "video", "url": link})
                    elif ext in IMAGE_EXTENSIONS or data.get("type") == "image":
                        assets.append({"kind": "photo", "url": link})
        if any(asset["kind"] == "photo" for asset in assets):
            if audio:
                assets.append(audio)
            return {"title": title, "uploader": author, "assets": assets}
        if title and text_only and not assets:
            return {"title": title, "text": title, "uploader": author, "assets": []}
        if not redirect:
            return None
        url = redirect
    return None


def instagram_gallery(info):
    """yt-dlp отдаёт оригиналы фото в thumbnails у элементов без видеодорожек."""
    if not info:
        return None
    entries = info.get("entries") if info.get("_type") == "playlist" else [info]
    assets = []
    for item in entries or ():
        if not item:
            continue
        formats = item.get("formats") or []
        if formats:
            candidates = [data for data in formats if not data.get("fragments")
                          and data.get("vcodec") != "none" and data.get("acodec") != "none"
                          and data.get("protocol") in {None, "http", "https"} and data.get("url")
                          and is_gallery_asset_url(data["url"], "instagram")]
            if stream := max(candidates, key=lambda data: data.get("height") or 0, default=None):
                assets.append({"kind": "video", "url": stream["url"]})
            continue
        photos = [photo for photo in item.get("thumbnails") or ()
                  if photo.get("url") and is_gallery_asset_url(photo["url"], "instagram")]
        if photo := max(photos, key=lambda data: (data.get("width") or 0) * (data.get("height") or 0), default=None):
            assets.append({"kind": "photo", "url": photo["url"]})
    if not any(asset["kind"] == "photo" for asset in assets):
        return None
    return {"title": clean_post_title(info.get("description"), info.get("channel"), info.get("uploader")),
            "uploader": info.get("uploader") or info.get("channel"), "assets": assets}


def download_asset(client, asset, path, platform, max_bytes, reserve=None):
    """Скачивает одно вложение в пределах оставшегося бюджета задачи."""
    url = asset["url"]
    if not is_gallery_asset_url(url, platform):
        raise GalleryError("Не удалось получить вложение из поста")
    with client.stream("GET", url, headers=asset.get("headers")) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").partition(";")[0].lower()
        media_types = {
            "photo": IMAGE_CONTENT_TYPES, "video": {"video/mp4"}, "animation": {"video/mp4"},
            "audio": {"audio/mpeg", "audio/mp3", "audio/mp4", "audio/x-m4a", "video/mp4"},
        }[asset["kind"]]
        if content_type not in media_types and content_type != "application/octet-stream":
            raise GalleryError("Площадка вернула вложение в неподдерживаемом формате")
        size = 0
        with path.open("wb") as file:
            for chunk in response.iter_bytes(256 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise GalleryError("Вложения в посте превышают допустимый размер")
                if reserve:
                    reserve(len(chunk))
                file.write(chunk)
    if not size:
        raise GalleryError("Площадка вернула пустой файл")
    return size


def identify_photo(original, prepared, telegram):
    from PIL import Image, ImageOps

    with Image.open(original) as image:
        ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "AVIF": "avif", "GIF": "gif"}.get(image.format)
        if not ext:
            raise GalleryError("Площадка вернула фото в неподдерживаемом формате")
        if ext == "gif" and image.is_animated:
            return original, ext
        unusual_ratio = max(image.size) > 20 * min(image.size)
        if telegram and (ext not in {"jpg", "png"} or original.stat().st_size >= 10 * 1024 ** 2
                         or image.width + image.height > 10000 or unusual_ratio):
            converted = ImageOps.exif_transpose(image).convert("RGB")
            converted.thumbnail((2560, 2560))
            width, height = converted.size
            if unusual_ratio:
                frame = Image.new("RGB", (max(width, (height + 19) // 20), max(height, (width + 19) // 20)))
                frame.paste(converted, ((frame.width - width) // 2, (frame.height - height) // 2))
                converted = frame
            converted.save(prepared, "JPEG", quality=90)
            return prepared, "jpg"
    return original, ext


def write_gallery(assets, path, title, platform, proxy, max_bytes, progress, *, telegram=False):
    """Готовит папку для бота или ZIP для браузера, сохраняя порядок вложений."""
    folder = path if telegram else path.with_suffix(".files")
    folder.mkdir()
    remaining = max_bytes
    lock = Lock()

    def reserve(size):
        nonlocal remaining
        with lock:
            if size > remaining:
                raise GalleryError("Вложения в посте превышают допустимый размер")
            remaining -= size

    def prepare(pair):
        index, asset = pair
        original = folder / f"{index:02d}.source"
        download_asset(client, asset, original, platform, max_bytes, reserve)
        if asset["kind"] == "photo":
            prepared = original.with_suffix(".jpg")
            media, ext = identify_photo(original, prepared, telegram)
            if media == prepared:
                original.unlink()
                return prepared
        else:
            ext = "animation.mp4" if telegram and asset["kind"] == "animation" else "mp4"
        return original.rename(original.with_suffix("." + ext))

    files = []
    visual = [asset for asset in assets if asset["kind"] != "audio"]
    if not visual:
        raise GalleryError("Не удалось получить вложения из поста")
    with httpx.Client(proxy=proxy, timeout=15, follow_redirects=False, trust_env=False) as client:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for file in pool.map(prepare, enumerate(visual, 1)):
                files.append(file)
                progress(len(files), len(assets))
        audio = next((item for item in assets if item["kind"] == "audio"), None)
        if audio:
            track = folder / "music.source"
            try:
                # Музыка необязательна, её отсутствие не должно ломать выдачу фото.
                download_asset(client, audio, track, platform, min(remaining, 32 * 1024 ** 2))
                with track.open("rb") as stream:
                    header = stream.read(12)
                if header[4:8] == b"ftyp":
                    files.append(track.rename(track.with_suffix(".m4a")))
                elif header.startswith(b"ID3") or (len(header) > 1 and header[0] == 255 and header[1] & 224 == 224):
                    files.append(track.rename(track.with_suffix(".mp3")))
            except (httpx.HTTPError, GalleryError):
                pass
            finally:
                track.unlink(missing_ok=True)
            progress(len(assets), len(assets))
    if telegram:
        size = sum(file.stat().st_size for file in files)
    else:
        with ZipFile(path, "w") as archive:
            for file in files:
                archive.write(file, f"{title}/{file.name}")
                file.unlink()
        folder.rmdir()
        size = path.stat().st_size
    if size > max_bytes:
        raise GalleryError("Вложения в посте превышают допустимый размер")
