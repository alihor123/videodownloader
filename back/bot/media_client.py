import asyncio
import logging
import shutil
from pathlib import Path
from uuid import uuid4

import aiofiles
import httpx

from . import ui


logger = logging.getLogger(__name__)


class MediaError(Exception):
    """Сообщение, которое можно показать пользователю."""


class FileTooLarge(MediaError):
    def __init__(self):
        super().__init__(ui.TOO_LARGE)


def check(response):
    if response.is_success:
        return
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if response.status_code < 500 and isinstance(detail, str):
        raise MediaError(detail)
    raise MediaError("Не удалось получить файл. Попробуй ещё раз чуть позже.")


class MediaClient:
    def __init__(self, settings, user_id):
        self.limit = ui.CLOUD_LIMIT if settings.telegram_cloud_mode else ui.LIMIT
        self.http = httpx.AsyncClient(
            base_url=settings.telegram_backend_url,
            headers={
                "Authorization": f"Bearer {settings.telegram_api_secret}",
                "X-Telegram-User-Id": str(user_id),
            },
            timeout=settings.media_task_timeout_sec,
            trust_env=False,
        )
        self.task_id = uuid4().hex
        self.endpoint = f"download-tasks/{self.task_id}"
        self.mode = None
        self.size = 0

    async def info(self, url):
        response = await self.http.post("info", json={
            "url": url, "task_id": self.task_id,
        })
        check(response)
        return response.json()

    async def prepare(self, url, item, report):
        response = await self.http.post("download-tasks", json={
            "url": url, "task_id": self.task_id,
            "format": {name: item[name] for name in ("height", "kind", "fast")},
        })
        while True:
            check(response)
            task = response.json()
            self.mode = task["delivery_mode"]
            if task["status"] == "ready":
                return
            if task["status"] in {"cancelled", "failed", "completed"}:
                raise MediaError(task["error"] or "Загрузка прервана.")
            text = task["message"]
            if task.get("queue_position"):
                text = f"В очереди · позиция {task['queue_position']}"
            elif task.get("progress"):
                text += f" · {task['progress']}%"
            await report(text)
            await asyncio.sleep(0.5 if item["kind"] == "gallery" else 2)
            response = await self.http.get(self.endpoint)

    async def handoff(self, directory):
        response = await self.http.post(f"{self.endpoint}/handoff")
        check(response)
        path = directory / Path(response.json()["filename"]).name
        self.size = sum(file.stat().st_size for file in path.iterdir()) if path.is_dir() else path.stat().st_size
        return path

    async def save(self, path: Path, report):
        # У Fast размер бывает неизвестен до конца передачи.
        async with self.http.stream("GET", f"{self.endpoint}/download") as response:
            if not response.is_success:
                await response.aread()
                check(response)
            total = int(response.headers.get("Content-Length", 0))
            if total > self.limit:
                raise FileTooLarge()
            async with aiofiles.open(path, "wb") as file:
                async for chunk in response.aiter_bytes(256 * 1024):
                    self.size += len(chunk)
                    if self.size > self.limit:
                        raise FileTooLarge()
                    if self.size % (8 * 1024 * 1024) < len(chunk):
                        if shutil.disk_usage(path.parent).free < 512 * 1024 * 1024:
                            raise MediaError("На сервере мало места. Попробуй позже.")
                    await file.write(chunk)
                    if self.mode == "fast":
                        percent = f" · {min(99, self.size * 100 // total)}%" if total else ""
                        await report(f"Скачиваем файл{percent}")
            if not self.size or (total and self.size != total):
                raise MediaError("Файл загрузился не полностью. Попробуй ещё раз.")

    async def cancel(self):
        try:
            await self.http.delete(self.endpoint, timeout=10)
        except httpx.HTTPError:
            logger.warning("Не удалось подтвердить отмену задачи %s", self.task_id)
