import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from media import tasks, worker


URL = "https://youtu.be/uMDILUrRK-k"
SOURCE = {"id": "test", "title": "Видео", "formats": [
    {"url": "https://example.com/stream.mp4", "ext": "mp4", "height": 360,
     "vcodec": "h264", "acodec": "aac", "protocol": "https"},
]}


class BotSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sources = self.enterContext(patch.object(tasks, "SOURCES", {}))
        self.info = tasks.MediaTask(uuid4(), url=URL, mode="info", telegram_user_id="1", proxy_key="main")
        self.task = tasks.MediaTask(uuid4(), url=URL, telegram_user_id="1")

    async def test_source_is_private_and_single_use(self):
        process = Mock(stdout=asyncio.StreamReader(), returncode=0, wait=AsyncMock())
        for event, data in [("source", SOURCE), ("result", {"title": "Видео"})]:
            process.stdout.feed_data(json.dumps(dict(event=event, data=data)).encode() + b"\n")
        process.stdout.feed_eof()
        result = await tasks.read_events(process, self.info)
        self.assertEqual(result, {"title": "Видео"})
        for user, url in [(None, URL), ("2", URL), ("1", URL + "2")]:
            other = tasks.MediaTask(uuid4(), url=url, telegram_user_id=user)
            self.assertIsNone(tasks.take_source(other))
        self.assertEqual(tasks.take_source(self.task), SOURCE)
        self.assertEqual(self.task.proxy_key, "main")
        self.assertFalse(self.sources)

    def test_expired_cancelled_and_large_sources_are_skipped(self):
        with patch.object(tasks, "SOURCE_TTL", -1):
            tasks.remember_source(self.info, SOURCE)
        self.assertIsNone(tasks.take_source(self.task))
        self.info.cancel.set()
        tasks.remember_source(self.info, SOURCE)
        self.assertFalse(self.sources)
        with patch.object(worker, "emit") as emit:
            worker.emit_source(dict(SOURCE, title="x" * 300000))
            emit.assert_not_called()

    def test_cached_fast_and_regular_skip_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "output.mp4").write_bytes(b"test")
            for mode in ("fast", "download"):
                payload = dict(url=URL, height="360", mode=mode, source=SOURCE,
                               directory=directory, max_bytes=1024)
                with (patch("sys.stdin", io.StringIO(json.dumps(payload))),
                      patch.object(worker, "probe_fast_source", return_value=True),
                      patch.object(worker, "emit") as emit,
                      patch.object(worker, "download_from_info", return_value=SOURCE) as download,
                      patch.object(worker, "extract_info") as extract):
                    worker.main()
                    self.assertEqual(emit.call_args.args[0], "result")
                    self.assertEqual(download.call_count, int(mode == "download"))
                    extract.assert_not_called()

    async def test_failed_cached_file_retries_only_once(self):
        tasks.remember_source(self.info, SOURCE)
        process = Mock(stdin=Mock(drain=AsyncMock()), pid=123)
        with (tempfile.TemporaryDirectory() as folder,
              patch.object(tasks, "TASK_ROOT", Path(folder)),
              patch.object(tasks, "WindowsJob"),
              patch.object(tasks.asyncio, "create_subprocess_exec", return_value=process),
              patch.object(tasks, "stop_process_tree", new_callable=AsyncMock),
              patch.object(tasks, "drain_errors", new_callable=AsyncMock),
              patch.object(tasks, "read_events", side_effect=RuntimeError("expired"))):
            await tasks.run_task(self.task)
            self.assertEqual(self.task.status, "queued")
            await tasks.run_task(self.task)
            self.assertEqual(self.task.status, "failed")
            sent = [json.loads(call.args[0])["source"] for call in process.stdin.write.call_args_list]
            self.assertEqual(sent, [SOURCE, None])
