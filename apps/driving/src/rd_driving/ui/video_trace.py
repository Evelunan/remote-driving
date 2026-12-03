"""Batch unique Qt presentations and GUI-thread scheduling measurements."""

import ctypes
import json
import logging
import os
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QTimer
from rd_webrtc.receiver_trace import monotonic_us

logger = logging.getLogger(__name__)


def process_memory():
    try:
        if sys.platform == "linux":
            resident = int(Path("/proc/self/statm").read_text().split()[1])
            return resident * os.sysconf("SC_PAGE_SIZE"), len(list(Path("/proc/self/task").iterdir()))
        if sys.platform == "win32":
            class MemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
                    ("remaining", ctypes.c_size_t * 6),
                ]

            counters = MemoryCounters()
            counters.size = ctypes.sizeof(counters)
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.c_void_p(-1), ctypes.byref(counters), counters.size
            ):
                return counters.working_set, None
    except (OSError, ValueError, IndexError):
        pass
    return None, None


class PaintTrace(QObject):
    period_us = 50_000

    def __init__(self, widget, views):
        super().__init__(widget)
        self.widget = widget
        self.views = views
        self.samples = defaultdict(list)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(self.period_us // 1000)
        self.timer.timeout.connect(self.tick)

    def start(self):
        self.base = self.last = monotonic_us()
        self.max_delay = 0
        self.cpu = time.process_time()
        self.timer.start()

    def stop(self):
        if self.timer.isActive():
            self.timer.stop()
            self.flush(monotonic_us())

    def paint(self, view, frame, start, end, painted_at):
        estimate = frame.capture_estimate_at
        age = round((painted_at - estimate) * 1e6) if estimate is not None else None
        self.samples[view].append((*frame.video_trace, end, end - start, age))

    def tick(self):
        now = monotonic_us()
        self.max_delay = max(self.max_delay, now - self.last - self.period_us)
        self.last = now
        if now - self.base >= 1_000_000:
            self.flush(now)

    def flush(self, now):
        cpu = time.process_time()
        rss, threads = process_memory()
        logger.info("video_gui %s", json.dumps({
            "base_us": self.base, "end_us": now,
            "qt_delay_us": self.max_delay,
            "cpu_percent": round((cpu - self.cpu) * 100_000_000 / max(1, now - self.base), 2),
            "rss_bytes": rss, "native_threads": threads,
            "python_threads": threading.active_count(),
            "layout": self.widget._layout_mode,
        }, separators=(",", ":")))
        for view in self.views:
            logger.info("video_paint %s", json.dumps({
                "view": view, "base_us": self.base, "end_us": now,
                "samples": self.samples.pop(view, []),
            }, separators=(",", ":")))
        self.cpu, self.base, self.max_delay = cpu, now, 0
