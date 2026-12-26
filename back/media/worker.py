"""Один процесс на операцию. Общение с backend — JSON-строки через stdin/stdout."""
import json
import mimetypes
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from config import settings
from media.platforms import CONTENT_LINK_REQUIRED, content_link_kind, detect_platform, normalize_platform_url
from media.gallery import (
    GALLERY_EXTRACTORS, GalleryError, download_asset, extract_gallery, is_gallery_asset_url,
    instagram_gallery, is_photo_post, write_gallery,
)
from media.threads import extract_threads_post
from media.formats import (
    build_format_list, format_duration, format_views, get_display_title, get_output_ext, get_safe_title,
    is_twitter_animation, select_fast_format,
)
from media.ytdlp import (
    download_from_info, extract_info, get_download_ydl_opts, get_info_ydl_opts,
)

platform_id = None
INSTAGRAM_SHARE_ERROR = "Не удалось открыть короткую ссылку Instagram. Пришлите прямую ссылку на ролик."
SHORT_LINK_ERROR = "Не удалось открыть короткую ссылку. Пришлите прямую ссылку на видео или пост."


class ContentLinkRequired(ValueError):
    pass


class ShortLinkUnavailable(ValueError):
    pass


def emit(kind, **values):
    """Отправляет событие backend в виде одной JSON-строки через stdout."""
    print(json.dumps({"event": kind, **values}, ensure_ascii=True), flush=True)


class Logger:
    """Совместимый с yt-dlp логгер, который не выводит технические данные источника."""
    # Не передаём в браузер подписанные CDN-ссылки и содержимое cookies.
    def debug(self, message):
        """Подавляет отладочные сообщения yt-dlp."""
        pass

    def warning(self, message):
        """Подавляет предупреждения yt-dlp."""
        pass

    def error(self, message):
        """Подавляет технические сообщения об ошибках yt-dlp."""
        pass


def is_tiktok_region_error(error):
    reason = str(error).lower()
    return "cross_border_violation" in reason or re.search(r"\bstatus code 10231\b", reason) is not None


def get_user_error(error, platform_id):
    """Не отдаём пользователю технические тексты yt-dlp и платформ."""
    if isinstance(error, GalleryError):
        return str(error)
    if isinstance(error, ContentLinkRequired):
        return CONTENT_LINK_REQUIRED
    if isinstance(error, ShortLinkUnavailable):
        return SHORT_LINK_ERROR
    reason = str(error).lower()
    if platform_id == "instagram" and str(error) == INSTAGRAM_SHARE_ERROR:
        return INSTAGRAM_SHARE_ERROR
    if any(phrase in reason for phrase in (
        "age-restricted", "age restricted", "confirm your age", "age verification",
    )):
        return "Видео с возрастным ограничением пока нельзя скачать"
    if platform_id == "tiktok" and is_tiktok_region_error(error):
        return "TikTok ограничил доступ к этому видео в регионе сервера."
    if platform_id == "tiktok" and any(phrase in reason for phrase in (
        "unexpected response from webpage request", "impersonation",
    )):
        return "TikTok временно не отвечает. Попробуйте позже"
    if "ip address is blocked" in reason:
        return "Платформа временно ограничила скачивание. Попробуйте позже"
    if platform_id == "instagram" and any(word in reason for word in (
        "isn't available to everyone", "not available to everyone", "certain audiences", "csrf token",
    )):
        return "Видео с ограниченным доступом скачать нельзя"
    if "нужна ссылка на отдельное" in reason:
        return "Нужна ссылка на одно видео, а не на подборку"
    if any(word in reason for word in ("login", "sign in", "log in", "authentication")):
        return "Видео с ограниченным доступом скачать нельзя"
    if "прямые эфиры" in reason:
        return "Прямые эфиры пока не поддерживаются"
    if "нет доступных форматов" in reason:
        return "Для этого видео нет вариантов скачивания"
    return "Не удалось получить видео. Проверьте ссылку и попробуйте ещё раз"


def is_proxy_or_ip_error(error):
    """Менять IP имеет смысл только при сетевой или антибот-ошибке."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {403, 407, 429}
    reason = str(error).lower()
    if "authentication failed" in reason and ("socks" in reason or "proxy" in reason):
        return True
    return any(phrase in reason for phrase in (
        "ip address is blocked", "sign in to confirm", "not a bot",
        "http error 403", "http error 407", "http error 429", "too many requests",
        "proxy authentication required",
        "proxy error", "proxy connection", "connection refused",
        "connection reset", "connection aborted", "remote end closed",
        "network is unreachable", "timed out", "timeout",
    ))


def get_proxy_error_kind(error):
    """Короткая причина для статистики; исходный текст yt-dlp не сохраняем."""
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {403, 429}:
        return f"http_{error.response.status_code}"
    reason = str(error).lower()
    if "http error 429" in reason or "too many requests" in reason:
        return "http_429"
    if "http error 403" in reason:
        return "http_403"
    if any(phrase in reason for phrase in ("sign in to confirm", "not a bot", "ip address is blocked")):
        return "bot_check"
    if "timed out" in reason or "timeout" in reason:
        return "timeout"
    return "connection_error"


def get_platform_cookie_file(platform_id):
    """Возвращает cookie-файл только той платформы, которую обрабатывает worker."""
    cookie_files = {
        "youtube": settings.youtube_cookies_file,
        "rutube": settings.rutube_cookies_file,
        "vk": settings.vk_cookies_file,
        "twitter": settings.twitter_cookies_file,
        "tiktok": settings.tiktok_cookies_file,
        "instagram": settings.instagram_cookies_file,
    }
    cookie_file = cookie_files.get(platform_id)
    return cookie_file if cookie_file and cookie_file.is_file() else None


def should_retry_without_youtube_cookies(error, platform_id, cookie_file):
    """Протухшая YouTube-сессия не должна ломать публичные ролики."""
    session_errors = (
        "page needs to be reloaded",
        "requested format is not available",
    )
    return (platform_id == "youtube" and cookie_file and
            any(message in str(error).lower() for message in session_errors))


def get_fast_headers(format_data):
    """Возвращает только HTTP-заголовки формата, необходимые для обращения к источнику."""
    allowed = {"user-agent", "referer", "origin", "accept", "accept-language"}
    source_headers = format_data.get("http_headers") or {}
    return {key: value for key, value in source_headers.items()
            if key.lower() in allowed and value}


def probe_fast_source(url, headers, source_address="0.0.0.0", proxy_url=None, range_size=None):
    """Проверяет доступность прямого потока, запрашивая только его начало."""
    request_headers = dict(headers or {})
    request_headers["Range"] = "bytes=0-0"
    timeout = httpx.Timeout(8.0)
    transport = httpx.HTTPTransport(local_address=source_address, proxy=proxy_url)
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, transport=transport) as client:
            with client.stream("GET", url, headers=request_headers) as response:
                response.raise_for_status()
                if range_size is not None and (
                    response.status_code != 206
                    or response.headers.get("Content-Range") != f"bytes 0-0/{range_size}"
                ):
                    return False
                return bool(next(response.iter_bytes(64 * 1024), b""))
    except (httpx.HTTPError, OSError):
        return False


def resolve_short_content_url(url, source_address, proxy_url):
    """Читаем редиректы без тела и останавливаемся на первой ссылке на пост."""
    platform = detect_platform(url)
    origin = platform["id"]
    parsed = urlsplit(normalize_platform_url(url, platform))
    host = {"instagram": "www.instagram.com", "threads": "www.threads.com"}.get(origin, parsed.hostname)
    allow_other_platforms = parsed.hostname == "t.co"
    url = parsed._replace(scheme="https", netloc=host, fragment="").geturl()
    transport = httpx.HTTPTransport(local_address=source_address, proxy=proxy_url)
    with httpx.Client(
        transport=transport, timeout=8, follow_redirects=False, trust_env=False,
    ) as client:
        visited = set()
        for _ in range(4):
            if url in visited:
                break
            visited.add(url)
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as response:
                if response.status_code in {403, 407, 429}:
                    response.raise_for_status()
                if not response.has_redirect_location:
                    break
                url = urljoin(url, response.headers["Location"])

            try:
                target = urlsplit(url)
                if (allow_other_platforms and target.netloc in {"twitter.com", "x.com"}
                        and target.path == "/safety/unsafe_link_warning"):
                    url = parse_qs(target.query).get("unsafe_link", [""])[0]
                    target = urlsplit(url)
                if target.scheme != "https" or target.port not in {None, 443}:
                    raise ValueError()
                destination = detect_platform(url)["id"]
                if not allow_other_platforms and destination != origin:
                    raise ValueError()
            except ValueError:
                raise ContentLinkRequired() from None
            kind = content_link_kind(url)
            if kind == "short":
                continue
            if kind == "post":
                return url
            raise ContentLinkRequired()
    raise ShortLinkUnavailable()


def resolve_instagram_share_url(url, source_address, proxy_url):
    """Сохраняем сообщение об ошибке Instagram для клиентов веба."""
    if content_link_kind(url) != "short":
        return url
    try:
        return resolve_short_content_url(url, source_address, proxy_url)
    except (ContentLinkRequired, ShortLinkUnavailable):
        raise ValueError(INSTAGRAM_SHARE_ERROR) from None


def get_download_track(data, current_file, current_track):
    """Определяет дорожку по имени временного файла из progress hook yt-dlp."""
    requested_formats = data.get("info_dict", {}).get("requested_formats") or []
    if len(requested_formats) < 2:
        return "file", current_file, "file"

    file_name = data.get("tmpfilename") or data.get("filename") or current_file
    for media_format in requested_formats:
        format_id = media_format.get("format_id")
        if format_id and f".f{format_id}." in file_name:
            if media_format.get("vcodec") not in {None, "none"}:
                return "video", file_name, "video"
            return "audio", file_name, "audio"

    # У некоторых extractor'ов формат не попадает в имя файла. yt-dlp скачивает
    # видео первым, поэтому новый второй файл считаем аудиодорожкой.
    if file_name != current_file:
        track = "audio" if current_track == "video" else "video"
        return track, file_name, track
    return current_track, file_name, current_track


def get_download_progress(data, current_file, current_track):
    """Возвращает этап и процент без сброса между видео и аудиодорожкой."""
    track, current_file, current_track = get_download_track(data, current_file, current_track)
    total = data.get("total_bytes") or data.get("total_bytes_estimate")
    if track == "video":
        stage, start, end = "downloading_video", 0, 50
    elif track == "audio":
        stage, start, end = "downloading_audio", 50, 98
    else:
        stage, start, end = "downloading_file", 0, 98
    progress = start + round((end - start) * data.get("downloaded_bytes", 0) / total) if total else None
    return stage, progress, current_file, current_track


def emit_source(info, canonical_url=None):
    """Передаём ссылки на потоки только родительскому процессу, отдельно от ответа API."""
    from yt_dlp import YoutubeDL

    fields = ("id", "title", "formats", "webpage_url", "extractor", "extractor_key",
              "duration", "http_headers", "live_status", "is_live", "timestamp")
    source = YoutubeDL.sanitize_info({k: info[k] for k in fields if k in info}, remove_private_keys=True)
    if canonical_url:
        source["canonical_url"] = canonical_url
    # Большие плейлисты фрагментов не помещаются в канал событий.
    if source.get("formats") and len(json.dumps(source)) <= 256 * 1024:
        emit("source", data=source)


def report_gallery(gallery, platform, payload, canonical_url=None):
    assets = gallery["assets"]
    if not assets:
        if not gallery.get("text"):
            raise GalleryError("Не удалось получить вложения из поста")
        emit("result", data={
            "title": None, "text": gallery["text"], "formats": [], "thumbnail": None,
            "uploader": gallery.get("uploader"), "duration": None, "views": None,
            "platform": platform["id"], "platform_name": platform["name"], "url": payload["url"],
        })
        return
    if payload.get("cache_source"):
        source = {"gallery": gallery}
        if canonical_url:
            source["canonical_url"] = canonical_url
        emit("source", data=source)
    photos = [asset for asset in assets if asset["kind"] == "photo"]
    video = len(assets) == 1 and assets[0]["kind"] == "video"
    label = "Вложения"
    if video:
        label = "Оригинал"
    elif any(asset["kind"] == "audio" for asset in assets):
        label = "Вложения с музыкой"
    elif len(photos) == len(assets):
        label = "Фото" if len(photos) == 1 else "Фотоальбом"
    emit("result", data={
        "title": gallery["title"], "thumbnail": photos[0]["url"] if photos else None,
        "uploader": gallery["uploader"], "duration": None, "views": None,
        "platform": platform["id"], "platform_name": platform["name"], "url": payload["url"],
        "attachment_count": 0 if video else len(assets), "photo_count": len(photos),
        "formats": [{"height": 1, "kind": "video" if video else "gallery", "label": label,
                     "ext": "mp4" if video else "zip", "size": None, "fast": False, "original": video}],
    })


def main():
    """Читает параметры задачи и выполняет получение информации или скачивание медиа."""
    # Backend сначала закрепляет процесс в группе/Job, затем разрешает работу
    global platform_id
    payload = json.loads(sys.stdin.readline())
    platform = detect_platform(payload["url"])
    platform_id = platform["id"]
    # У сервера нет надёжного IPv6-маршрута: все запросы платформ идут через IPv4.
    source_address = "0.0.0.0"
    proxy_url = payload.get("proxy")
    source = payload.get("source") or {}
    canonical_url = source.get("canonical_url")
    if payload.get("include_sizes") and not source:
        link_kind = content_link_kind(payload["url"])
        if not link_kind:
            raise ContentLinkRequired()
        if link_kind == "short":
            canonical_url = resolve_short_content_url(payload["url"], source_address, proxy_url)
    if canonical_url:
        platform = detect_platform(canonical_url)
        platform_id = platform["id"]
    source_url = normalize_platform_url(canonical_url or payload["url"], platform)
    thread = None
    if platform_id == "threads":
        if source:
            # В кэше обычного поста лежит галерея, у вложенного Reel уже есть форматы.
            if source.get("formats") or source.get("gallery", {}).get("instagram_attachment"):
                platform_id = "instagram"
        else:
            thread = extract_threads_post(source_url, proxy_url)
            if not thread:
                raise GalleryError("Не удалось получить вложения из поста")
            if not thread["assets"] and thread.get("attachment_url"):
                source_url = thread["attachment_url"]
                platform_id = "instagram"
    last_progress_at = 0
    last_reported_progress = 0
    current_file = ""
    current_track = "file"

    def progress_hook(data):
        """Преобразует события yt-dlp в этапы и ограничивает частоту отправки прогресса."""
        nonlocal last_progress_at, last_reported_progress, current_file, current_track
        status = data.get("status")
        if status == "started":
            stage = "decoding_audio" if data.get("postprocessor") == "ExtractAudio" else "merging"
            last_reported_progress = 99
            emit("progress", stage=stage, progress=99)
        elif status in {"downloading", "finished"}:
            stage, progress, current_file, current_track = get_download_progress(
                data, current_file, current_track,
            )
            if status == "finished":
                progress = 50 if current_track == "video" else 98
            if progress is not None:
                progress = max(last_reported_progress, min(98, progress))
            if status == "finished" or time.monotonic() - last_progress_at > 0.3:
                last_progress_at = time.monotonic()
                if progress is not None:
                    last_reported_progress = progress
                emit("progress", stage=stage, progress=progress)

    kind = payload.get("kind", "video")
    if kind not in {"video", "audio", "video_only", "animation", "gallery"}:
        raise ValueError("Некорректный тип медиаформата")
    if payload["mode"] in {"info", "fast"} or kind == "gallery":
        opts = get_info_ydl_opts()
    else:
        ext = get_output_ext(payload["height"], kind)
        opts = get_download_ydl_opts(payload["height"], ext,
                                     str(Path(payload["directory"]) / "output.%(ext)s"), progress_hook, kind)
        if ext == "mp4":
            # При fallback на WebM UI всё равно обещает MP4: меняем контейнер.
            opts.setdefault("postprocessors", []).append({"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"})
    opts.update({"logger": Logger(), "quiet": True, "noprogress": True,
                 "noplaylist": True, "cachedir": False, "playlistend": 1,
                 "max_filesize": payload["max_bytes"], "source_address": source_address})
    if proxy_url:
        opts["proxy"] = proxy_url
    # YouTube-специфичные настройки не переносим автоматически на другие сайты.
    if platform["id"] != "youtube":
        for key in ("cookiefile", "extractor_args", "js_runtimes"):
            opts.pop(key, None)
    cookie_file = get_platform_cookie_file(platform_id)
    if cookie_file and not (platform["id"] == "youtube" and payload["mode"] == "fast"):
        # CookieJar сохраняет файл при закрытии: используем копию задачи для любой платформы.
        import shutil
        cookie_copy = Path(payload["directory"]) / "cookies.txt"
        shutil.copyfile(cookie_file, cookie_copy)
        opts["cookiefile"] = str(cookie_copy)

    if not source and platform_id == "instagram":
        source_url = resolve_instagram_share_url(source_url, source_address, proxy_url)

    from yt_dlp.utils import DownloadError

    def resolve_vk_video(url):
        options = {**opts, "allowed_extractors": ["vk"], "format": "best/bestvideo+bestaudio"}
        try:
            info = extract_info(url, options)
        except DownloadError:
            return None
        formats = [item for item in (info or {}).get("formats", [])
                   if item.get("ext") == "mp4" and item.get("protocol") in {"http", "https"}
                   and item.get("acodec") != "none" and item.get("vcodec") != "none"
                   and is_gallery_asset_url(item.get("url"), "vk")]
        suitable = [item for item in formats if 360 <= (item.get("height") or 0) <= 720]
        best = max(suitable or formats, key=lambda item: item.get("height") or 0, default={})
        if best:
            return {"kind": "video", "url": best["url"], "headers": get_fast_headers(best)}

    def lookup_gallery():
        from gallery_dl.exception import GalleryDLException
        from requests.exceptions import RequestException

        # gallery-dl отдаёт музыку фотопоста вместе с фотографиями.
        try:
            gallery = extract_gallery(source_url, platform_id, proxy_url, opts.get("cookiefile"), resolve_vk_video)
        except (GalleryDLException, RequestException, KeyError, TypeError, ValueError):
            gallery = None
        if not gallery and platform_id == "instagram":
            raw_options = {**opts, "ignore_no_formats_error": True, "allowed_extractors": ["instagram"]}
            try:
                raw = extract_info(source_url, raw_options, process=False)
            except DownloadError:
                raw = None
            gallery = instagram_gallery(raw)
        if gallery and thread:
            gallery["instagram_attachment"] = True
            gallery["title"] = thread.get("title") or gallery["title"]
        return gallery

    def try_gallery():
        gallery = lookup_gallery()
        if not gallery:
            return False
        report_gallery(gallery, platform, payload, canonical_url)
        return True

    if (platform_id == "threads" or kind == "gallery" or
            (platform_id == "vk" and is_photo_post(source_url, platform_id) and payload["mode"] == "download")):
        gallery = source.get("gallery")
        if not gallery:
            gallery = thread if platform_id == "threads" else lookup_gallery()
        if not gallery:
            raise GalleryError("Не удалось получить вложения из поста")
        assets = gallery["assets"]
        if not all(is_gallery_asset_url(asset["url"], platform_id) for asset in assets):
            raise GalleryError("Площадка вернула недоступные вложения")
        if payload["mode"] == "info":
            report_gallery(gallery, platform, payload, canonical_url)
            return
        video = kind == "video" and len(assets) == 1 and assets[0]["kind"] == "video"
        if not video and kind != "gallery":
            raise GalleryError("Выберите формат, который доступен для этого поста")
        fallback_title = "Видео" if video else "Фото"
        title = get_safe_title({"title": (gallery["title"] or fallback_title)[:80]}).strip(" .") or fallback_title
        telegram = payload.get("include_sizes", False)
        output = Path(payload["directory"]) / ("output.mp4" if video else "album" if telegram else "output.zip")
        if video:
            with httpx.Client(proxy=proxy_url, timeout=15, follow_redirects=False, trust_env=False) as client:
                download_asset(client, assets[0], output, platform_id, payload["max_bytes"])
        else:
            write_gallery(assets, output, title, platform_id, proxy_url, payload["max_bytes"],
                          lambda done, total: emit("progress", stage="downloading_file", progress=done * 98 // total),
                          telegram=telegram)
        emit("result", data={"filename": output.name, "title": title})
        return

    gallery_allowed = (payload["mode"] == "info" and payload.get("include_gallery")
                       and platform_id in GALLERY_EXTRACTORS)
    if gallery_allowed and is_photo_post(source_url, platform_id):
        if try_gallery():
            return
        gallery_allowed = False

    # Отключаем generic extractor и загрузку произвольных URL.
    opts["allowed_extractors"] = ["youtube", "rutube", "rutube:embed", "rutube:movie", "vk",
                                  "twitter", "twitter:shortener", "twitter:card", "twitter:amplify",
                                  "tiktok", "vm\\.tiktok", "instagram"]

    def reject_live(info, *, incomplete=False):
        """Отклоняет прямые эфиры и ещё не начавшиеся трансляции."""
        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            from yt_dlp.utils import DownloadCancelled
            raise DownloadCancelled("Прямые эфиры не поддерживаются")

    opts["match_filter"] = reject_live

    def lookup_video():
        try:
            if source and not source.get("gallery"):
                return source if payload["mode"] == "fast" else download_from_info(source, opts)
            return extract_info(source_url, opts, download=payload["mode"] == "download")
        except DownloadError as error:
            if source:
                raise
            if should_retry_without_youtube_cookies(error, platform_id, cookie_file):
                opts.pop("cookiefile", None)
            elif platform_id == "twitter":
                # Публичные посты могут быть доступны через embed API.
                opts["extractor_args"] = {"twitter": {"api": ["syndication"]}}
            else:
                raise
            return extract_info(source_url, opts, download=payload["mode"] == "download")

    try:
        info = lookup_video()
    except DownloadError as error:
        if platform_id == "tiktok" and is_tiktok_region_error(error):
            raise
        if gallery_allowed and try_gallery():
            return
        raise
    if gallery_allowed and info and not info.get("is_live"):
        if (info.get("_type") in {"playlist", "multi_video"}
                or not any(item.get("height") or item.get("vcodec") not in {None, "none"}
                           or is_twitter_animation(item) for item in info.get("formats", []))):
            if try_gallery():
                return
    if not info or info.get("_type") in {"playlist", "multi_video"} or info.get("is_live"):
        raise ValueError("Нужна ссылка на отдельное опубликованное видео")
    if payload["mode"] == "info":
        formats = build_format_list(info, include_video_only=payload.get("include_video_only", False),
                                    include_sizes=payload.get("include_sizes", False))
        if not formats:
            raise ValueError("Нет доступных форматов для скачивания")
        # Все загрузки проходят через управляемый worker, включая цельные MP4.
        if payload.get("cache_source"):
            emit_source(info, canonical_url)
        view_count = info.get("view_count")
        duration = info.get("duration")
        title = (thread or {}).get("title") or get_display_title(
            info, platform_id, telegram=payload.get("include_sizes", False), url=source_url,
        )
        emit("result", data={"title": title, "thumbnail": info.get("thumbnail"),
                             "uploader": info.get("uploader") or "Неизвестный автор",
                             "duration": format_duration(duration) if duration else None,
                             "views": format_views(view_count) if view_count is not None else None,
                             "formats": formats, "platform": platform["id"], "platform_name": platform["name"],
                             "source_platform": platform_id, "url": payload["url"]})
        return

    title = get_safe_title(info)
    if kind == "video_only":
        title += " - без звука"
    if payload["mode"] == "fast":
        media_format = select_fast_format(info, payload["height"], kind)
        if media_format is None:
            emit("fallback", reason="Источник не отдал цельный видеоформат")
            raise ValueError("Источник не отдал цельный видеоформат")
        ext = media_format.get("ext") or "mp4"
        headers = get_fast_headers(media_format)
        # Длинные отдельные дорожки YouTube могут зависать при GET всего файла.
        ranged = kind == "video_only" and platform["id"] == "youtube"
        range_size = media_format.get("filesize") if ranged else None
        if ranged and not (isinstance(range_size, int) and 0 < range_size <= payload["max_bytes"]):
            emit("fallback", reason="Не удалось подтвердить размер прямого потока")
            return
        if not probe_fast_source(media_format["url"], headers, source_address, proxy_url, range_size):
            emit("fallback", reason="Прямой поток недоступен")
            raise ValueError("Прямой поток недоступен")
        emit("result", data={
            "delivery_mode": "fast",
            "url": media_format["url"],
            "headers": headers,
            "source_address": source_address,
            "filename": f"{title}.{ext}",
            "media_type": mimetypes.guess_type(f"video.{ext}")[0] or "application/octet-stream",
            "title": title,
            "height": media_format.get("height"),
            "ext": ext,
            "ranged": ranged,
            "filesize": range_size,
        })
    else:
        directory = Path(payload["directory"])
        candidates = list(directory.glob("output.*"))
        files = [path for path in candidates if path.suffix in {".mp4", ".mp3", ".webm", ".mkv", ".m4a"} and ".f" not in path.stem]
        if len(files) != 1:
            raise ValueError("Готовый файл не найден после обработки")
        emit("result", data={"filename": files[0].name, "title": title})


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit("error", message=get_user_error(error, platform_id),
             proxy_error=is_proxy_or_ip_error(error),
             proxy_error_kind=get_proxy_error_kind(error))
        sys.exit(1)
