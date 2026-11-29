"""Keep QUIC execution independent of an authenticated native H.264 session."""

import asyncio
import os
import time

import pytest
from rd_core.async_compat import async_timeout
from rd_core.configuration import ConfigError
from rd_core.samples import ControlInput
from rd_core.settings import (
    CameraSettings,
    ClientNetworkSettings,
    CredentialSettings,
    DrivingSettings,
    MotionSettings,
    VehicleSettings,
)
from rd_driving.app.control_client import DrivingControlClient
from rd_driving.infrastructure.communication import LatestValueQueue
from rd_gst_media.session import (
    GStreamerPublisher,
    GStreamerReceiver,
    check_receiver_config,
    check_sender_config,
)
from rd_vehicle.application.control_client import VehicleControlClient
from rd_vehicle.infrastructure.controller.mock_controller import MockController


@pytest.mark.asyncio
async def test_native_h264_reconnect_preserves_quic_execution(
    runtime_factory, local_tls
):
    build, _ = runtime_factory
    server = build(("relay", "signaling"))
    await server.start()
    tasks = []
    try:
        signaling = server.services["signaling"]
        network = ClientNetworkSettings(
            signaling_url=f"wss://127.0.0.1:{signaling._server.sockets[0].getsockname()[1]}",
            signaling_ca_file=local_tls[0],
            quic_host="127.0.0.1",
            quic_port=server.services["relay"].listener._transport.get_extra_info(
                "sockname"
            )[1],
            quic_server_name="localhost",
            quic_ca_file=local_tls[0],
            reconnect_delay_s=0.1,
        )
        vehicle_settings = VehicleSettings(
            session=42,
            room="video",
            controller="mock",
            network=network,
            credentials=CredentialSettings("TEST_VEHICLE"),
            motion=MotionSettings(1.0, 1.0),
        )
        driving_settings = DrivingSettings(
            session=42,
            room="video",
            network=network,
            credentials=CredentialSettings("TEST_DRIVER"),
        )
        cameras = (CameraSettings("front", "synthetic", 320, 240, 20),)
        try:
            check_sender_config(network, vehicle_settings.credentials, cameras)
            check_receiver_config(network, driving_settings.credentials)
        except ConfigError as error:
            if os.environ.get("RD_TEST_REQUIRE_GSTREAMER") == "1":
                raise
            pytest.skip(str(error))

        sender = GStreamerPublisher(
            "video",
            network,
            vehicle_settings.credentials,
            publication_session=42,
            cameras=cameras,
        )
        receiver = GStreamerReceiver("video", network, driving_settings.credentials)
        recovered_source = None
        invalidated = set()
        receiver.on_invalidate(invalidated.add)

        def received(view, pixels, source, captured_at):
            nonlocal recovered_source
            if view == "front" and captured_at is not None:
                recovered_source = source

        receiver.on_frame(received, include_capture_time=True)
        # Hold the reconnect open long enough to verify fresh acknowledgements
        # while the publisher genuinely has no WSS connection.
        can_connect = asyncio.Event()
        can_connect.set()
        original_connect = sender.signaling.connect

        async def connect():
            await can_connect.wait()
            await original_connect()

        sender.signaling.connect = connect
        controller = MockController(vehicle_settings.motion)
        vehicle = VehicleControlClient(vehicle_settings, controller)
        samples = LatestValueQueue()
        acknowledged = set()
        driver = DrivingControlClient(
            driving_settings,
            samples,
            on_execution=lambda sample, *_: acknowledged.add(sample.throttle),
        )
        throttle = 0.0

        async def produce():
            while True:
                await samples.put(
                    ControlInput(
                        throttle, 0, 0, time.monotonic(), time.time_ns() // 1_000_000
                    )
                )
                await asyncio.sleep(0.01)

        async def until(predicate):
            async with async_timeout(15):
                while not predicate():
                    for task in tasks:
                        if task.done():
                            task.result()
                            pytest.fail(f"{task.get_name()} stopped unexpectedly")
                    await asyncio.sleep(0.01)

        tasks.extend(
            asyncio.create_task(job)
            for job in (
                sender.start(),
                receiver.start(),
                vehicle.run(),
                driver.run(),
                produce(),
            )
        )
        await until(driver.request_start_control)
        await until(lambda: driver.armed and recovered_source is not None)
        throttle = 0.25
        await until(lambda: 0.25 in acknowledged and (0.25, 0) in controller.commands)
        old_source = recovered_source
        epoch = driver.epoch
        control_connections = (driver.connection, vehicle.connection)

        can_connect.clear()
        await signaling.manager.peers[old_source.peer_id].websocket.close(
            1012, "test media disconnect"
        )
        await until(lambda: old_source in invalidated and sender.signaling.ws is None)
        throttle = 0.5
        await until(lambda: 0.5 in acknowledged and (0.5, 0) in controller.commands)
        assert sender.signaling.ws is None
        assert driver.armed and driver.epoch == vehicle.epoch == epoch
        assert (driver.connection, vehicle.connection) == control_connections

        can_connect.set()
        await until(lambda: recovered_source != old_source)
        assert recovered_source.principal == old_source.principal
        assert recovered_source.session == old_source.session
        throttle = 0.75
        await until(lambda: 0.75 in acknowledged and (0.75, 0) in controller.commands)
        assert driver.armed and driver.epoch == vehicle.epoch == epoch
        assert (driver.connection, vehicle.connection) == control_connections
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.stop()
