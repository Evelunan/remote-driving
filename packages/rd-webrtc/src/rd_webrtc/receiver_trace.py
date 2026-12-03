"""Observe aiortc 1.14's stock receive queues without changing their policy."""

import asyncio
import hashlib
import logging
import queue
import threading
import time
from collections import Counter, OrderedDict

from aiortc import __version__
from rd_core.logging import log_video_trace

logger = logging.getLogger(__name__)


def monotonic_us():
    return time.perf_counter_ns() // 1000


class ObservedInput(queue.Queue):
    def __init__(self, trace, maxsize=0):
        super().__init__(maxsize=maxsize)
        self.trace = trace
        self.peak = 0

    def _put(self, item):
        super()._put(item)
        self.peak = max(self.peak, self._qsize())

    def put(self, item, *args, **kwargs):
        if item is not None:
            item[1].rd_queued = monotonic_us()
        return super().put(item, *args, **kwargs)

    def get(self, *args, **kwargs):
        item = super().get(*args, **kwargs)
        if item is not None:
            self.trace.decode_start(item[1])
        return item

    def stats(self, now):
        with self.mutex:
            size = self._qsize()
            stamp = self.queue[0][1].rd_queued if size and self.queue[0] is not None else now
            peak, self.peak = self.peak, size
            return [size, peak, now - stamp]

    def close(self):
        with self.not_empty:
            self.queue.clear()
            self.queue.append(None)
            self.not_empty.notify()


class ObservedOutput(asyncio.Queue):
    def __init__(self, trace, maxsize=0):
        super().__init__(maxsize=maxsize)
        self.trace = trace
        self.peak = 0

    def put(self, frame):
        # Upstream calls put() on the decoder thread before submitting the
        # returned coroutine to asyncio.run_coroutine_threadsafe().
        if frame is None:
            return super().put(None)
        sample = self.trace.decoded(frame)
        with self.trace.lock:
            self.trace.pending[id(frame)] = sample[-1]
            self.trace.pending_peak = max(self.trace.pending_peak, len(self.trace.pending))
        return self.deliver(frame, sample)

    async def deliver(self, frame, sample):
        with self.trace.lock:
            self.trace.pending.pop(id(frame), None)
        await super().put((frame, sample, monotonic_us()))

    def _put(self, item):
        super()._put(item)
        self.peak = max(self.peak, self.qsize())

    def stats(self, now):
        size = self.qsize()
        stamp = self._queue[0][2] if size and self._queue[0] is not None else now
        peak, self.peak = self.peak, size
        return [size, peak, now - stamp]

    def pending_stats(self, now):
        pending = len(self.trace.pending)
        oldest = next(iter(self.trace.pending.values()), now)
        stats = [pending, self.trace.pending_peak, max(0, now - oldest)]
        self.trace.pending_peak = pending
        return stats, stats


class ReceiverTrace:
    """One trace per track. Only frame metadata crosses threads."""

    def __init__(self, receiver, viewer_id, *, emit=True, mode="stock"):
        if __version__ != "1.14.0":
            raise RuntimeError("review the video receiver trace for this aiortc version")
        self.receiver = receiver
        self.track = receiver.track
        self.generation = hashlib.sha256(viewer_id.encode()).hexdigest()[:16]
        self.emit = emit
        self.mode = mode
        self.lock = threading.Lock()
        self.arrivals = OrderedDict()
        self.decoding = OrderedDict()
        self.counts = Counter()
        self.assembled = []
        self.decode_samples = []
        self.consumed = []
        self.recovery_events = []
        self.pending = OrderedDict()
        self.pending_peak = 0
        self.input = ObservedInput(self)
        self.output = ObservedOutput(self)
        self.delivered = None
        self.last_packet_at = 0
        self.base = monotonic_us()
        self.timer = None

    def bind(self):
        receiver, track = self.receiver, self.track
        jitter = receiver._RTCRtpReceiver__jitter_buffer
        add, handle, pli, recv = jitter.add, receiver._handle_rtp_packet, receiver._send_rtcp_pli, track.recv

        async def on_packet(packet, arrival_time_ms):
            self.last_packet_at = monotonic_us()
            self.counts["rtp_packets"] += 1
            await handle(packet, arrival_time_ms)

        def on_jitter(packet):
            # At this boundary RTX has already been unwrapped by aiortc.
            first = self.arrivals.setdefault(packet.timestamp, (packet.ssrc, self.last_packet_at))
            if first[0] != packet.ssrc:
                self.arrivals[packet.timestamp] = (None, first[1])
            if len(self.arrivals) > jitter.capacity * 2:
                self.arrivals.popitem(last=False)
            loss, frame = add(packet)
            if frame is not None:
                ssrc, first_at = self.arrivals.pop(frame.timestamp, (None, None))
                assembled_at = monotonic_us()
                frame.rd_sample = (ssrc, frame.timestamp, first_at, assembled_at)
                if self.emit:
                    self.assembled.append(frame.rd_sample)
            return loss, frame

        async def on_pli(ssrc):
            self.counts["pli_calls"] += 1
            await pli(ssrc)

        async def on_recv():
            frame, sample, queued_at = await recv()
            self.delivered = sample + (queued_at, monotonic_us())
            return frame

        receiver._RTCRtpReceiver__decoder_queue = self.input
        receiver._handle_rtp_packet = on_packet
        receiver._send_rtcp_pli = on_pli
        jitter.add = on_jitter
        track._queue = self.output
        track.recv = on_recv
        if self.emit:
            self.timer = asyncio.get_running_loop().call_later(1, self.tick)

    def decode_start(self, frame):
        sample = frame.rd_sample[:2] + (frame.rd_queued, monotonic_us())
        self.decoding[frame.timestamp] = sample
        if len(self.decoding) > 128:
            self.decoding.popitem(last=False)

    def decoded(self, frame):
        sample = self.decoding.pop(frame.pts, (None, None, None, None)) + (monotonic_us(),)
        if self.emit:
            with self.lock:
                self.decode_samples.append(sample)
        return sample

    def consume(self, converted_at, published_at, estimate, probe_error):
        sample = self.delivered
        self.consumed.append(sample[:2] + sample[-2:] + (
            converted_at, published_at, estimate, probe_error,
        ))

    def tick(self):
        self.flush()
        self.timer = asyncio.get_running_loop().call_later(1, self.tick)

    def stop(self):
        if self.timer is not None:
            self.timer.cancel()
            self.flush()

    def flush(self):
        now = monotonic_us()
        with self.lock:
            decoded, self.decode_samples = self.decode_samples, []
            pending_stats, notice_stats = self.output.pending_stats(now)
            counts = dict(self.counts)
            self.counts.clear()
        log_video_trace(logger, "video_rx", {
            "view": self.track.id,
            "generation": self.generation,
            "base_us": self.base,
            "end_us": now,
            "mode": self.mode,
            **counts,
            "assembled": self.assembled,
            "decoded": decoded,
            "consumed": self.consumed,
            "recovery_events": self.recovery_events,
            "input": self.input.stats(now),
            "pending": pending_stats,
            "notifications": notice_stats,
            "track": self.output.stats(now),
        })
        self.base = now
        self.assembled.clear()
        self.consumed.clear()
        self.recovery_events.clear()
