import asyncio
import os
import sys
import textwrap

import pytest
from rd_core.async_compat import async_timeout
from rd_core.configuration import ConfigError
from rd_core.settings import CameraSettings, ClientNetworkSettings, CredentialSettings


def test_gstreamer_driving_entrypoint_paints_rgb_and_scopes_invalidation(legacy_python):
    legacy_python(
        "driving",
        r"""
        import asyncio
        import os
        import sys
        import time
        from types import ModuleType, SimpleNamespace

        os.environ["QT_QPA_PLATFORM"] = "offscreen"

        import numpy as np
        from PyQt6.QtWidgets import QApplication
        from rd_core.settings import DrivingSettings
        from rd_core.video_safety import VideoSource
        from rd_driving.cli import parse_args
        from rd_driving.main_window import MainWindow

        package = ModuleType("rd_gst_media")
        package.__path__ = []
        session = ModuleType("rd_gst_media.session")
        sys.modules[package.__name__] = package
        sys.modules[session.__name__] = session

        source = VideoSource("test-vehicle", 42, "publisher")
        frame = SimpleNamespace(width=8, height=6, stride=24, data=bytes((210, 22, 7)) * 48)

        class Receiver:
            def __init__(self, room, network, credentials, *, video_policy, latency_ms):
                assert room == "exercise" and latency_ms == 20

            def set_status_callback(self, callback):
                self.status = callback

            def on_frame(self, callback, *, include_capture_time):
                assert include_capture_time
                self.frame = callback

            def on_invalidate(self, callback):
                self.invalidate = callback

            def on_track_invalidate(self, callback):
                self.invalidate_track = callback

            async def start(self):
                self.status("joined", "ready")
                self.status("connected", "ready")
                captured = time.monotonic() - 0.02
                self.frame("front", frame, source, captured)
                self.frame("back", frame, source, captured)
                await asyncio.Future()

            async def close(self):
                self.closed = True

        session.GStreamerReceiver = Receiver

        class Window(MainWindow):
            def _start_session_worker(self):
                # Keep the ordinary UI wiring and prevent an unrelated network session.
                self._quic_online = True

        def until(predicate):
            deadline = time.monotonic() + 3
            while not predicate():
                assert time.monotonic() < deadline
                app.processEvents()
                time.sleep(0.001)

        app = QApplication([])
        settings = parse_args(
            ["--set", "media_backend=gstreamer", "--set", "gstreamer_latency_ms=20"]
        ).loaded.value
        assert DrivingSettings().media_backend == "aiortc"
        window = Window(42, "exercise", settings=settings)
        window.show()
        window._toggle_video()
        worker = window._receiver_thread
        receiver = worker._receiver
        try:
            assert "aiortc" not in sys.modules and "av" not in sys.modules
            front = window._multi_video_widget.get_display("front")
            until(lambda: front.get_latency_ms() is not None)
            before = window.fb.get("front")
            assert before.source == source and before.captured_at is not None
            assert before.pixel_format == "rgb24"
            assert not before.frame.flags.writeable
            assert np.shares_memory(before.frame, np.frombuffer(frame.data, np.uint8))
            pixel = front.grab().toImage().pixelColor(front.rect().center())
            assert pixel.getRgb()[:3] == (210, 22, 7), pixel.getRgb()

            receiver.invalidate_track("back", source)
            assert window.fb.get("back").frame is None
            assert window.fb.get("front") is before
            receiver.invalidate_track("front", VideoSource("test-vehicle", 42, "old"))
            assert window.fb.get("front") is before
            receiver.invalidate_track("front", source)
            until(lambda: front.get_latency_ms() is None)
            receiver.frame("front", frame, source, None)
            until(lambda: front.get_resolution() == (8, 6))
            assert front.get_latency_ms() is None
            assert window._quic_online
        finally:
            window._toggle_video()
            until(lambda: window._receiver_thread is None)
            assert receiver.closed
            receiver.frame("front", frame, source, time.monotonic())
            assert window.fb.get("front").frame is None
            assert window._quic_online
            window.close()
            until(lambda: window._closing_ready)
        """,
    )


@pytest.mark.asyncio
async def test_gstreamer_wss_reaches_qt_paint(runtime_factory, local_tls, tmp_path):
    from rd_gst_media.gst import load_gst
    from rd_gst_media.receiver import check_receiver_runtime
    from rd_gst_media.session import GStreamerPublisher

    try:
        gst = load_gst()
        check_receiver_runtime(gst)
        if gst.Gst.ElementFactory.find("vaapih264enc") is None:
            raise ConfigError("VA-API H.264 encoder is unavailable")
    except ConfigError as exc:
        if os.environ.get("RD_TEST_REQUIRE_GSTREAMER") == "1":
            pytest.fail(str(exc))
        pytest.skip(str(exc))

    build, _ = runtime_factory
    runtime = build(("signaling",))
    await runtime.start()
    publisher = None
    publisher_task = None
    desktop = None
    painted = tmp_path / "front-painted"
    try:
        port = runtime.services["signaling"]._server.sockets[0].getsockname()[1]
        network = ClientNetworkSettings(
            signaling_url=f"wss://127.0.0.1:{port}",
            signaling_ca_file=local_tls[0],
            reconnect_delay_s=0.05,
        )
        publisher = GStreamerPublisher(
            "video",
            network,
            CredentialSettings("TEST_VEHICLE"),
            publication_session=42,
            cameras=(CameraSettings(source="synthetic", width=320, height=240),),
        )
        publisher_task = asyncio.create_task(publisher.start())
        # Match the application deployment: the Qt receiver and the capture
        # pipeline run in different processes.
        desktop = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            textwrap.dedent(
                r"""
                import sys
                import time
                from pathlib import Path

                from PyQt6.QtWidgets import QApplication
                from rd_core.settings import ClientNetworkSettings, CredentialSettings, DrivingSettings
                from rd_core.video_safety import VideoSource
                from rd_driving.main_window import MainWindow

                class Window(MainWindow):
                    def _start_session_worker(self):
                        # This loopback only needs the real media transport and Qt worker.
                        pass

                def until(predicate):
                    deadline = time.monotonic() + 10
                    while not predicate():
                        assert time.monotonic() < deadline
                        app.processEvents()
                        time.sleep(0.01)

                url, ca, marker = sys.argv[1:]
                app = QApplication([])
                window = Window(
                    42,
                    "video",
                    settings=DrivingSettings(
                        session=42,
                        room="video",
                        network=ClientNetworkSettings(
                            signaling_url=url,
                            signaling_ca_file=Path(ca),
                            reconnect_delay_s=0.05,
                        ),
                        credentials=CredentialSettings("TEST_DRIVER"),
                        media_backend="gstreamer",
                    ),
                )
                window.show()
                try:
                    window._toggle_video()
                    display = window._multi_video_widget.get_display("front")
                    until(lambda: display.get_latency_ms() is not None)
                    latest = window.fb.get("front")
                    assert latest is not None and latest.pixel_format == "rgb24"
                    assert isinstance(latest.source, VideoSource)
                    assert latest.source.principal == "vehicle" and latest.source.session == 42
                    assert latest.captured_at is not None and latest.captured_at <= latest.received_at
                    assert window._webrtc_connected and display.get_resolution() == (320, 240)
                    until(lambda: window.video_gate.snapshot().ready)
                    assert "aiortc" not in sys.modules and "av" not in sys.modules
                    Path(marker).touch()
                    until(lambda: window.fb.get("front").frame is None)
                    assert not window.video_gate.snapshot().ready
                finally:
                    window.close()
                    until(lambda: window._closing_ready)
                    app.processEvents()
                """,
            ),
            network.signaling_url,
            str(local_tls[0]),
            str(painted),
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        async with async_timeout(15):
            while not painted.exists():
                if desktop.returncode is not None:
                    output, _ = await desktop.communicate()
                    pytest.fail(output.decode(errors="replace"))
                if publisher_task.done():
                    publisher_task.result()
                    pytest.fail("GStreamer publisher exited early")
                await asyncio.sleep(0.02)
        await publisher.close()
        output, _ = await asyncio.wait_for(desktop.communicate(), 12)
        assert desktop.returncode == 0, output.decode(errors="replace")
    finally:
        if desktop is not None and desktop.returncode is None:
            desktop.kill()
            await desktop.wait()
        if publisher is not None:
            await publisher.close()
        if publisher_task is not None:
            await asyncio.gather(publisher_task, return_exceptions=True)
        await runtime.stop()
