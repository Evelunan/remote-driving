"""Per-receiver decoder delivery for the pinned aiortc version."""

import asyncio
import logging
import threading

from aiortc.codecs import get_decoder

from .receiver_trace import ObservedOutput, monotonic_us

logger = logging.getLogger(__name__)


class LatestOutput(ObservedOutput):
    """Keep one decoded frame before and one after the event-loop boundary."""

    def __init__(self, trace):
        super().__init__(trace, maxsize=1)
        self.loop = asyncio.get_running_loop()
        self.latest = None
        self.scheduled_at = None
        self.closed = False
        self.slot_peak = self.notice_peak = 0

    def offer(self, frame, sample):
        """Called by the decoder thread."""
        with self.trace.lock:
            if self.closed:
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


class LatestDecoder:
    """Preserve aiortc's RTP/RTCP handling and own the decoder thread lifetime."""

    def __init__(self, trace):
        self.trace = trace
        self.receiver = trace.receiver
        self.loop = asyncio.get_running_loop()
        self.join_task = None
        trace.output = LatestOutput(trace)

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
        thread = threading.Thread(target=self.decode, name="video-decoder")
        receiver._RTCRtpReceiver__decoder_thread = thread
        thread.start()
        receiver.transport._register_rtp_receiver(receiver, parameters)
        receiver._RTCRtpReceiver__rtcp_task = self.loop.create_task(receiver._run_rtcp())
        receiver._RTCRtpReceiver__started = True

    def decode(self):
        decoder = None
        codec_name = None
        try:
            while (item := self.trace.input.get()) is not None:
                codec, encoded = item
                if codec.name != codec_name:
                    decoder = get_decoder(codec)
                    codec_name = codec.name
                for frame in decoder.decode(encoded):
                    self.trace.output.offer(frame, self.trace.decoded(frame))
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
