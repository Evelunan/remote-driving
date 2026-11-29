"""Correlate wire RTP timestamps with conservative local capture times."""

import threading
import time

from rd_core.video_clock_protocol import (
    ANCHOR,
    MASK,
    MAX_PROBE_ERROR_S,
    PROBE,
    RATE,
    SYNC_TTL,
    VIEWS,
)

_NS = 1_000_000_000
_HALF_WRAP = (MASK + 1) // 2


class PublisherClock:
    def __init__(self):
        self._lock = threading.Lock()
        self._anchors = {}

    def record(self, view, rtp_timestamp, captured_at_ns):
        with self._lock:
            self._anchors[view] = (rtp_timestamp, captured_at_ns)

    def invalidate(self, view):
        with self._lock:
            self._anchors.pop(view, None)

    def reply(self, probe, now_ns=None):
        if len(probe) != PROBE.size:
            return None
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        message = bytearray(probe)
        with self._lock:
            for view, (rtp_timestamp, captured_at_ns) in self._anchors.items():
                delta = now_ns - captured_at_ns
                if 0 <= delta < _NS:
                    ticks = rtp_timestamp + round(delta * RATE / _NS)
                    message.extend(ANCHOR.pack(VIEWS.index(view), ticks & MASK))
        return bytes(message)


class ReceiverClock:
    def __init__(self):
        self._pending = None
        self._next_probe = 0
        self._anchors = {}
        self._probe_sent = 0
        self._sample_at = 0

    def probe(self, now_ns):
        if self._pending is not None:
            if now_ns - self._pending < 2 * MAX_PROBE_ERROR_S * _NS:
                return None
            self._pending = None
        if now_ns < self._next_probe:
            return None
        self._pending = now_ns
        self._next_probe = now_ns + _NS
        return PROBE.pack(now_ns)

    def accept(self, message, now_ns):
        size = len(message) - PROBE.size
        if (
            self._pending is None
            or not 0 <= size <= len(VIEWS) * ANCHOR.size
            or size % ANCHOR.size
            or PROBE.unpack_from(message)[0] != self._pending
        ):
            return
        self._probe_sent, self._pending = self._pending, None
        if not 0 <= now_ns - self._probe_sent <= 2 * MAX_PROBE_ERROR_S * _NS:
            self._anchors.clear()
            return
        self._sample_at = now_ns
        anchors = {}
        for index, rtp_timestamp in ANCHOR.iter_unpack(message[PROBE.size :]):
            if index >= len(VIEWS) or VIEWS[index] in anchors:
                self._anchors.clear()
                return
            anchors[VIEWS[index]] = rtp_timestamp
        self._anchors = anchors

    def invalidate(self, view):
        self._anchors.pop(view, None)

    def capture_time(self, view, rtp_timestamp, now_ns):
        anchor = self._anchors.get(view)
        if (
            anchor is None
            or rtp_timestamp is None
            or now_ns - self._sample_at >= SYNC_TTL * _NS
        ):
            return None
        delta = ((rtp_timestamp - anchor + _HALF_WRAP) & MASK) - _HALF_WRAP
        # Subtract the full half-round-trip uncertainty from the midpoint.
        captured_at = self._probe_sent / _NS + delta / RATE
        return captured_at if captured_at <= now_ns / _NS else None
