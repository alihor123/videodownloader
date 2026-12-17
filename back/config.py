from pathlib import Path
import sys

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings


BASE_DIR = Path(__file__).resolve().parent


def resolve_optional_path(path):
    """Преобразует относительный путь в абсолютный, сохраняя пустое значение."""
    if path and not path.is_absolute():
        return (BASE_DIR / path).resolve()
    return path


class Settings(BaseSettings):
    """Настройки приложения, загружаемые из окружения и файла .env."""
    # Имя файла статистики.
    database_name: str = "stats.db"
    # Путь к ffmpeg.
    ffmpeg_path: Path = BASE_DIR / "bin" / "ffmpeg.exe"
    # Cookie-файл YouTube.
    youtube_cookies_file: Path | None = BASE_DIR / "cookies" / "youtube.txt"
    # Cookie-файл Rutube.
    rutube_cookies_file: Path | None = BASE_DIR / "cookies" / "rutube.txt"
    # Cookie-файл VK.
    vk_cookies_file: Path | None = BASE_DIR / "cookies" / "vk.txt"
    # Cookie-файл X/Twitter.
    twitter_cookies_file: Path | None = BASE_DIR / "cookies" / "twitter.txt"
    # Cookie-файл TikTok.
    tiktok_cookies_file: Path | None = BASE_DIR / "cookies" / "tiktok.txt"
    # Cookie-файл Instagram.
    instagram_cookies_file: Path | None = BASE_DIR / "cookies" / "instagram.txt"
    # Старое поле оставлено для совместимости с production .env; provider получает токены сам.
    ytdlp_po_token: str | None = None
    # Публиковать ли Swagger-документацию.
    enable_docs: bool = False
    # Доверять ли X-Forwarded-For/X-Real-IP от reverse proxy.
    trust_proxy_headers: bool = False
    # SOCKS5/HTTP-прокси через запятую. Значение — секрет, его не пишем в логи.
    media_proxies: SecretStr | None = None
    # Сколько секунд не используем IP после сетевой или антибот-ошибки.
    media_proxy_cooldown_sec: int = 30 * 60

    # Лимит запросов информации на один IP.
    info_rate_limit_requests: int = 20
    # Окно лимита запросов информации в секундах.
    info_rate_limit_period_sec: int = 60
    # Лимит обычных запросов скачивания на один IP.
    file_download_rate_limit_requests: int = 10
    # Окно лимита обычного скачивания в секундах.
    file_download_rate_limit_period_sec: int = 60 * 60
    # Лимит fast-скачиваний на один IP.
    fast_download_rate_limit_requests: int = 10
    # Окно лимита fast-скачиваний в секундах.
    fast_download_rate_limit_period_sec: int = 60 * 60
    # Размер каждой очереди задач.
    info_queue_size: int = 20
    fast_queue_size: int = 20
    file_queue_size: int = 50
    # Число async-воркеров каждой очереди.
    info_worker_count: int = 1
    fast_worker_count: int = 4
    file_worker_count: int = 3
    # Общий предел задач в памяти и предел на один IP.
    max_queue_total: int = 100
    max_queue_per_ip: int = 10
    # Максимальный возраст временных файлов.
    temp_file_max_age_sec: int = 90 * 60
    # Таймаут ожидания клиента.
    media_client_timeout_sec: int = 90
    # Таймаут получения информации.
    media_info_timeout_sec: int = 100
    # Таймаут подготовки файла.
    media_task_timeout_sec: int = 15 * 60
    # Время хранения готового файла.
    media_ready_timeout_sec: int = 120
    # Максимальный размер результата.
    media_max_bytes: int = 2 * 1024 * 1024 * 1024
    # Максимум сохранённых записей задач.
    max_retained_media_tasks: int = 1000

    # Telegram запускается вместе с одним процессом Uvicorn.
    telegram_enabled: bool = False
    telegram_cloud_mode: bool = False
    telegram_binary: str = "telegram-bot-api"
    telegram_data_dir: Path = BASE_DIR.parent / ".telegram"
    telegram_bot_token: str = Field("", repr=False)
    telegram_api_id: int = 0
    telegram_api_hash: str = Field("", repr=False)
    telegram_owner_id: int = 0
    telegram_api_secret: str = Field("", repr=False)
    telegram_backend_url: str = "http://127.0.0.1:8000/api/telegram"

    # Автодеплой выключен, пока на сервере не задан секрет webhook.
    deploy_enabled: bool = False
    # Секрет для проверки подписи GitHub в заголовке X-Hub-Signature-256.
    deploy_webhook_secret: SecretStr | None = None
    # Ветка и репозиторий, из которых разрешён деплой.
    deploy_branch: str = "update"
    deploy_repository_url: str = "https://github.com/alihor123/videodownloader.git"
    # Служебный checkout и временные каталоги сборки.
    deploy_repository_dir: Path = BASE_DIR.parent / ".deploy" / "repository"
    deploy_work_dir: Path = BASE_DIR.parent / ".deploy" / "work"
    # Активные каталоги backend и собранного frontend.
    deploy_release_dir: Path = BASE_DIR.parent
    deploy_frontend_dir: Path = BASE_DIR.parent / "front" / "dist"
    # Python из production-окружения и имя systemd-сервиса backend.
    deploy_python_path: Path = Path(sys.executable)
    deploy_backend_service: str = "videodownloader-backend.service"

    class Config:
        """Параметры чтения файла .env в кодировке UTF-8."""
        env_file = BASE_DIR / ".env"
        env_file_encoding = "utf-8"

    @model_validator(mode="after")
    def resolve_paths(self):
        """Разрешает пути к программам, cookies и каталогам относительно backend."""
        if not self.ffmpeg_path.is_absolute():
            self.ffmpeg_path = (BASE_DIR / self.ffmpeg_path).resolve()
        self.youtube_cookies_file = resolve_optional_path(self.youtube_cookies_file)
        self.rutube_cookies_file = resolve_optional_path(self.rutube_cookies_file)
        self.vk_cookies_file = resolve_optional_path(self.vk_cookies_file)
        self.twitter_cookies_file = resolve_optional_path(self.twitter_cookies_file)
        self.tiktok_cookies_file = resolve_optional_path(self.tiktok_cookies_file)
        self.instagram_cookies_file = resolve_optional_path(self.instagram_cookies_file)
        self.telegram_data_dir = resolve_optional_path(self.telegram_data_dir)
        self.deploy_repository_dir = resolve_optional_path(self.deploy_repository_dir)
        self.deploy_work_dir = resolve_optional_path(self.deploy_work_dir)
        self.deploy_release_dir = resolve_optional_path(self.deploy_release_dir)
        self.deploy_frontend_dir = resolve_optional_path(self.deploy_frontend_dir)
        self.deploy_python_path = resolve_optional_path(self.deploy_python_path)

        return self


settings = Settings()
