"""Per-receiver decoder delivery for the pinned aiortc version."""

import asyncio
import logging
import threading

from aiortc.codecs import get_decoder

from .receiver_trace import ObservedInput, ObservedOutput, monotonic_us

logger = logging.getLogger(__name__)


class LatestOutput(ObservedOutput):
    """Keep one decoded frame before and one after the event-loop boundary."""

    def __init__(self, trace):
        super().__init__(trace, maxsize=1)
        self.loop = asyncio.get_running_loop()
        self.latest = None
        self.scheduled_at = None
        self.closed = False
        self.epoch = 0
        self.slot_peak = self.notice_peak = 0

    def offer(self, frame, sample, epoch=0):
        """Called by the decoder thread."""
        with self.trace.lock:
            if self.closed:
                return
            if epoch != self.epoch:
                self.trace.counts["obsolete_output"] += 1
                return
            if self.latest is not None:
                counts = self.trace.counts
                counts["pending_overwrite"] = counts.get("pending_overwrite", 0) + 1
            self.latest = (frame, sample)
            self.slot_peak = 1
            if self.scheduled_at is None:
                self.scheduled_at = monotonic_us()
                self.notice_peak = 1
                self.loop.call_soon_threadsafe(self._deliver_latest)

    def _deliver_latest(self):
        with self.trace.lock:
            latest, self.latest = self.latest, None
            self.scheduled_at = None
        if latest is not None:
            if not self.empty():
                self.get_nowait()
                self.trace.counts["track_overwrite"] += 1
            self.put_nowait((*latest, monotonic_us()))

    def close(self):
        """Called on the owning loop, including when the consumer is waiting."""
        with self.trace.lock:
            if self.closed:
                return
            self.closed = True
            self.latest = None
        if not self.empty():
            self.get_nowait()
        self.put_nowait(None)

    def invalidate(self, epoch):
        # Discard old frames while retaining an already scheduled notification.
        with self.trace.lock:
            self.epoch = epoch
            if self.latest is not None:
                self.trace.counts["obsolete_output"] += 1
                self.latest = None
        if not self.empty():
            self.get_nowait()
            self.trace.counts["obsolete_output"] += 1

    def pending_stats(self, now):
        # The caller holds trace.lock, so the snapshot cannot race offer().
        size = int(self.latest is not None)
        age = max(0, now - self.latest[1][-1]) if size else 0
        pending = [size, self.slot_peak, age]
        scheduled = int(self.scheduled_at is not None)
        age = max(0, now - self.scheduled_at) if scheduled else 0
        notices = [scheduled, self.notice_peak, age]
        self.slot_peak, self.notice_peak = size, scheduled
        return pending, notices


def _vp8_keyframe(data):
    if len(data) < 10 or data[0] & 1 or data[3:6] != b"\x9d\x01\x2a":
        return False
    width = int.from_bytes(data[6:8], "little") & 0x3FFF
    height = int.from_bytes(data[8:10], "little") & 0x3FFF
    return width > 0 and height > 0


class BoundedInput(ObservedInput):
    """On VP8 overflow, admit a complete keyframe before accepting deltas."""

    pli_interval_us = 250_000

    def __init__(self, trace, capacity, max_wait_ms, invalidate):
        super().__init__(trace, maxsize=capacity)
        self.loop = asyncio.get_running_loop()
        self.max_wait_us = max_wait_ms * 1000
        self.invalidate = invalidate
        self.epoch = 0
        self.closed = self.waiting = self.recovering = False
        self.ssrc = None
        self.pli_task = None
        self.last_pli = None
        self.worker_rejected_epoch = None

    def bind(self):
        # ReceiverTrace is already installed. Apply the same limit to PLIs
        # from jitter loss and from compressed-queue recovery.
        receiver = self.trace.receiver
        send_pli = receiver._send_rtcp_pli

        async def limited_pli(ssrc):
            now = monotonic_us()
            if self.last_pli is None or now - self.last_pli >= self.pli_interval_us:
                self.last_pli = now
                await send_pli(ssrc)

        receiver._send_rtcp_pli = limited_pli

    def put(self, item, *args, **kwargs):
        if self.closed:
            return
        _, frame = item
        self.ssrc = frame.rd_sample[0] or self.ssrc
        with self.mutex:
            depth = self._qsize()
            oldest = self.queue[0][1].rd_queued if depth else None
        if depth >= self.maxsize:
            self.recover("input_full")
        elif oldest is not None and monotonic_us() - oldest >= self.max_wait_us:
            self.recover("input_age")
        frame.rd_epoch = self.epoch
        frame.rd_recovery_key = self.waiting and _vp8_keyframe(frame.data)
        if self.waiting:
            if not frame.rd_recovery_key:
                self.trace.counts["input_drop"] += 1
                return
            self.waiting = False
        # RTP is the only producer. Decode can only reduce depth since the check.
        super().put(item, block=False)

    def recover(self, reason, expected_epoch=None):
        if self.closed or (expected_epoch is not None and expected_epoch != self.epoch):
            return
        self.epoch += 1
        self.waiting = self.recovering = True
        self.trace.output.invalidate(self.epoch)
        if self.invalidate is not None:
            self.invalidate()
        with self.mutex:
            dropped = self._qsize()
            self.queue.clear()
        self.trace.counts[reason] += 1
        self.trace.counts["input_drop"] += dropped
        self.event(reason)
        if self.pli_task is None or self.pli_task.done():
            self.pli_task = self.loop.create_task(self.request_keyframe(), name="video-pli-retry")

    async def request_keyframe(self):
        while self.recovering and not self.closed:
            if self.ssrc is not None:
                try:
                    await self.trace.receiver._send_rtcp_pli(self.ssrc)
                except ConnectionError:
                    return
            # Add a small guard so a timer waking just before the rate limit
            # does not defer a request by another full interval.
            await asyncio.sleep((self.pli_interval_us + 1000) / 1e6)

    def allow_decode(self, frame):
        if frame.rd_epoch != self.worker_rejected_epoch and frame.rd_epoch == self.epoch:
            if monotonic_us() - frame.rd_queued < self.max_wait_us:
                return True
            self.reject(frame, "input_age")
        with self.trace.lock:
            self.trace.counts["input_worker_drop"] += 1
        return False

    def reject(self, frame, reason):
        # A worker skips the rest of this epoch while the loop handles recovery.
        self.worker_rejected_epoch = frame.rd_epoch
        self.loop.call_soon_threadsafe(self.recover, reason, frame.rd_epoch)

    def recovered(self, epoch, rtp):
        if self.closed or epoch != self.epoch:
            return
        self.recovering = False
        self.trace.counts["decoder_recoveries"] += 1
        self.event("decoder_recovered", rtp)

    def event(self, name, rtp=None):
        if self.trace.emit:
            self.trace.recovery_events.append([name, self.epoch, self.ssrc, rtp, monotonic_us()])

    def close(self):
        self.closed = True
        if self.pli_task is not None:
            self.pli_task.cancel()
        super().close()


class LatestDecoder:
    """Preserve aiortc's RTP/RTCP handling and own the decoder thread lifetime."""

    def __init__(self, trace, *, input_limit=None, invalidate=None):
        self.trace = trace
        self.receiver = trace.receiver
        self.loop = asyncio.get_running_loop()
        self.join_task = None
        trace.output = LatestOutput(trace)
        self.bounded = None
        if input_limit is not None:
            capacity, wait_ms = input_limit
            self.bounded = trace.input = BoundedInput(trace, capacity, wait_ms, invalidate)

    def bind(self):
        receiver = self.receiver
        stop = receiver.stop

        async def stop_and_wait():
            try:
                await stop()
            finally:
                if self.join_task is not None:
                    await asyncio.shield(self.join_task)

        receiver.receive = self.start
        receiver._RTCRtpReceiver__stop_decoder = self.stop_decoder
        receiver.stop = stop_and_wait
        if self.bounded is not None:
            self.bounded.bind()

    async def start(self, parameters):
        # Mirrors RTCRtpReceiver.receive in 1.14.0. The private decoder
        # worker is the only substituted part of the receiver setup.
        receiver = self.receiver
        if receiver._RTCRtpReceiver__started:
            return
        for codec in parameters.codecs:
            receiver._RTCRtpReceiver__codecs[codec.payloadType] = codec
        for encoding in parameters.encodings:
            if encoding.rtx:
                receiver._RTCRtpReceiver__rtx_ssrc[encoding.rtx.ssrc] = encoding.ssrc
        thread = threading.Thread(target=self.decode, name=f"rd-video-decoder-{self.trace.track.id}")
        receiver._RTCRtpReceiver__decoder_thread = thread
        thread.start()
        receiver.transport._register_rtp_receiver(receiver, parameters)
        receiver._RTCRtpReceiver__rtcp_task = self.loop.create_task(receiver._run_rtcp())
        receiver._RTCRtpReceiver__started = True

    def decode(self):
        decoder = None
        decoder_state = None
        try:
            while (item := self.trace.input.get()) is not None:
                codec, encoded = item
                epoch = 0
                if self.bounded is not None:
                    if not self.bounded.allow_decode(encoded):
                        continue
                    epoch = encoded.rd_epoch
                state = codec.name, epoch
                if state != decoder_state:
                    decoder = get_decoder(codec)
                    decoder_state = state
                frames = decoder.decode(encoded)
                if self.bounded is not None and encoded.rd_recovery_key:
                    # FFmpeg/libvpx through PyAV can leave key_frame unset.
                    # The assembled VP8 header established keyframe identity.
                    if not frames or frames[0].pts != encoded.timestamp:
                        self.bounded.reject(encoded, "keyframe_decode_failed")
                        continue
                    self.loop.call_soon_threadsafe(
                        self.bounded.recovered, epoch, encoded.rd_sample[1]
                    )
                for frame in frames:
                    self.trace.output.offer(frame, self.trace.decoded(frame), epoch)
        except Exception as exc:
            logger.error("Video decoder worker failed (%s)", type(exc).__name__)
        finally:
            self.loop.call_soon_threadsafe(self.trace.output.close)

    def stop_decoder(self):
        receiver = self.receiver
        thread = receiver._RTCRtpReceiver__decoder_thread
        if thread is not None:
            receiver._RTCRtpReceiver__decoder_thread = None
            self.trace.output.close()
            self.trace.input.close()
            self.join_task = self.loop.create_task(asyncio.to_thread(thread.join))
