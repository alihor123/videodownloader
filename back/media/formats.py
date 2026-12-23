"""Чистые функции для отображения и выбора медиаформатов."""
import re
import urllib.parse
from html import unescape

from media.platforms import is_vk_clip


STANDARD_HEIGHTS = (144, 240, 360, 480, 720, 1080, 1440, 2160)
MAX_AUDIO_BITRATE = 512
AUDIO_LOW_MAX = 96
AUDIO_MEDIUM_MAX = 160
QUALITY_MARKER_RE = re.compile(r"(?:^|_)(\d{3,4})p(?:_|$)")
TWITTER_GIF_URL = re.compile(r"https://video\.twimg\.com/tweet_video/[A-Za-z0-9_-]+\.mp4(?:\?.*)?")


def get_filesize(format_data):
    """Возвращает известный или приблизительный размер формата в байтах."""
    return format_data.get("filesize") or format_data.get("filesize_approx") or 0


def has_video_stream(format_data):
    """Проверяет наличие видеодорожки в формате."""
    return format_data.get("vcodec") not in {None, "none"}


def has_audio_stream(format_data):
    """Проверяет наличие аудиодорожки в формате."""
    return format_data.get("acodec") not in {None, "none"}


def is_muxed_format(format_data):
    """Проверяет, что формат содержит одновременно видео и звук."""
    return has_video_stream(format_data) and has_audio_stream(format_data)


def is_fast_direct_format(format_data):
    """Проверяет возможность передать формат с видео и звуком одним HTTP-потоком."""
    return (is_muxed_format(format_data) and format_data.get("url") and
            format_data.get("protocol") in {None, "http", "https"})


def is_video_only(item):
    """Отсутствие звука должно быть явно подтверждено источником."""
    return (has_video_stream(item) and item.get("acodec") == "none"
            and item.get("ext") in {"mp4", "webm"} and item.get("url")
            and not item.get("has_drm"))


def is_direct_stream(item):
    """Плейлисты и фрагменты должен собрать yt-dlp."""
    return (item.get("protocol") in {None, "http", "https"} and not item.get("fragments")
            and item["url"].startswith(("http://", "https://")))


def is_twitter_animation(item):
    """X выдаёт GIF как отдельный MP4, иногда без указания дорожек и разрешения."""
    return (
        item.get("ext") == "mp4" and not item.get("has_drm")
        and TWITTER_GIF_URL.fullmatch(item.get("url") or "") is not None
        and is_direct_stream(item)
    )


def select_animation(formats):
    return max(filter(is_twitter_animation, formats), key=get_filesize, default=None)


def video_only_priority(item):
    """Предпочитаем прямую передачу, затем совместимый MP4 с H.264."""
    return (is_direct_stream(item), item["ext"] == "mp4", item["vcodec"].startswith("avc"),
            item.get("tbr") or 0, get_filesize(item))


def select_video_only(formats, height):
    """Прямой и обычный режимы выбирают одну и ту же дорожку без звука."""
    candidates = (item for item in formats if item.get("height") == int(height) and is_video_only(item))
    return max(candidates, key=video_only_priority, default=None)


def get_fast_format_heights(info):
    """Высоты форматов, которые можно передать браузеру без ffmpeg."""
    return {item["height"] for item in info.get("formats", [])
            if item.get("height") and is_fast_direct_format(item)}


def select_fast_format(info, height, kind="video"):
    """Передаёт один готовый поток с нужным составом дорожек и точной высотой."""
    if kind == "animation":
        return select_animation(info.get("formats", []))
    if kind == "video_only":
        item = select_video_only(info.get("formats", []), height)
        return item if item and is_direct_stream(item) else None
    if kind != "video":
        return None
    try:
        requested = int(height)
    except (TypeError, ValueError):
        requested = 720
    candidates = [item for item in info.get("formats", [])
                  if is_fast_direct_format(item) and item.get("height") == requested]
    if not candidates:
        return None

    def preference(item):
        """Задаёт порядок предпочтения по контейнеру, битрейту и размеру файла."""
        # MP4 — наиболее предсказуемый контейнер для скачивания в браузере.
        mp4_penalty = 0 if item.get("ext") == "mp4" else 1
        return (mp4_penalty,
                -(item.get("tbr") or 0), -(get_filesize(item) or 0))

    return min(candidates, key=preference)


def get_audio_bitrate(format_data):
    """Возвращает округлённый битрейт аудио или None, если он неизвестен."""
    bitrate = format_data.get("abr")
    return round(bitrate) if bitrate else None


def get_display_height(format_data):
    """У вертикального ролика качество задаёт короткая сторона, а не высота кадра."""
    for value in (format_data.get("format_note"), format_data.get("format_id")):
        match = QUALITY_MARKER_RE.search(value or "")
        if match:
            return int(match.group(1))
    width = format_data.get("width")
    height = format_data.get("height")
    if width and height:
        return min(width, height)
    return height


def format_filesize(filesize):
    """Формирует приблизительный размер файла с единицами измерения."""
    if not filesize:
        return None
    if filesize > 1024 ** 3:
        return f"~{filesize / 1024 ** 3:.1f} GB"
    if filesize > 1024 ** 2:
        return f"~{filesize / 1024 ** 2:.0f} MB"
    if filesize > 1024:
        return f"~{filesize / 1024:.0f} KB"
    return f"~{filesize} B"


def format_duration(duration_sec):
    """Форматирует длительность как минуты:секунды или часы:минуты:секунды."""
    if not duration_sec:
        return "0:00"
    minutes, seconds = divmod(max(0, int(duration_sec)), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def format_views(view_count):
    """Форматирует число просмотров с пробелами между разрядами."""
    if view_count is None:
        return "Нет данных"
    return f"{view_count:,}".replace(",", " ")


def format_audio_quality(bitrate):
    """Выбирает подпись качества аудио по его битрейту."""
    if bitrate <= AUDIO_LOW_MAX:
        return "Audio Low"
    if bitrate <= AUDIO_MEDIUM_MAX:
        return "Audio Medium"
    return "Audio High"


def clean_post_title(value, *authors):
    """Пропускаем заглушки экстрактора и подписи, состоящие из имени автора."""
    title = (value or "").strip()
    if not title or re.fullmatch(r"(?:Video|Post|Clip) by @?[\w.-]+", title, re.IGNORECASE):
        return None
    for name in authors:
        if name:
            author = str(name).strip().lstrip("@").casefold()
            if title.lstrip("@").casefold() == author:
                return None
            if re.fullmatch(r"(?:video by|post by|clip by|видео от|клип от) @?" + re.escape(author),
                            title, re.IGNORECASE):
                return None
    return title


def vk_post_text(value):
    """Преобразует разметку публичной записи VK в обычный текст."""
    text = unescape(value or "")
    text = re.sub(r"[ \t]*<br\s*/?>[ \t]*", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"\[(?:id|club|public|event)\d+\|([^\[\]|\r\n]+)\]", r"\1", text)
    text = re.sub(r"\[#alias\|[^\[\]|\r\n]*\|(https?://[^\s\[\]|]+)\]", r"\1", text)
    return clean_post_title(text)


def get_display_title(info, platform: str, *, telegram: bool = False, url=None) -> str | None:
    authors = (info.get("channel"), info.get("uploader"), info.get("uploader_id"), info.get("creator"))
    if telegram and platform == "twitter":
        text = (info.get("description") or "").strip()
        # X обычно добавляет короткую ссылку на вложение в конце текста поста.
        return clean_post_title(re.sub(r"(?:^|\s)https?://t\.co/[A-Za-z0-9]+$", "", text, flags=re.I), *authors)
    if platform == "vk" and is_vk_clip(url or info.get("webpage_url") or ""):
        return clean_post_title(info.get("description"), *authors)
    if platform == "instagram":
        return clean_post_title(info.get("title"), *authors) or clean_post_title(info.get("description"), *authors)
    return info.get("title") or (None if telegram else "Видео")


def get_safe_title(info):
    """Удаляет из названия символы, которые не используются в имени скачиваемого файла."""
    return re.sub(r"[^\w ._\-()]", "", info.get("title", "video")) or "video"


def is_audio_download(height):
    """Распознаёт значение битрейта аудио среди числовых параметров качества."""
    try:
        value = int(height)
    except (TypeError, ValueError):
        return False
    return value not in STANDARD_HEIGHTS and value <= MAX_AUDIO_BITRATE


def get_audio_download_bitrate(height):
    """Возвращает битрейт строкой, если значение соответствует аудиоформату."""
    return str(height) if is_audio_download(height) else None


def get_output_ext(height, kind="video"):
    """Определяет контейнер готового файла."""
    if kind == "video_only":
        return None
    return "m4a" if kind == "audio" else "mp4"


def get_video_height_range_filter(height):
    """Строит фильтр высоты между предыдущим стандартным качеством и выбранным."""
    height = int(height)
    lower_heights = [item for item in STANDARD_HEIGHTS if item < height]
    if not lower_heights:
        return f"[height<={height}]"
    return f"[height>{max(lower_heights)}][height<={height}]"


def get_download_format(height, kind="video"):
    """Формирует селектор yt-dlp с запасными вариантами для выбранного качества."""
    if kind == "audio":
        bitrate = int(height)
        lower = max((limit + 0.5 for limit in (AUDIO_LOW_MAX, AUDIO_MEDIUM_MAX) if bitrate > limit), default=0)
        # Битрейт в меню округлён. Предпочитаем исходный M4A в выбранном качестве.
        upper_filter = f"[abr<={bitrate + 0.5}]"
        native = f"bestaudio[ext=m4a][abr>{lower}]{upper_filter}"
        return f"{native}/bestaudio{upper_filter}/bestaudio[ext=m4a]/bestaudio"
    if kind in {"animation", "video_only"}:
        def select(context):
            formats = context["formats"]
            item = select_animation(formats) if kind == "animation" else select_video_only(formats, height)
            if item:
                yield item

        return select
    height_filter = get_video_height_range_filter(height)
    return (
        f"best{height_filter}[ext=mp4]/"
        f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]"
    )


def audio_format_priority(item):
    """Предпочитает дорожку, которую можно сохранить без перекодирования."""
    return (item.get("ext") == "m4a", item.get("abr") or 0, get_filesize(item))


def build_format_list(info, extra_fast_heights=(), *, include_video_only=False, include_sizes=False):
    """Собирает варианты видео и аудио для клиента, объединяя одинаковое отображаемое качество."""
    video_by_quality = {}
    silent_by_quality = {}
    fast_by_height = get_fast_format_heights(info) | set(extra_fast_heights)
    audio_by_quality = {}
    max_audio_size = 0

    for format_data in info.get("formats", []):
        if is_twitter_animation(format_data):
            continue
        if has_video_stream(format_data):
            selector_height = format_data.get("height")
            display_height = get_display_height(format_data)
            if not selector_height or not display_height:
                continue
            if include_video_only and selector_height <= 4320 and is_video_only(format_data):
                current = silent_by_quality.get(display_height)
                if current is None or video_only_priority(format_data) > video_only_priority(current):
                    silent_by_quality[display_height] = format_data
            # Выбираем один лучший поток на видимое качество: 540p не должен стать вторым 720p.
            previous = video_by_quality.get(display_height)
            if previous is None or (get_filesize(format_data), format_data.get("tbr") or 0) > (
                get_filesize(previous), previous.get("tbr") or 0
            ):
                video_by_quality[display_height] = format_data
        elif has_audio_stream(format_data):
            max_audio_size = max(max_audio_size, get_filesize(format_data))
            bitrate = get_audio_bitrate(format_data)
            if bitrate is None:
                continue
            quality = format_audio_quality(bitrate)
            previous = audio_by_quality.get(quality)
            if previous is None or audio_format_priority(format_data) > audio_format_priority(previous):
                audio_by_quality[quality] = format_data

    formats = []
    if animation := select_animation(info.get("formats", [])):
        size = get_filesize(animation)
        # У GIF одно исходное качество. API требует числовую высоту даже без размеров кадра.
        formats.append({"height": animation.get("height") or 1, "kind": "animation", "label": "GIF",
                        "ext": "mp4", "size": format_filesize(size), "size_bytes": int(size), "fast": True})
    for display_height in sorted(video_by_quality):
        media_format = video_by_quality[display_height]
        selector_height = media_format["height"]
        has_audio = has_audio_stream(media_format)
        video_size = get_filesize(media_format)
        size = video_size + (0 if has_audio else max_audio_size)
        if include_sizes and not has_audio and (not video_size or not max_audio_size):
            size = 0
        item = {"height": selector_height, "kind": "video", "label": f"{display_height}p", "ext": "mp4",
                "size": format_filesize(size), "size_bytes": int(size or 0), "fast": selector_height in fast_by_height}
        if include_sizes:
            # Для автоподбора нужна короткая сторона кадра, а height используется при скачивании.
            item["short_side"] = min(media_format.get("width") or selector_height, selector_height)
        formats.append(item)

    for quality, media_format in sorted(audio_by_quality.items(), key=lambda item: get_audio_bitrate(item[1])):
        size = get_filesize(media_format)
        formats.append({"height": get_audio_bitrate(media_format), "kind": "audio", "label": quality, "ext": "m4a",
                        "size": format_filesize(size), "size_bytes": int(size or 0), "fast": False})

    for display_height, item in sorted(silent_by_quality.items()):
        formats.append({"height": item["height"], "kind": "video_only", "label": f"{display_height}p",
                        "ext": item["ext"], "size": format_filesize(get_filesize(item)),
                        "fast": is_direct_stream(item)})
    if not include_sizes:
        for item in formats:
            item.pop("size_bytes", None)
    return formats


def build_content_disposition(safe_title, file_ext):
    """Формирует заголовок скачивания с обычным и UTF-8 именем файла."""
    safe_ascii = re.sub(r"[^\x00-\x7F]", "_", safe_title) or "video"
    filename_utf8 = urllib.parse.quote(f"{safe_title}.{file_ext}", safe=".")
    return f'attachment; filename="{safe_ascii}.{file_ext}"; filename*=utf-8\'\'{filename_utf8}'
