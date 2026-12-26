import re
from functools import cache
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit


# Один список для проверки ссылок, worker и подсказок на фронте.
PLATFORMS = [
    {"id": "youtube", "name": "YouTube", "domains": ["youtube.com", "youtu.be", "youtube-nocookie.com"]},
    {"id": "rutube", "name": "Rutube", "domains": ["rutube.ru"]},
    {"id": "vk", "name": "VK Видео", "domains": ["vk.com", "vkvideo.ru", "vk.ru"]},
    {"id": "twitter", "name": "X / Twitter", "domains": ["x.com", "twitter.com", "t.co", "amp.twimg.com"]},
    {"id": "tiktok", "name": "TikTok", "domains": ["tiktok.com", "tiktokv.com"]},
    {"id": "instagram", "name": "Instagram", "domains": ["instagram.com", "instagr.am"]},
    {"id": "threads", "name": "Threads", "domains": ["threads.com", "threads.net"]},
]

CONTENT_LINK_REQUIRED = "Пришлите ссылку на конкретное видео или пост."
INSTAGRAM_SHARE_PATH = re.compile(r"/share/(?:(?:p|reels?)/)?[A-Za-z0-9_-]+")
INSTAGRAM_POST_PATH = re.compile(r"/(?:[A-Za-z0-9_.]+/)?(?:p|reels?|tv)/(?!audio(?:/|$))[A-Za-z0-9_-]+"
                                 r"(?:/embed(?:/captioned)?)?")
THREADS_POST_PATH = re.compile(r"/(?:@[\w.]+/post|t|share)/[\w-]+(?:/embed)?")
THREADS_SHARE_PATH = re.compile(r"/share/[\w-]+(?:/embed)?")
VK_POST_ID = r"(?:video|clip|wall)-?[0-9]+_[0-9]+"
TIKTOK_MOBILE_VIDEO_PATH = re.compile(r"/v/([0-9]+)\.html")
TIKTOK_MAIN_HOSTS = {"tiktok.com", "m.tiktok.com", "www.tiktok.com"}

# Только экстракторы отдельных публикаций, которые разрешены в worker.
CONTENT_EXTRACTOR_KEYS = {
    "youtube": ("Youtube",),
    "rutube": ("Rutube", "RutubeEmbed"),
    "vk": ("VK",),
    "twitter": ("Twitter", "TwitterCard", "TwitterAmplify"),
    "tiktok": ("TikTok",),
    "instagram": ("Instagram",),
}


def detect_platform(url):
    """Проверяем настоящий hostname: youtube.com.example.org не подходит."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            raise ValueError()
        if parsed.port not in {None, 80, 443}:
            raise ValueError()
        for platform in PLATFORMS:
            if any(host == domain or host.endswith("." + domain) for domain in platform["domains"]):
                return platform
    except ValueError:
        pass
    raise ValueError("Эта ссылка не поддерживается")


def vk_overlay_post(query):
    for key in ("z", "w"):
        for value in query.get(key, []):
            post = value.split("/", 1)[0]
            if re.fullmatch(VK_POST_ID, post):
                return post
    return None


@cache
def content_extractors(platform_id):
    from yt_dlp.extractor import get_info_extractor

    return tuple(get_info_extractor(key) for key in CONTENT_EXTRACTOR_KEYS[platform_id])


def get_video_url(url):
    """Убирает playlist из YouTube-ссылки, когда в ней уже указан ролик."""
    parsed = urlsplit(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == "v" and value for key, value in query):
        return url
    query = [(key, value) for key, value in query if key != "list"]
    return urlunsplit(parsed._replace(query=urlencode(query)))


def content_link_kind(url):
    """Распознаём отдельную публикацию или короткую ссылку без запроса к площадке."""
    try:
        platform = detect_platform(url)
    except ValueError:
        return None

    platform_id = platform["id"]
    parsed = urlsplit(url)
    host = parsed.hostname.rstrip(".")
    path = parsed.path.rstrip("/")

    if platform_id == "twitter" and host == "t.co":
        return "short" if re.fullmatch(r"/[A-Za-z0-9]+", path) else None
    if platform_id == "tiktok" and host in {"vm.tiktok.com", "vt.tiktok.com"}:
        return "short" if re.fullmatch(r"/[A-Za-z0-9_]+", path) else None
    if platform_id == "tiktok" and host in TIKTOK_MAIN_HOSTS:
        if re.fullmatch(r"/t/[A-Za-z0-9_]+", path):
            return "short"
        if re.fullmatch(r"/@[\w.-]+/photo/[0-9]+", path):
            return "post"
    if platform_id == "instagram" and INSTAGRAM_SHARE_PATH.fullmatch(path):
        return "short"
    if platform_id == "instagram" and re.search(r"/reels?/audio(?:/|$)", path):
        return None
    if platform_id == "threads":
        if THREADS_SHARE_PATH.fullmatch(path):
            return "short"
        return "post" if THREADS_POST_PATH.fullmatch(path) else None

    normalized = normalize_platform_url(url, platform)
    if platform_id == "youtube":
        normalized = get_video_url(normalized)
    if platform_id == "vk" and re.fullmatch(r"/wall-?[0-9]+_[0-9]+/?", urlsplit(normalized).path):
        return "post"
    # suitable проверяет только строку адреса. Получение данных начинается в worker.
    return "post" if any(extractor.suitable(normalized) for extractor in content_extractors(platform_id)) else None


def is_vk_clip(url: str) -> bool:
    """Распознаёт ссылку на отдельный клип, в том числе открытый поверх страницы."""
    try:
        if detect_platform(url)["id"] != "vk":
            return False
    except ValueError:
        return False

    parsed = urlsplit(url)
    clip = r"clip-?[0-9]+_[0-9]+"
    if re.fullmatch(clip, parsed.path.strip("/")):
        return True
    overlay = vk_overlay_post(parse_qs(parsed.query))
    return bool(overlay and re.fullmatch(clip, overlay))


def normalize_platform_url(url, platform):
    """Исправляет известные публичные варианты ссылок до передачи в yt-dlp."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    if platform["id"] == "tiktok":
        mobile = TIKTOK_MOBILE_VIDEO_PATH.fullmatch(parsed.path.rstrip("/"))
        if host in TIKTOK_MAIN_HOSTS and mobile:
            return urlunsplit(parsed._replace(scheme="https", netloc="www.tiktok.com", path=f"/share/video/{mobile[1]}"))
        if host in TIKTOK_MAIN_HOSTS - {"www.tiktok.com"}:
            parsed = parsed._replace(scheme="https", netloc="www.tiktok.com")
        if re.fullmatch(r"/embed/v2/[0-9]+/?", parsed.path):
            parsed = parsed._replace(path=parsed.path.replace("/embed/v2/", "/embed/", 1))
        return urlunsplit(parsed)
    if platform["id"] == "instagram":
        if host in {"instagr.am", "www.instagr.am", "m.instagram.com"}:
            parsed = parsed._replace(scheme="https", netloc="www.instagram.com")
        path = parsed.path.rstrip("/")
        if INSTAGRAM_POST_PATH.fullmatch(path) and re.search(r"/embed(?:/captioned)?$", path):
            parsed = parsed._replace(path=re.sub(r"/embed(?:/captioned)?$", "/", path))
        return urlunsplit(parsed)
    if platform["id"] == "vk":
        if host in {"www.vk.com", "www.vk.ru", "www.vkvideo.ru"}:
            parsed = parsed._replace(netloc=host.removeprefix("www."))
        if re.fullmatch(rf"/{VK_POST_ID}", parsed.path.rstrip("/")) or parsed.path == "/video_ext.php":
            return urlunsplit(parsed)
        overlay = vk_overlay_post(parse_qs(parsed.query))
        if not overlay:
            return urlunsplit(parsed)
        if overlay.startswith("wall"):
            domain = "vk.ru" if host == "vk.ru" or host.endswith(".vk.ru") else "vk.com"
            return f"https://{domain}/{overlay}"
        return urlunsplit(parsed._replace(path=f"/{overlay}"))
    if platform["id"] != "rutube":
        return url

    if host in {"www.rutube.ru", "m.rutube.ru"}:
        parsed = parsed._replace(netloc="rutube.ru")
    match = re.fullmatch(r"/shorts/([0-9a-z]{32})/?", parsed.path, flags=re.IGNORECASE)
    if not match:
        return urlunsplit(parsed)

    # RutubeIE не распознаёт /shorts/, хотя тот же ролик доступен по /video/<id>/.
    return urlunsplit(parsed._replace(path=f"/video/{match.group(1)}/"))
