"""Настройки и запуск yt-dlp; форматирование ответа остаётся в media.formats."""
import yt_dlp

from config import settings
from media.formats import (
    get_download_format,
)
from media.platforms import get_video_url


YDL_COMMON_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "socket_timeout": 20,
    "retries": 1,
    # Node запускает EJS из зависимости yt-dlp[default].
    "js_runtimes": {"node": {}},
}


def get_info_ydl_opts():
    """Возвращает копию общих настроек yt-dlp для получения информации о видео."""
    return YDL_COMMON_OPTS.copy()


def get_download_ydl_opts(height, file_ext, download_path, progress_hook, kind="video"):
    """Собирает настройки скачивания, обработки файла и уведомлений о прогрессе."""
    options = {
        **YDL_COMMON_OPTS,
        "quiet": False,
        "format": get_download_format(height, kind),
        "outtmpl": download_path,
        "ffmpeg_location": str(settings.ffmpeg_path),
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [progress_hook],
    }
    if kind == "audio":
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": file_ext,
            "preferredquality": str(height),
        }]
    elif kind == "video":
        options["merge_output_format"] = "mp4"
        options["postprocessor_args"] = {"ffmpeg": ["-c:v", "copy", "-c:a", "aac"]}
    return options


def download_from_info(info, ydl_opts):
    """Повторно выбираем дорожки под нужное качество без запроса страницы."""
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.process_ie_result(info, download=True)


def extract_info(url, ydl_opts, download=False, *, process=True):
    """Запускает yt-dlp для одного видео с выбранными настройками и режимом скачивания."""
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(get_video_url(url), download=download, process=process)
