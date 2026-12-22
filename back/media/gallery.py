"""Фотопосты и подготовка ZIP внутри обычной задачи скачивания."""
import logging
import re
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx

from media.formats import clean_post_title
from media.platforms import detect_platform


GALLERY_EXTRACTORS = {
    "instagram": {"post"},
    "tiktok": {"post", "vmpost"},
    "twitter": {"tweet"},
    "vk": {"wall-post"},
}
ASSET_HOSTS = {
    "instagram": ("cdninstagram.com", "fbcdn.net"),
    "threads": ("cdninstagram.com", "fbcdn.net", "fbsbx.com"),
    "tiktok": ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com",
               "byteoversea.com", "ibytedtos.com", "ibyteimg.com", "muscdn.com"),
    "twitter": ("pbs.twimg.com",),
    "vk": ("userapi.com", "vkuserphoto.ru", "vk-cdn.net", "vk.com", "vk.ru"),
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
        return clean_post_title(data.get("wall", {}).get("description")), None
    if platform == "twitter":
        text = re.sub(r"(?:\s+|^)https?://t\.co/\w+$", "", data.get("content") or "")
        author = data.get("author") or data.get("user") or {}
        nick = author.get("name") if isinstance(author, dict) else author
        handle = author.get("screen_name") if isinstance(author, dict) else author
        return clean_post_title(text, nick, handle), nick or handle
    if platform == "tiktok":
        author = data.get("author") or {}
        return clean_post_title(data.get("desc"), author.get("uniqueId"), author.get("nickname")), (
            author.get("nickname") or author.get("uniqueId")
        )
    return clean_post_title(data.get("description"), data.get("username"), data.get("fullname")), (
        data.get("fullname") or data.get("username")
    )


def extract_gallery(url, platform, proxy=None, cookie_file=None):
    """Читает фото только из отдельного поста, сохраняя порядок вложений."""
    from gallery_dl import config, extractor
    from gallery_dl.extractor.message import Message

    allowed = GALLERY_EXTRACTORS.get(platform)
    if not allowed:
        return None
    section = ("extractor", platform)
    for option, value in {
        "proxy": proxy, "cookies": cookie_file, "timeout": 12, "retries": 0,
        "audio": False, "videos": False, "previews": False, "covers": False,
        "quoted": False, "cards": False, "twitpic": False,
    }.items():
        config.set(section, option, value)
    # gallery-dl пишет в stderr, worker передаёт пользователю только свои сообщения.
    logging.getLogger("gallery-dl").setLevel(logging.CRITICAL)

    for _ in range(2):
        if detect_platform(url)["id"] != platform:
            return None
        source = extractor.find(url)
        if not source or source.category != platform or source.subcategory not in allowed:
            return None
        source.initialize()
        assets = []
        title = author = None
        redirect = None
        with closing(source.items()) as items:
            for event, link, data in items:
                if event == Message.Directory:
                    title, author = gallery_metadata(data, platform)
                elif event == Message.Queue and source.subcategory == "vmpost":
                    redirect = link
                    break
                elif event == Message.Url and is_gallery_asset_url(link, platform):
                    ext = (data.get("extension") or "").lower()
                    if ext in IMAGE_EXTENSIONS or data.get("type") == "image":
                        assets.append({"kind": "photo", "url": link})
        if assets:
            return {"title": title, "uploader": author, "assets": assets}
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


def download_asset(client, asset, path, platform, max_bytes):
    """Скачивает одно вложение в пределах оставшегося бюджета задачи."""
    url = asset["url"]
    if not is_gallery_asset_url(url, platform):
        raise GalleryError("Не удалось получить вложение из поста")
    with client.stream("GET", url) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").partition(";")[0].lower()
        media_types = IMAGE_CONTENT_TYPES if asset["kind"] == "photo" else {"video/mp4"}
        if content_type not in media_types and content_type != "application/octet-stream":
            raise GalleryError("Площадка вернула вложение в неподдерживаемом формате")
        size = 0
        with path.open("wb") as file:
            for chunk in response.iter_bytes(256 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise GalleryError("Вложения в посте превышают допустимый размер")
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
    """Записывает оригиналы в папку внутри ZIP. Для Telegram готовит совместимые фото."""
    original = path.with_suffix(".source")
    prepared = path.with_suffix(".jpg")
    remaining = max_bytes
    with httpx.Client(proxy=proxy, timeout=15, follow_redirects=False, trust_env=False) as client:
        with ZipFile(path, "w") as archive:
            for index, asset in enumerate(assets, 1):
                remaining -= download_asset(client, asset, original, platform, remaining)
                if asset["kind"] == "photo":
                    media, ext = identify_photo(original, prepared, telegram)
                else:
                    media, ext = original, "mp4"
                archive.write(media, f"{title}/{index:02d}.{ext}")
                original.unlink()
                prepared.unlink(missing_ok=True)
                progress(index, len(assets))
    if path.stat().st_size > max_bytes:
        raise GalleryError("Вложения в посте превышают допустимый размер")
