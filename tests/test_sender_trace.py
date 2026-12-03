import asyncio
import hashlib
import json
import logging
import time
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest
from aiortc.codecs import CODECS
from aiortc.rtp import RtpPacket
from av import VideoFrame
from rd_core.settings import ClientNetworkSettings, CredentialSettings
from rd_vehicle.infrastructure.cameras import pyav_camera
from rd_vehicle.infrastructure.streams.webrtc_streamer import WebRTCStreamer
from rd_webrtc.video import CapturedImage


def messages(caplog, prefix):
    return [
        json.loads(record.getMessage().removeprefix(prefix))
        for record in caplog.records
        if record.getMessage().startswith(prefix)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("workers", [None, 1])
async def test_sender_trace_matches_successfully_sent_packets(
    monkeypatch, caplog, workers
):
    monkeypatch.setenv("RD_VIDEO_TRACE", "1")
    caplog.set_level(logging.INFO, logger="rd_webrtc.sender_trace")
    secret_id = "viewer-unique-id"
    streamer = WebRTCStreamer(
        "room",
        ClientNetworkSettings(),
        CredentialSettings(),
        session=1,
        encoder_workers=workers,
    )
    streamer.register_video_track("front", fps=100)
    peer = await streamer._create_peer(secret_id)
    sender = peer.pc.getSenders()[0]
    vp8 = next(c for c in CODECS["video"] if c.mimeType == "video/VP8")
    # Use noisy frames so a picture spans multiple real serialized packets.
    pixels = np.random.default_rng(42).integers(0, 256, (240, 320, 3), dtype=np.uint8)
    pixels.flags.writeable = False
    seq, packets = 0, []

    async def publish():
        nonlocal seq
        seq += 1
        await streamer.push_frame(CapturedImage(seq, time.monotonic(), pixels), "front")

    async def transmit(data):
        p = RtpPacket.parse(data)
        packets.append(p)
        if p.marker:
            if seq == 3:
                sender.track.stop()
            else:
                await publish()

    monkeypatch.setattr(sender.transport, "_send_rtp", transmit)
    try:
        await publish()
        await asyncio.wait_for(sender._run_rtp(vp8), 5)
        rows = messages(caplog, "video_tx ")
        assert all(
            row["view"] == "front" and row["ssrc"] == sender._ssrc for row in rows
        )
        expected_id = hashlib.sha256(secret_id.encode()).hexdigest()[:16]
        assert all(row["generation"] == expected_id for row in rows)
        assert secret_id not in caplog.text
        assert sum(row["frames"] for row in rows) == 3
        assert sum(row["packets"] for row in rows) == len(packets) > 3
        samples = [dict(zip(row["columns"], s)) for row in rows for s in row["samples"]]
        assert [s["rtp"] for s in samples] == [p.timestamp for p in packets if p.marker]
        assert [s["seq"] for s in samples] == [1, 2, 3]
        marker_indices = [
            index + 1 for index, packet in enumerate(packets) if packet.marker
        ]
        assert [s["packets"] for s in samples] == [
            end - start for start, end in zip([0, *marker_indices], marker_indices)
        ]
        for s in samples:
            assert (
                s["read_us"]
                <= s["queued_us"]
                <= s["start_us"]
                <= s["end_us"]
                <= s["sent_us"]
            )
    finally:
        await streamer.close()


def test_camera_reopen_after_driver_clock_resets(monkeypatch, caplog):
    monkeypatch.setenv("RD_VIDEO_TRACE", "1")
    monkeypatch.setattr(pyav_camera.platform, "system", lambda: "Linux")
    caplog.set_level(logging.INFO)
    origins = iter([48_000, 0])

    class Container:
        streams = SimpleNamespace(
            video=[
                SimpleNamespace(
                    index=0,
                    average_rate=30,
                    codec_context=SimpleNamespace(name="mjpeg"),
                )
            ]
        )

        def decode(self, video):
            pts = next(origins)
            while True:
                frame = VideoFrame(32, 24, "bgr24")
                frame.pts, frame.time_base = pts, Fraction(1, 90000)
                yield frame
                pts += 3000

        def close(self):
            pass

    monkeypatch.setattr(pyav_camera.av, "open", lambda *a, **kw: Container())
    camera = pyav_camera.PyAVCamera(0, "front")
    for _ in range(2):
        camera.start_capture()
        try:
            deadline = time.monotonic() + 1
            while camera.get_snapshot() is None:
                assert time.monotonic() < deadline
                time.sleep(0.005)
        finally:
            camera.stop_capture()
    rows = messages(caplog, "video_camera ")
    assert [(r["camera_open"], r["first_driver_pts"]) for r in rows] == [
        (1, 48000),
        (2, 0),
    ]
    assert all(
        r["time_base"] == "1/90000" and r["driver_pts_missing"] == 0 for r in rows
    )
    assert rows[1]["seq"] > rows[0]["seq"]
    assert rows[1]["read_at_s"] >= rows[0]["read_at_s"]
    assert camera.diagnostics["format"] == "mjpeg"


@pytest.mark.asyncio
async def test_trace_records_idle_window_and_partial_send(monkeypatch, caplog):
    monkeypatch.setenv("RD_VIDEO_TRACE", "1")
    caplog.set_level(logging.INFO, logger="rd_webrtc.sender_trace")
    streamer = WebRTCStreamer(
        "room", ClientNetworkSettings(), CredentialSettings(), session=1
    )
    streamer.register_video_track("front")
    peer = await streamer._create_peer("viewer")
    sender = peer.pc.getSenders()[0]
    vp8 = next(c for c in CODECS["video"] if c.mimeType == "video/VP8")
    packets = []

    async def fail_after_first(data):
        if packets:
            raise ConnectionError
        packets.append(RtpPacket.parse(data))

    monkeypatch.setattr(sender.transport, "_send_rtp", fail_after_first)
    sending = asyncio.create_task(sender._run_rtp(vp8))
    try:
        deadline = time.monotonic() + 3
        while not messages(caplog, "video_tx "):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        pixels = np.random.default_rng(7).integers(
            0, 256, (240, 320, 3), dtype=np.uint8
        )
        pixels.flags.writeable = False
        await streamer.push_frame(CapturedImage(1, time.monotonic(), pixels), "front")
        await asyncio.wait_for(sending, 3)
        rows = messages(caplog, "video_tx ")
        assert rows[0]["packets"] == rows[0]["frames"] == 0
        assert sum(r["packets"] for r in rows) == 1
        assert sum(r["frames"] for r in rows) == 0
        assert sum(r["submissions"] for r in rows) == 1
        assert not packets[0].marker
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await streamer.close()
