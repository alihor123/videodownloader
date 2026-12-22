import asyncio
import hmac
import logging
import mimetypes
from uuid import UUID
import os
import httpx

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from config import settings
from media.statistics import add_download_stat
from proxies.statistics import add_proxy_download_success
from media.schemas import DownloadRequest, InfoRequest
from media.platforms import detect_platform
from media.tasks import (
    TASKS, cancel_task, cleanup_directory, create_task, get_task, serialize_task,
)
from proxies.pool import get_proxy_url
from rate_limiter import RateLimiter
from media.formats import build_content_disposition


media_router = APIRouter()
telegram_router = APIRouter()
info_limiter = RateLimiter(settings.info_rate_limit_requests, settings.info_rate_limit_period_sec)
download_limiter = RateLimiter(settings.file_download_rate_limit_requests, settings.file_download_rate_limit_period_sec)
fast_limiter = RateLimiter(settings.fast_download_rate_limit_requests, settings.fast_download_rate_limit_period_sec)
cancel_limiter = RateLimiter(120, 60)
FAST_RANGE_SIZE = 4 * 1024 * 1024


async def require_telegram_user(authorization: str | None = Header(default=None),
                               x_telegram_user_id: str | None = Header(default=None)):
    secret = settings.telegram_api_secret
    if not secret or not authorization or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(401, "Неверная авторизация")
    if not x_telegram_user_id or not x_telegram_user_id.isdecimal() or len(x_telegram_user_id) > 16:
        raise HTTPException(400, "Неверный X-Telegram-User-Id")
    return x_telegram_user_id


def owned_task(task_id, user_id=None):
    task = get_task(task_id, touch=False)
    if task.telegram_user_id != user_id:
        raise HTTPException(404, "Задача не найдена")
    return get_task(task_id)


def create_download_task(body, request, client_ip, telegram_user_id=None):
    validate_url(body.url)
    return create_task(body.url, height=body.format.height, task_id=body.task_id,
                       requested_fast=body.format.fast, ip=client_ip,
                       user_agent=request.headers.get("user-agent"), kind=body.format.kind,
                       telegram_user_id=telegram_user_id)


def download_response(task):
    if task.status != "ready" or task.mode != "download":
        raise HTTPException(409, "Файл ещё не готов или загрузка уже завершена")
    if task.delivery_mode == "fast":
        task.status = task.stage = "sending"
        return ManagedFastResponse(task)
    path = task.directory / task.result["filename"]
    if not path.is_file():
        raise HTTPException(410, "Срок хранения файла истёк")
    response = ManagedFileResponse(task, path)
    task.status = task.stage = "sending"
    return response


def validate_url(url):
    """Проверяет поддерживаемую платформу и преобразует ошибку ссылки в HTTP-ответ."""
    try:
        return detect_platform(url)
    except ValueError as error:
        raise HTTPException(400, str(error))


@media_router.post("/info")
async def get_info(body: InfoRequest, request: Request, client_ip: str = Depends(info_limiter)):
    """Один запрос метаданных; при разрыве соединения worker тоже останавливается."""
    return await lookup_info(body, request, client_ip)


async def lookup_info(body, request, client_ip, user_id=None):
    validate_url(body.url)
    task = create_task(body.url, mode="info", task_id=body.task_id, ip=client_ip,
                       user_agent=request.headers.get("user-agent"), include_video_only=user_id is None and body.include_video_only,
                       include_gallery=body.include_gallery or user_id is not None, telegram_user_id=user_id)
    try:
        while task.status not in {"ready", "failed", "cancelled", "completed"}:
            if await request.is_disconnected():
                raise HTTPException(499, "Запрос отменён")
            await asyncio.sleep(0.1)
        if task.status != "ready":
            raise HTTPException(400, task.error or "Запрос отменён")
        return task.result
    finally:
        await asyncio.shield(cancel_task(task.id))


@media_router.post("/download-tasks")
async def create_download(body: DownloadRequest, request: Request):
    """Проверяет лимит и ссылку, создаёт задачу и возвращает её состояние."""
    client_ip = (fast_limiter if body.format.fast else download_limiter)(request)
    # Fast и file задачи расходятся по отдельным очередям после создания.
    task = create_download_task(body, request, client_ip)
    return serialize_task(task)


@media_router.get("/download-tasks/{task_id}")
async def status(task_id: UUID):
    """Возвращает текущее состояние задачи и обновляет время обращения клиента."""
    task = owned_task(task_id)
    return serialize_task(task)


@media_router.delete("/download-tasks/{task_id}")
async def cancel(task_id: UUID, client_ip: str = Depends(cancel_limiter)):
    """Отменяет задачу и возвращает состояние после завершения её работы."""
    task = TASKS.get(task_id)
    if task is not None and task.telegram_user_id is not None:
        raise HTTPException(404, "Задача не найдена")
    return serialize_task(await cancel_task(task_id))


class ManagedFileResponse(StreamingResponse):
    """Отмена из API прерывает и уже начавшуюся HTTP-передачу файла."""

    def __init__(self, task, path):
        """Подготавливает поток локального файла и заголовки скачивания."""
        self.task = task
        self.finished = False
        media_type = "audio/mp4" if path.suffix == ".m4a" else mimetypes.guess_type(path.name)[0]
        super().__init__(self.chunks(path), media_type=media_type or "application/octet-stream",
                         headers={"Content-Disposition": build_content_disposition(task.result["title"], path.suffix[1:]),
                                  "Content-Length": str(path.stat().st_size)})

    async def chunks(self, path):
        """Читает локальный файл порциями до конца или сигнала отмены."""
        # Небольшие чтения, без накопления видео в памяти приложения.
        with path.open("rb") as file:
            while not self.task.cancel.is_set():
                chunk = file.read(256 * 1024)
                if not chunk:
                    self.finished = True
                    return
                yield chunk
                await asyncio.sleep(0)

    async def __call__(self, scope, receive, send):
        """Управляет передачей файла, отменой, очисткой и записью статистики успеха."""
        task = self.task
        task.streaming = True
        sending = asyncio.create_task(super().__call__(scope, receive, send))
        cancelled = asyncio.create_task(task.cancel.wait())
        delivered = False
        try:
            await asyncio.wait([sending, cancelled], timeout=settings.media_task_timeout_sec,
                               return_when=asyncio.FIRST_COMPLETED)
            if sending.done():
                await sending
                delivered = self.finished
        finally:
            sending.cancel()
            cancelled.cancel()
            await asyncio.gather(sending, cancelled, return_exceptions=True)
            await self.body_iterator.aclose()
            task.streaming = False
            task.status = task.stage = "completed" if delivered and not task.cancel.is_set() else "cancelled"
            cleanup_directory(task)
            task.transfer_done.set()
        if task.status == "completed":
            try:
                await add_download_stat(ip=task.ip, user_agent=task.user_agent, video_url=task.url,
                                        format_value=task.height, file_ext=task.result["filename"].rsplit(".", 1)[-1])
                await add_proxy_download_success(task.proxy_key, task.platform)
            except Exception:
                logging.getLogger(__name__).exception("Cannot save download statistics")


class ManagedFastResponse(StreamingResponse):
    """Проксирует fast-поток и закрывает upstream при отмене клиента или задачи."""

    def __init__(self, task):
        """Подготавливает прямой поток через сервер, скрывая адрес и заголовки источника."""
        self.task = task
        self.finished = False
        result = task.result
        headers = result.get("headers") or {}
        response_headers = {
            "Content-Disposition": build_content_disposition(result.get("title") or result["filename"],
                                                              result.get("ext") or "mp4"),
        }
        if result.get("media_type"):
            media_type = result["media_type"]
        else:
            media_type = "application/octet-stream"
        if result.get("filesize"):
            response_headers["Content-Length"] = str(result["filesize"])
        super().__init__(self.chunks(result["url"], headers, result.get("source_address"),
                                     get_proxy_url(task.proxy_key)), media_type=media_type,
                         headers=response_headers)

    async def chunks(self, url, headers, source_address, proxy_url):
        """Передаёт порции от источника через выбранный IP и закрывает соединение при выходе."""
        filesize = self.task.result["filesize"] if self.task.result.get("ranged") else None
        timeout = httpx.Timeout(20 if filesize else settings.media_task_timeout_sec)
        transport = httpx.AsyncHTTPTransport(local_address=source_address, proxy=proxy_url)
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, transport=transport) as client:
            for start in range(0, filesize or 1, FAST_RANGE_SIZE):
                if self.task.cancel.is_set():
                    return
                if filesize:
                    end = min(start + FAST_RANGE_SIZE, filesize) - 1
                    request_headers = {**headers, "Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
                else:
                    request_headers = headers
                async with client.stream("GET", url, headers=request_headers) as response:
                    response.raise_for_status()
                    if filesize and (
                        response.status_code != 206
                        or response.headers.get("Content-Range") != f"bytes {start}-{end}/{filesize}"
                    ):
                        raise RuntimeError("Источник вернул неверный диапазон файла")
                    received = 0
                    async for chunk in response.aiter_bytes(256 * 1024):
                        if self.task.cancel.is_set():
                            return
                        received += len(chunk)
                        if filesize and received > end - start + 1:
                            raise RuntimeError("Источник прислал лишние данные")
                        yield chunk
                    if filesize and received != end - start + 1:
                        raise RuntimeError("Источник не передал весь диапазон файла")
            self.finished = True

    async def __call__(self, scope, receive, send):
        """Управляет прямой передачей, отменой, очисткой и записью статистики успеха."""
        task = self.task
        task.streaming = True
        sending = asyncio.create_task(super().__call__(scope, receive, send))
        cancelled = asyncio.create_task(task.cancel.wait())
        delivered = False
        try:
            done, _ = await asyncio.wait([sending, cancelled], timeout=settings.media_task_timeout_sec,
                                         return_when=asyncio.FIRST_COMPLETED)
            if sending in done:
                await sending
                delivered = self.finished
        finally:
            sending.cancel()
            cancelled.cancel()
            await asyncio.gather(sending, cancelled, return_exceptions=True)
            if hasattr(self.body_iterator, "aclose"):
                await self.body_iterator.aclose()
            task.streaming = False
            task.status = task.stage = "completed" if delivered and not task.cancel.is_set() else "cancelled"
            cleanup_directory(task)
            task.transfer_done.set()
        if task.status == "completed":
            try:
                await add_download_stat(ip=task.ip, user_agent=task.user_agent, video_url=task.url,
                                        format_value=task.height, file_ext=task.result.get("ext", "mp4"))
                await add_proxy_download_success(task.proxy_key, task.platform)
            except Exception:
                logging.getLogger(__name__).exception("Cannot save download statistics")


@media_router.get("/download-tasks/{task_id}/download")
async def download(task_id: UUID):
    """Проверяет готовность задачи и выбирает передачу файла или прямого потока."""
    task = owned_task(task_id)
    return download_response(task)


@telegram_router.post("/info")
async def telegram_info(body: InfoRequest, request: Request, user_id: str = Depends(require_telegram_user)):
    key = f"telegram:{user_id}"
    info_limiter.check(key)
    return await lookup_info(body, request, key, user_id)


@telegram_router.post("/download-tasks")
async def telegram_create_download(body: DownloadRequest, request: Request,
                                   user_id: str = Depends(require_telegram_user)):
    if body.format.kind == "video_only":
        raise HTTPException(400, "В Telegram доступно только видео со звуком и аудио M4A")
    key = f"telegram:{user_id}"
    (fast_limiter if body.format.fast else download_limiter).check(key)
    task = create_download_task(body, request, key, user_id)
    return serialize_task(task, "/api/telegram")


@telegram_router.get("/download-tasks/{task_id}")
async def telegram_status(task_id: UUID, user_id: str = Depends(require_telegram_user)):
    return serialize_task(owned_task(task_id, user_id), "/api/telegram")


@telegram_router.delete("/download-tasks/{task_id}")
async def telegram_cancel(task_id: UUID, user_id: str = Depends(require_telegram_user)):
    cancel_limiter.check(f"telegram:{user_id}")
    if task_id in TASKS:
        owned_task(task_id, user_id)
    return serialize_task(await cancel_task(task_id, telegram_user_id=user_id), "/api/telegram")


@telegram_router.get("/download-tasks/{task_id}/download")
async def telegram_download(task_id: UUID, user_id: str = Depends(require_telegram_user)):
    task = owned_task(task_id, user_id)
    return download_response(task)


@telegram_router.post("/download-tasks/{task_id}/handoff")
async def telegram_handoff(task_id: UUID, user_id: str = Depends(require_telegram_user)):
    """Оставляет боту ссылку на готовый файл на том же диске до конца отправки."""
    task = owned_task(task_id, user_id)
    if task.status != "ready" or task.mode != "download" or task.delivery_mode != "file":
        raise HTTPException(409, "Файл ещё не готов")
    source = task.directory / task.result["filename"]
    album = task.format_kind == "gallery" and source.name == "album"
    suffix = ".album" if album else source.suffix
    target = settings.telegram_data_dir / f"{task_id.hex}{suffix}"
    try:
        if album:
            source.rename(target)
        else:
            os.link(source, target)
    except OSError:
        raise HTTPException(503, "Не удалось передать файл боту")
    task.status = task.stage = "completed"
    cleanup_directory(task)
    return {"filename": target.name}
