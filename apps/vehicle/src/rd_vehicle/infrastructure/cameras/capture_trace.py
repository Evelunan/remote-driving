"""Camera-owner observations; driver presentation timestamps have unknown epoch."""

import logging
import time

from rd_core.logging import log_video_trace

logger = logging.getLogger(__name__)


class CaptureTrace:
    def __init__(self, view, open_number):
        self.view = view
        self.open_number = open_number
        self.start = time.monotonic()
        self.first_pts = self.last_pts = self.time_base = None
        self.first_delivery = self.delivery = None
        self.drift_ms = None
        self.resets = self.reads = self.unknown = 0
        self.last_sequence = self.last_read = None

    def decoded(self, frame):
        """Sample at decode iterator return, before color conversion."""
        self.delivery = time.monotonic()
        pts, unit = frame.pts, frame.time_base
        self.drift_ms = None
        if pts is None or unit is None:
            self.last_pts = None
            return
        if self.last_pts is None or self.time_base != unit or pts < self.last_pts:
            if self.first_pts is not None:
                self.resets += 1
            self.first_pts, self.time_base = pts, unit
            self.first_delivery = self.delivery
        self.last_pts = pts
        # Offset cancels in elapsed time. Growth suggests increasing delay or
        # rate mismatch; the unknown driver epoch cannot establish absolute age.
        self.drift_ms = round(
            1000
            * (
                self.delivery
                - self.first_delivery
                - float((pts - self.first_pts) * unit)
            ),
            3,
        )

    def read(self, seq, at):
        self.reads += 1
        self.unknown += self.last_pts is None
        self.last_sequence, self.last_read = seq, at

    def flush(self, now, *, force=False):
        if not force and now - self.start < 1:
            return
        data = {
            "view": self.view,
            "camera_open": self.open_number,
            "elapsed_s": round(now - self.start, 6),
            "reads": self.reads,
            "seq": self.last_sequence,
            "read_at_s": self.last_read,
            "driver_pts": self.last_pts,
            "first_driver_pts": self.first_pts,
            "time_base": str(self.time_base) if self.time_base is not None else None,
            "first_decoded_at_s": self.first_delivery,
            "decoded_at_s": self.delivery,
            "delivery_drift_ms": self.drift_ms,
            "driver_pts_resets": self.resets,
            "driver_pts_missing": self.unknown,
        }
        log_video_trace(logger, "video_camera", data)
        self.start = now
        self.reads = self.unknown = 0
