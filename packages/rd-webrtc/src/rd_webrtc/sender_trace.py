"""Opt-in timing of the pinned aiortc sender, without logging media payloads."""

import asyncio
import hashlib
import logging
import time

from rd_core.logging import log_video_trace

from .encoding import check_encoding_runtime

logger = logging.getLogger(__name__)


def _us():
    return time.monotonic_ns() // 1000


class SenderTrace:
    """The RTP loop handles one encoder job and one frame's sends at a time."""

    columns = (
        "rtp",
        "seq",
        "read_us",
        "queued_us",
        "start_us",
        "end_us",
        "sent_us",
        "packets",
        "slot_wait_us",
    )

    def __init__(self, sender, track, peer_id):
        check_encoding_runtime()
        self.sender = sender
        self.track = track
        self.generation = hashlib.sha256(peer_id.encode()).hexdigest()[:16]
        self.loop = asyncio.get_running_loop()
        self.samples = []
        self.job = None
        self.pending = None
        self.slot_wait_us = 0
        self.submissions = 0
        self.timer = None

    def run_in_executor(self, executor, encode, frame, force_keyframe):
        # Both upstream's default executor and the optional bounded pool enter
        # here immediately before submitting their original encoder callable.
        job = self.job = [_us(), None, None]
        self.submissions += 1

        def timed():
            job[1] = _us()
            try:
                return encode(frame, force_keyframe)
            finally:
                job[2] = _us()

        return self.loop.run_in_executor(executor, timed)

    def bind(self):
        sender = self.sender
        encode = sender._next_encoded_frame
        run_rtp = sender._run_rtp

        async def next_encoded(codec):
            self._sent()
            frame = await encode(codec)
            if frame is not None:
                self.pending = (
                    sender._RTCRtpSender__packet_count,
                    len(frame.payloads),
                    self.track._last_sequence,
                    round(self.track.last_captured_at * 1e6),
                    self.job,
                    self.slot_wait_us,
                )
            return frame

        async def run(codec):
            self.base_us = _us()
            self.last_packets = sender._RTCRtpSender__packet_count
            self.timer = self.loop.call_later(1, self._tick)
            try:
                await run_rtp(codec)
            finally:
                self.timer.cancel()
                self._sent()
                self._flush()
                self.track.sender_trace = None
                sender._RTCRtpSender__loop = self.loop
                sender._next_encoded_frame = encode
                del sender._run_rtp

        # aiortc 1.14 uses this private loop only to submit encoder work.
        sender._RTCRtpSender__loop = self
        sender._next_encoded_frame = next_encoded
        sender._run_rtp = run
        self.track.sender_trace = self

    def _sent(self):
        if self.pending is None:
            return
        before, expected, seq, read, job, slot_wait = self.pending
        self.pending = None
        # aiortc updates these fields ONLY after each original RTP send returns.
        # A cancelled/partially transmitted frame counts packets but no frame.
        if self.sender._RTCRtpSender__packet_count - before != expected:
            return
        self.samples.append(
            [
                self.sender._RTCRtpSender__rtp_timestamp,
                seq,
                *(t - self.base_us for t in (read, *job, _us())),
                expected,
                slot_wait,
            ]
        )

    def _tick(self):
        self._flush()
        self.timer = self.loop.call_later(1, self._tick)

    def _flush(self):
        now = _us()
        packets = self.sender._RTCRtpSender__packet_count
        message = {
            "view": self.track.id,
            "generation": self.generation,
            "ssrc": self.sender._ssrc,
            "base_us": self.base_us,
            "elapsed_us": now - self.base_us,
            "packets": packets - self.last_packets,
            "frames": len(self.samples),
            "submissions": self.submissions,
            "columns": self.columns,
            "samples": self.samples,
        }
        log_video_trace(logger, "video_tx", message)
        self.samples.clear()
        self.submissions = 0
        self.base_us = now
        self.last_packets = packets
