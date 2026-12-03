import asyncio
import json
import sys
import threading
import time
from collections import Counter
from types import SimpleNamespace

import pytest
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcrtpreceiver import RemoteStreamTrack


@pytest.mark.asyncio
async def test_stalled_loop_delivers_latest_with_one_notification():
    from rd_webrtc.receive_decoder import LatestOutput

    trace = SimpleNamespace(lock=threading.Lock(), counts=Counter())
    output = LatestOutput(trace)
    loop = asyncio.get_running_loop()
    output.offer(-1, (None, None, None, None, 0))
    await asyncio.sleep(0)
    assert output.qsize() == 1

    def produce():
        for serial in range(100):
            output.offer(serial, (None, None, None, None, serial))
        loop.call_soon_threadsafe(ready.set)

    ready = asyncio.Event()
    thread = threading.Thread(target=produce)
    thread.start()
    thread.join(1)  # Deliberately stall the receiving loop.
    assert not thread.is_alive()
    pending, notices = output.pending_stats(100)
    assert pending == [1, 1, 1] and notices[0:2] == [1, 1]
    assert trace.counts["pending_overwrite"] == 99
    await asyncio.wait_for(ready.wait(), 1)
    assert output.get_nowait()[0] == 99
    assert trace.counts["track_overwrite"] == 1
    assert output.empty()


@pytest.mark.asyncio
async def test_close_wakes_consumer_and_discards_late_delivery():
    from rd_webrtc.receive_decoder import LatestOutput

    track = RemoteStreamTrack("video")
    trace = SimpleNamespace(lock=threading.Lock(), counts={})
    old = track._queue = LatestOutput(trace)
    consumer = asyncio.create_task(track.recv())
    await asyncio.sleep(0)
    old.offer("stale", (None, None, None, None, 0))
    old.close()
    old.offer("later", (None, None, None, None, 0))
    with pytest.raises(MediaStreamError):
        await asyncio.wait_for(consumer, 1)
    fresh = RemoteStreamTrack("video")
    fresh._queue = LatestOutput(trace)
    fresh._queue.offer("fresh", (None, None, None, None, 1))
    assert (await asyncio.wait_for(fresh.recv(), 1))[0] == "fresh"
    assert old.empty()


@pytest.mark.asyncio
async def test_expired_input_is_rejected_and_full_input_can_close():
    from aiortc.jitterbuffer import JitterFrame
    from rd_webrtc.receive_decoder import BoundedInput, LatestOutput, monotonic_us

    trace = SimpleNamespace(
        lock=threading.Lock(), counts=Counter(), emit=False, decode_start=lambda frame: None,
    )
    trace.output = LatestOutput(trace)
    invalidations = []
    pending = BoundedInput(trace, 2, 120, lambda: invalidations.append(True))

    def frame():
        encoded = JitterFrame(b"delta", 12)
        encoded.rd_sample = (None, 12, 0, 0)
        return None, encoded

    pending.put(frame())
    pending.put(frame())
    assert pending.full()
    _, expired = pending.get_nowait()
    expired.rd_queued = monotonic_us() - 200_000
    assert not pending.allow_decode(expired)
    await asyncio.sleep(0)
    assert trace.counts["input_age"] == trace.counts["input_drop"] == 1
    assert invalidations == [True]
    assert pending.empty()
    retry = pending.pli_task
    pending.close()
    await asyncio.gather(retry, return_exceptions=True)

    pending = BoundedInput(trace, 2, 120, None)
    pending.put(frame())
    pending.put(frame())
    assert pending.full()
    pending.close()
    assert await asyncio.wait_for(asyncio.to_thread(pending.get), 1) is None
    assert pending.empty()


def test_one_slow_vp8_decoder_retries_pli_and_recovers(runtime_factory, local_tls, monkeypatch, caplog):
    from rd_core.async_compat import Runner

    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with Runner(loop_factory=factory) as runner:
        runner.run(check_vp8_recovery(runtime_factory, local_tls, monkeypatch, caplog))


async def check_vp8_recovery(runtime_factory, local_tls, monkeypatch, caplog):
    import aioice.ice
    from aiortc.rtp import RTCP_PSFB_PLI, RtcpPsfbPacket
    from aiortc.rtcrtpreceiver import RTCRtpReceiver
    from PyQt6.QtWidgets import QApplication
    from rd_core.settings import ClientNetworkSettings, CredentialSettings
    from rd_driving.infrastructure.video import FrameBuffer, WebRTCReceiver
    from rd_driving.ui.widgets.multi_video_widget import MultiVideoWidget
    from rd_vehicle.application.multi_camera_manager import MultiCameraManager
    from rd_vehicle.infrastructure.cameras.test_camera import TestCamera
    from rd_vehicle.infrastructure.streams.webrtc_streamer import WebRTCStreamer
    from rd_webrtc import receive_decoder

    monkeypatch.setenv("RD_VIDEO_TRACE", "1")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(aioice.ice, "get_host_addresses", lambda **kw: ["127.0.0.1"])
    caplog.set_level("INFO", logger="rd_webrtc.receiver_trace")
    caplog.set_level("INFO", logger="rd_driving.ui.video_trace")
    stall = threading.Event()
    release = threading.Event()
    release.set()
    pli_attempts = []
    lost_keyframes = []
    native_decoder = receive_decoder.get_decoder
    send_rtcp = RTCRtpReceiver._send_rtcp
    enqueue = receive_decoder.BoundedInput.put

    def get_decoder(codec):
        decoder = native_decoder(codec)
        if not threading.current_thread().name.endswith("-front"):
            return decoder
        decode = decoder.decode

        def slow(frame):
            if not release.is_set():
                stall.set()
                assert release.wait(5)
            return decode(frame)

        decoder.decode = slow
        return decoder

    async def drop_first_pli(receiver, packet):
        if receiver.track.id == "front" and isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_PLI:
            pli_attempts.append(time.monotonic())
            if len(pli_attempts) == 1:
                return
        await send_rtcp(receiver, packet)

    def drop_first_requested_keyframe(queue, item):
        _, encoded = item
        if (
            queue.trace.track.id == "front"
            and queue.waiting
            and pli_attempts
            and not lost_keyframes
            and receive_decoder._vp8_keyframe(encoded.data)
        ):
            lost_keyframes.append(encoded.rd_sample[1])
            return
        enqueue(queue, item)

    monkeypatch.setattr(receive_decoder, "get_decoder", get_decoder)
    monkeypatch.setattr(RTCRtpReceiver, "_send_rtcp", drop_first_pli)
    monkeypatch.setattr(receive_decoder.BoundedInput, "put", drop_first_requested_keyframe)
    app = QApplication.instance() or QApplication([])
    buffer = FrameBuffer()
    generation = buffer.begin_session()
    widget = MultiVideoWidget(buffer)
    widget.show()
    painted = {view: [] for view in buffer.positions}
    observe = widget._paint_trace.paint

    def on_paint(view, frame, start, end, painted_at):
        painted[view].append((frame.video_trace, frame.capture_estimate_at, painted_at))
        observe(view, frame, start, end, painted_at)

    widget._paint_trace.paint = on_paint
    build, _ = runtime_factory
    server = build(("signaling",))
    await server.start()
    port = server.services["signaling"]._server.sockets[0].getsockname()[1]
    network = ClientNetworkSettings(
        signaling_url=f"wss://127.0.0.1:{port}", signaling_ca_file=local_tls[0],
        reconnect_delay_s=0.05,
    )
    publisher = WebRTCStreamer("video", network, CredentialSettings("TEST_VEHICLE"), session=42)
    receiver = WebRTCReceiver("video", network, CredentialSettings("TEST_DRIVER"), video_decode_mode="bounded")
    manager = MultiCameraManager(publisher)
    for view in buffer.positions:
        manager.add_camera(TestCamera(width=96, height=64, fps=30, name=view))

    def receive(view, pixels, source, captured_at, estimate, *, video_trace):
        buffer.put(
            view, pixels, source=source, generation=generation,
            capture_estimate_at=estimate, video_trace=video_trace,
        )

    async def until(predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline
            app.processEvents()
            await asyncio.sleep(0.01)

    receiver.on_frame(receive, include_capture_estimate=True, include_trace=True)
    receiver.on_overload(
        lambda view, source: buffer.invalidate_source(
            source, generation=generation, view=view
        )
    )
    tasks = []
    try:
        await manager.start()
        tasks = [asyncio.create_task(endpoint.start()) for endpoint in (publisher, receiver)]
        await until(lambda: all(rows and rows[-1][1] is not None for rows in painted.values()))
        connection = next(iter(receiver.peers.values()))
        before = {view: len(samples) for view, samples in painted.items()}
        release.clear()
        await until(lambda: stall.is_set() and len(pli_attempts) >= 2)
        await until(lambda: all(len(painted[v]) >= before[v] + 4 for v in ("back", "left", "right")))
        assert len(painted["front"]) == before["front"]
        released_at = time.monotonic()
        closure_sample = len(painted["front"])
        release.set()
        await until(lambda: len(painted["front"]) > closure_sample + 2, timeout=2)
        _, captured, shown = painted["front"][closure_sample]
        assert captured is not None and 0 <= shown - captured < 0.3
        assert shown - released_at < 1
        assert len(lost_keyframes) == 1
        assert len(pli_attempts) >= 3
        await until(lambda: time.monotonic() >= shown + 0.5)
        for view, samples in painted.items():
            during = [sample[2] for sample in samples if shown <= sample[2] < shown + 0.5]
            assert len(during) >= 4, view
            edges = [shown, *during, shown + 0.5]
            assert max(b - a for a, b in zip(edges, edges[1:])) < 0.5
        assert next(iter(receiver.peers.values())) is connection

        stall.clear()
        release.clear()
        previous_pli = len(pli_attempts)
        await until(stall.is_set)
        await until(lambda: len(pli_attempts) > previous_pli)
        closing = asyncio.create_task(receiver.close())
        await asyncio.sleep(0.04)
        assert not closing.done()  # Native decoder is still running; the loop is live.
        release.set()
        await asyncio.wait_for(closing, 2)
    finally:
        release.set()
        await manager.stop()
        await asyncio.gather(receiver.close(), publisher.close())
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.stop()
        widget.close()
    rows = [
        json.loads(message.removeprefix("video_rx "))
        for message in caplog.messages if message.startswith("video_rx ")
    ]
    assert max(row["input"][1] for row in rows) <= 4
    assert sum(row.get("decoder_recoveries", 0) for row in rows if row["view"] == "front") >= 1
    assert not any(thread.name.startswith("rd-video-decoder-") for thread in threading.enumerate())
