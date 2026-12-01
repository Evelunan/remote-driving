"""Bound aiortc video decode latency by dropping obsolete work under overload."""

from __future__ import annotations

import asyncio
import queue
from dataclasses import dataclass

from aiortc import __version__

MAX_PENDING_VP8_FRAMES = 2


class LatestVideoFrameQueue(asyncio.Queue):
    """Keep only the newest decoded frame for the application consumer."""

    def __init__(self):
        super().__init__(maxsize=1)
        self.dropped_frames = 0

    async def put(self, item):
        if self.full():
            self.get_nowait()
            if item is not None:
                self.dropped_frames += 1
        self.put_nowait(item)


class Vp8DecoderQueue(queue.Queue):
    """Bound compressed VP8 work and resume only from a decodable keyframe."""

    def __init__(self, on_keyframe_required, max_frames=MAX_PENDING_VP8_FRAMES):
        super().__init__(maxsize=max_frames)
        self._on_keyframe_required = on_keyframe_required
        self.waiting_for_keyframe = False
        self.dropped_frames = 0
        self.overflows = 0

    @staticmethod
    def _keyframe(item):
        codec, frame = item
        return codec.name.lower() == "vp8" and frame.data and not frame.data[0] & 1

    def _discard_pending(self):
        count = 0
        while True:
            try:
                super().get_nowait()
                count += 1
            except queue.Empty:
                return count

    def _put_nowait(self, item):
        queue.Queue.put(self, item, block=False)

    def put(self, item, block=True, timeout=None):
        if item is None:
            self.dropped_frames += self._discard_pending()
            self._put_nowait(None)
            return

        if self.waiting_for_keyframe:
            if self._keyframe(item):
                self.waiting_for_keyframe = False
                self._put_nowait(item)
            else:
                self.dropped_frames += 1
            return

        try:
            self._put_nowait(item)
            return
        except queue.Full:
            self.overflows += 1
            self.dropped_frames += self._discard_pending()

        if self._keyframe(item):
            self._put_nowait(item)
        else:
            self.dropped_frames += 1
            self.waiting_for_keyframe = True
            self._on_keyframe_required()


@dataclass(frozen=True)
class ReceiverBackpressure:
    decoder_queue: Vp8DecoderQueue | None
    output_queue: LatestVideoFrameQueue

    def diagnostics(self):
        decoder = self.decoder_queue
        return {
            "decoder_queue": decoder.qsize() if decoder is not None else None,
            "decoder_dropped": decoder.dropped_frames if decoder is not None else 0,
            "decoder_overflows": decoder.overflows if decoder is not None else 0,
            "decoded_queue": self.output_queue.qsize(),
            "decoded_dropped": self.output_queue.dropped_frames,
        }


def enable_receiver_backpressure(transceiver):
    """Install version-reviewed queues before aiortc starts its decoder thread."""
    if __version__ != "1.14.0":
        raise RuntimeError("review video backpressure for this aiortc version")

    receiver = transceiver.receiver
    track = receiver.track
    decoder_queue = receiver._RTCRtpReceiver__decoder_queue
    decoder_thread = receiver._RTCRtpReceiver__decoder_thread
    output_queue = track._queue
    if (
        decoder_thread is not None
        or type(decoder_queue) is not queue.Queue
        or decoder_queue.maxsize
        or type(output_queue) is not asyncio.Queue
        or output_queue.maxsize
    ):
        raise RuntimeError("expected unused aiortc video decode queues")

    latest = LatestVideoFrameQueue()
    track._queue = latest
    bounded = None
    codecs = transceiver._codecs
    if codecs and codecs[0].mimeType.lower() == "video/vp8":

        def request_keyframe():
            sources = receiver.getSynchronizationSources()
            if sources:
                asyncio.create_task(receiver._send_rtcp_pli(sources[0].source))

        bounded = Vp8DecoderQueue(request_keyframe)
        receiver._RTCRtpReceiver__decoder_queue = bounded

    return ReceiverBackpressure(bounded, latest)
