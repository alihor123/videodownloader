import asyncio
import logging
import os
from contextlib import asynccontextmanager

from .handlers import run


logger = logging.getLogger(__name__)

_API_HOST = "127.0.0.1"
_API_PORT = 8081
_RESTART_DELAY = 3
_READY_TIMEOUT = 30


async def _wait_until_ready(process):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _READY_TIMEOUT

    while process.returncode is None and loop.time() < deadline:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(_API_HOST, _API_PORT), timeout=1
            )
            writer.close()
            await writer.wait_closed()
            return True
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(0.5)

    return False


async def _stop_process(process):
    if process.returncode is not None:
        return

    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=10)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


async def _run_cloud(settings):
    while True:
        try:
            await run(settings)
        except Exception as error:
            logger.error("Ошибка запуска бота (%s)", type(error).__name__)
        await asyncio.sleep(_RESTART_DELAY)


async def _run_bot_api(settings):
    data_dir = settings.telegram_data_dir


    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "TELEGRAM_API_ID": str(settings.telegram_api_id),
        "TELEGRAM_API_HASH": settings.telegram_api_hash,
    }
    for name in ("SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH"):
        if name in os.environ:
            child_env[name] = os.environ[name]

    command = [
        settings.telegram_binary,
        "--local",
        f"--http-ip-address={_API_HOST}",
        f"--http-port={_API_PORT}",
        f"--dir={data_dir}",
    ]

    while True:
        process = None
        handler_task = None
        process_task = None
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                env=child_env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )

            if not await _wait_until_ready(process):
                raise RuntimeError("Telegram Bot API did not become ready")

            handler_task = asyncio.create_task(run(settings))
            process_task = asyncio.create_task(process.wait())
            done, _ = await asyncio.wait(
                (process_task, handler_task), return_when=asyncio.FIRST_COMPLETED
            )

            if handler_task in done:
                error = handler_task.exception()
                if error is not None:
                    logger.error("Telegram handlers stopped", exc_info=error)
                else:
                    logger.warning("Telegram handlers stopped unexpectedly")
            else:
                logger.warning("Telegram Bot API exited with code %s", process.returncode)

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Telegram runtime failed")
        finally:
            if process_task is not None:
                process_task.cancel()
            if handler_task is not None and not handler_task.done():
                handler_task.cancel()
                try:
                    await handler_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Telegram handlers failed while stopping")

            if process is not None:
                await _stop_process(process)

        await asyncio.sleep(_RESTART_DELAY)


@asynccontextmanager
async def telegram_lifespan(settings):
    task = None
    required = (settings.telegram_bot_token, settings.telegram_owner_id, settings.telegram_api_secret)
    if not settings.telegram_cloud_mode:
        required += (settings.telegram_api_id, settings.telegram_api_hash)
    if not all(required):
        logger.error("Заполни настройки Telegram в .env для запуска бота")
    else:
        settings.telegram_data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        runner = _run_cloud if settings.telegram_cloud_mode else _run_bot_api
        task = asyncio.create_task(runner(settings))

    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
