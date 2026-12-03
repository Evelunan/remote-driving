"""Qt worker owns one asyncio session; stopping never blocks the GUI thread."""

import asyncio
import json
import sys
import threading

from PyQt6.QtCore import QThread, pyqtSignal
from rd_core.async_compat import Runner
from rd_core.logging import get_logger
from rd_webrtc.receiver_trace import monotonic_us

logger = get_logger(__name__)


class WebRTCReceiverThread(QThread):
    connection_changed = pyqtSignal(bool)
    error_occurred = pyqtSignal(str)
    status_changed = pyqtSignal(str, str)

    def __init__(self, receiver):
        super().__init__()
        self._receiver = receiver
        self._loop = None
        self._main_task = None
        self._stop_requested = threading.Event()
        self._receiver.set_status_callback(self._on_status_changed)

    def _on_status_changed(self, status, message):
        if self._stop_requested.is_set():
            return
        self.status_changed.emit(status, message)
        if status == "joined":
            self.connection_changed.emit(True)
        elif status in {"connecting", "disconnected"}:
            self.connection_changed.emit(False)

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        trace = (
            asyncio.create_task(self._trace_scheduler(), name="video-loop-trace")
            if getattr(self._receiver, "trace_enabled", False) else None
        )
        try:
            if not self._stop_requested.is_set():
                await self._receiver.start()
        finally:
            try:
                await self._receiver.close()
            finally:
                if trace is not None:
                    trace.cancel()
                    await asyncio.gather(trace, return_exceptions=True)

    async def _trace_scheduler(self):
        start = previous = monotonic_us()
        max_delay = 0
        try:
            while True:
                await asyncio.sleep(0.05)
                now = monotonic_us()
                max_delay = max(max_delay, now - previous - 50_000)
                previous = now
                if now - start >= 1_000_000:
                    self._log_delay(start, now, max_delay)
                    start, max_delay = now, 0
        finally:
            self._log_delay(start, previous, max_delay)

    @staticmethod
    def _log_delay(start, end, delay):
        logger.info("video_loop %s", json.dumps({
            "base_us": start, "end_us": end, "asyncio_delay_us": delay,
        }, separators=(",", ":")))

    def run(self):
        try:
            # Windows Proactor can omit UDP connection_lost on close with a pending write.
            factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
            with Runner(loop_factory=factory) as runner:
                runner.run(self._main())
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - sanitize the thread boundary
            logger.error("Video worker failed (%s)", type(exc).__name__)
            self.error_occurred.emit("视频服务失败：" + type(exc).__name__)
        finally:
            self._loop = None
            self._main_task = None
            self.connection_changed.emit(False)

    def request_stop(self):
        self._stop_requested.set()
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._cancel)
            except RuntimeError:
                pass  # event loop already completed and closed

    def _cancel(self):
        task, self._main_task = self._main_task, None
        if task is not None and not task.done():
            task.cancel()
