import asyncio
import queue
from types import SimpleNamespace

import pytest
from aiortc.jitterbuffer import JitterFrame
from rd_webrtc.receiver_backpressure import (
    LatestVideoFrameQueue,
    Vp8DecoderQueue,
    enable_receiver_backpressure,
)


def encoded(value):
    return SimpleNamespace(name="VP8"), JitterFrame(bytes([value]), 0)


@pytest.mark.asyncio
async def test_decoded_output_keeps_only_latest_frame_and_end_wins():
    frames = LatestVideoFrameQueue()
    await frames.put("old")
    await frames.put("new")
    assert frames.qsize() == 1 and frames.dropped_frames == 1
    assert await frames.get() == "new"

    await frames.put("unread")
    await frames.put(None)
    assert await frames.get() is None
    assert frames.dropped_frames == 1


def test_vp8_overflow_discards_dependency_chain_until_keyframe():
    keyframe_requests = []
    frames = Vp8DecoderQueue(lambda: keyframe_requests.append(True), max_frames=2)
    frames.put(encoded(1))
    frames.put(encoded(1))
    frames.put(encoded(1))
    assert frames.empty() and frames.waiting_for_keyframe
    assert frames.dropped_frames == 3
    assert frames.overflows == 1 and keyframe_requests == [True]

    frames.put(encoded(1))
    assert frames.empty() and frames.dropped_frames == 4
    frames.put(encoded(0))
    assert frames.get_nowait()[1].data == b"\x00"
    assert not frames.waiting_for_keyframe

    frames.put(encoded(0))
    frames.put(None)
    assert frames.get_nowait() is None


@pytest.mark.asyncio
async def test_adapter_bounds_aiortc_queues_and_requests_pli():
    requests = []

    async def request(ssrc):
        requests.append(ssrc)

    track = SimpleNamespace(_queue=asyncio.Queue())
    receiver = SimpleNamespace(
        track=track,
        _RTCRtpReceiver__decoder_queue=queue.Queue(),
        _RTCRtpReceiver__decoder_thread=None,
        getSynchronizationSources=lambda: [SimpleNamespace(source=42)],
        _send_rtcp_pli=request,
    )
    transceiver = SimpleNamespace(
        receiver=receiver,
        _codecs=[SimpleNamespace(mimeType="video/VP8")],
    )
    state = enable_receiver_backpressure(transceiver)
    assert receiver._RTCRtpReceiver__decoder_queue is state.decoder_queue
    assert track._queue is state.output_queue

    for _ in range(3):
        state.decoder_queue.put(encoded(1))
    await asyncio.sleep(0)
    assert requests == [42]
    assert state.diagnostics() == {
        "decoder_queue": 0,
        "decoder_dropped": 3,
        "decoder_overflows": 1,
        "decoded_queue": 0,
        "decoded_dropped": 0,
    }


def test_h264_keeps_upstream_decoder_queue_but_bounds_decoded_output():
    decoder = queue.Queue()
    track = SimpleNamespace(_queue=asyncio.Queue())
    receiver = SimpleNamespace(
        track=track,
        _RTCRtpReceiver__decoder_queue=decoder,
        _RTCRtpReceiver__decoder_thread=None,
    )
    state = enable_receiver_backpressure(
        SimpleNamespace(
            receiver=receiver,
            _codecs=[SimpleNamespace(mimeType="video/H264")],
        )
    )
    assert state.decoder_queue is None
    assert receiver._RTCRtpReceiver__decoder_queue is decoder
    assert track._queue is state.output_queue
