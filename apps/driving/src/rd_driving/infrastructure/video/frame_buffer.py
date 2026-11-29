"""Owned immutable frame snapshots; polling never copies image data."""

import math
import threading
import time
from dataclasses import dataclass

import numpy as np
from rd_core.video_safety import VideoSource


@dataclass(frozen=True)
class Frame:
    id: int = 0
    frame: np.ndarray | None = None
    received_at: float = 0
    generation: int = 0
    source: VideoSource | None = None
    captured_at: float | None = None  # estimated in the receiver's monotonic clock
    pixel_format: str = "bgr24"

    def fresh(self, max_age_s: float, *, now: float | None = None) -> bool:
        age = (time.monotonic() if now is None else now) - self.received_at
        return self.frame is not None and 0 <= age < max_age_s


class FrameBuffer:
    """One latest frame per view, with immutable pixels.

    BGR input is copied into a snapshot. Packed RGB from a decoder is already
    backed by immutable bytes. Readers can retain snapshots across updates.
    Generation tokens prevent late callbacks from reviving a closed session.
    """

    def __init__(self, positions=("front", "back", "left", "right")):
        self.positions = tuple(positions)
        if not self.positions or len(set(self.positions)) != len(self.positions):
            raise ValueError("positions must be nonempty and unique")
        self._frames = {name: Frame() for name in self.positions}
        self._generation = 0
        self._lock = threading.Lock()
        self._notify = None
        self._pending = False

    def set_notifier(self, callback):
        with self._lock:
            self._notify = callback
            self._pending = False

    def remove_notifier(self, callback):
        with self._lock:
            if self._notify == callback:
                self._notify = None
                self._pending = False

    def consume_notification(self, callback):
        with self._lock:
            if self._notify != callback or not self._pending:
                return False
            self._pending = False
            return True

    def _changed(self):
        with self._lock:
            if self._notify is None or self._pending:
                return
            notify = self._notify
            self._pending = True
        notify()

    def begin_session(self):
        with self._lock:
            self._generation += 1
            self._frames = {
                name: Frame(id=frame.id + 1, generation=self._generation)
                for name, frame in self._frames.items()
            }
            generation = self._generation
        self._changed()
        return generation

    def clear(self):
        self.begin_session()

    def put(
        self,
        track_id,
        frame,
        *,
        generation=None,
        received_at=None,
        source=None,
        captured_at=None,
    ):
        generation = self._publication_generation(track_id, generation)
        if generation is None:
            return False
        if (
            not isinstance(frame, np.ndarray)
            or frame.dtype != np.uint8
            or frame.ndim != 3
            or frame.shape[2] != 3
            or not all(frame.shape)
        ):
            raise ValueError("expected a nonempty uint8 BGR image")
        received_at = time.monotonic() if received_at is None else received_at
        if not math.isfinite(received_at):
            raise ValueError("invalid receive timestamp")
        # The expensive operation happens outside the metadata lock.
        owned = frame.copy(order="C")
        owned.flags.writeable = False
        readonly = owned.view()
        readonly.flags.writeable = False
        return self._publish(
            track_id, readonly, "bgr24", received_at, generation, source, captured_at
        )

    def put_rgb(
        self,
        track_id,
        data,
        *,
        width,
        height,
        stride,
        generation=None,
        received_at=None,
        source=None,
        captured_at=None,
    ):
        generation = self._publication_generation(track_id, generation)
        if generation is None:
            return False
        if (
            not isinstance(data, bytes)
            or width <= 0
            or height <= 0
            or stride != width * 3
            or len(data) != height * stride
        ):
            raise ValueError("expected packed RGB24 bytes")
        received_at = time.monotonic() if received_at is None else received_at
        if not math.isfinite(received_at):
            raise ValueError("invalid receive timestamp")
        pixels = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
        return self._publish(
            track_id, pixels, "rgb24", received_at, generation, source, captured_at
        )

    def _publication_generation(self, track_id, generation):
        if track_id not in self.positions:
            raise ValueError("unknown camera view")
        with self._lock:
            if generation is None or generation == self._generation:
                return self._generation
            return None

    def _publish(
        self,
        track_id,
        pixels,
        pixel_format,
        received_at,
        generation,
        source,
        captured_at,
    ):
        with self._lock:
            if generation != self._generation:
                return False
            previous = self._frames[track_id]
            self._frames[track_id] = Frame(
                previous.id + 1,
                pixels,
                received_at,
                generation,
                source,
                captured_at,
                pixel_format,
            )
        self._changed()
        return True

    def invalidate_source(self, source, *, generation, view=None):
        with self._lock:
            if generation != self._generation:
                return False
            names = self.positions if view is None else (view,)
            for name in names:
                frame = self._frames[name]
                if frame.source == source:
                    self._frames[name] = Frame(id=frame.id + 1, generation=generation)
        self._changed()
        return True

    def get(self, position):
        with self._lock:
            return self._frames.get(position)

    def get_if_new(self, position, after_id):
        with self._lock:
            frame = self._frames.get(position)
            return frame if frame is not None and frame.id != after_id else None

    @property
    def all_frames(self):
        with self._lock:
            return tuple(self._frames[name] for name in self.positions)
