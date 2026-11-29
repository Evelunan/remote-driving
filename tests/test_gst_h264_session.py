"""Native H.264 over the real authenticated signaling service."""

import asyncio
import os
import time
from dataclasses import replace

import pytest
from rd_core.configuration import ConfigError
from rd_core.settings import CameraSettings, ClientNetworkSettings, CredentialSettings
from rd_gst_media.clock import PublisherClock, ReceiverClock
from rd_gst_media.session import (
    GStreamerPublisher,
    GStreamerReceiver,
    check_receiver_config,
    check_sender_config,
)


def test_capture_clock_wrap_loss_expiry_and_view_invalidation():
    sender, receiver = PublisherClock(), ReceiverClock()
    full = (1 << 32) - 1
    sender.record("front", full - 700, 10_000_000_000)
    sender.record("back", 42, 10_001_000_000)
    probe = receiver.probe(10_020_000_000)
    reply = sender.reply(probe, 10_023_000_000)
    receiver.accept(reply, 10_030_000_000)
    assert receiver.capture_time("front", full - 700, 10_030_000_000) == pytest.approx(
        9.997
    )
    assert receiver.capture_time("front", 199, 10_030_000_000) == pytest.approx(10.007)
    assert receiver.capture_time("back", 42, 10_030_000_000) == pytest.approx(9.998)
    assert receiver.capture_time("front", None, 10_030_000_000) is None
    receiver.invalidate("back")
    assert receiver.capture_time("back", 42, 10_030_000_000) is None
    assert receiver.probe(11_040_000_000) is not None
    receiver.accept(reply, 11_050_000_000)
    assert receiver.capture_time("front", full - 700, 16_000_000_000) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("view_count", [1, 4])
async def test_native_h264_authenticated_wss_and_reconnect(
    runtime_factory, local_tls, view_count
):
    build, _ = runtime_factory
    runtime = build(("signaling",))
    await runtime.start()
    service = runtime.services["signaling"]
    port = service._server.sockets[0].getsockname()[1]
    network = ClientNetworkSettings(
        signaling_url=f"wss://127.0.0.1:{port}",
        signaling_ca_file=local_tls[0],
        reconnect_delay_s=0.1,
    )
    camera = CameraSettings(source="synthetic", width=320, height=240, fps=20)
    views = ("front", "back", "left", "right")[:view_count]
    cameras = tuple(replace(camera, name=view) for view in views)
    vehicle_credentials = CredentialSettings("TEST_VEHICLE")
    driver_credentials = CredentialSettings("TEST_DRIVER")
    tasks = []
    try:
        try:
            check_sender_config(network, vehicle_credentials, cameras)
            check_receiver_config(network, driver_credentials)
        except ConfigError as error:
            if os.environ.get("RD_TEST_REQUIRE_GSTREAMER") == "1":
                raise
            pytest.skip(str(error))

        sender = GStreamerPublisher(
            "video",
            network,
            vehicle_credentials,
            publication_session=42,
            cameras=cameras,
        )
        receiver = GStreamerReceiver("video", network, driver_credentials)
        frames = {}
        invalidated = set()
        statuses = []
        receiver.set_status_callback(lambda status, _: statuses.append(status))
        receiver.on_invalidate(invalidated.add)

        def frame(view, pixels, source, captured_at):
            if captured_at is not None:
                frames[view] = (pixels, source, time.monotonic() - captured_at)

        receiver.on_frame(frame, include_capture_time=True)
        tasks.append(asyncio.create_task(sender.start()))
        while not service.manager.rooms.get("video"):
            await asyncio.sleep(0.01)
        assert sender.peer is None  # no camera until there is an authorized viewer
        tasks.append(asyncio.create_task(receiver.start()))

        async def wait_for_captures(expected_old=None):
            until = time.monotonic() + 18
            while time.monotonic() < until:
                for task in tasks:
                    if task.done():
                        task.result()
                if set(frames) == set(views) and all(
                    source != expected_old for _, source, _ in frames.values()
                ):
                    return
                await asyncio.sleep(0.02)
            pytest.fail(
                f"Timed out waiting for timed H.264 frames: {tuple(frames)} {statuses}"
            )

        await wait_for_captures()
        assert "receiving" in statuses
        for pixels, source, age in frames.values():
            assert (pixels.width, pixels.height, pixels.stride) == (320, 240, 960)
            assert len(pixels.data) == 240 * 960
            assert source.principal == "vehicle" and source.session == 42
            assert 0 <= age < 0.6
        if view_count == 1:
            old_source = frames["front"][1]
            frames.clear()
            await service.manager.peers[old_source.peer_id].websocket.close(
                1012, "test restart"
            )
            await wait_for_captures(old_source)
            assert old_source in invalidated
        await receiver.close()
        until = time.monotonic() + 3
        while sender.peer is not None and time.monotonic() < until:
            await asyncio.sleep(0.02)
        assert sender.peer is None
        await sender.close()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.stop()
