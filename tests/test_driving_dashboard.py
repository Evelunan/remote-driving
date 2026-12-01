import pytest


def test_dashboard_can_switch_to_equal_camera_layout(legacy_python):
    legacy_python(
        "driving",
        r"""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from rd_core.settings import DrivingSettings, VideoSafetySettings
        from rd_driving.main_window import MainWindow
        from rd_driving.ui.widgets.multi_video_widget import (
            LAYOUT_FRONT_DOMINANT, LAYOUT_GRID,
        )

        app = QApplication([])
        window = MainWindow(settings=DrivingSettings(
            video=VideoSafetySettings(primary_view="front")
        ))
        window._setup_control_page()
        window._stacked_widget.setCurrentWidget(window._control_page)
        window.resize(1200, 750)
        window.show()
        app.processEvents()
        video = window._multi_video_widget
        left, right = video.get_display("left"), video.get_display("right")
        main = video.get_display("front")
        original_side_height = left.height()
        assert video._layout_mode == LAYOUT_FRONT_DOMINANT
        assert window._layout_buttons[LAYOUT_FRONT_DOMINANT].isChecked()

        window._layout_buttons[LAYOUT_GRID].click()
        app.processEvents()
        assert video._layout_mode == LAYOUT_GRID
        assert window._layout_buttons[LAYOUT_GRID].isChecked()
        assert not window._layout_buttons[LAYOUT_FRONT_DOMINANT].isChecked()
        assert left.height() > original_side_height
        assert abs(left.height() - main.height()) <= 1
        assert abs(right.height() - main.height()) <= 1
        assert all(not video.get_display(name).visibleRegion().isEmpty()
                   for name in ("front", "back", "left", "right"))

        window._layout_buttons[LAYOUT_FRONT_DOMINANT].click()
        app.processEvents()
        assert video._layout_mode == LAYOUT_FRONT_DOMINANT
        assert left.height() < main.height()
        window.close()
        app.processEvents()
        """,
    )


@pytest.mark.parametrize("theme", ["modern_glass", "dark_tech"])
def test_dashboard_fits_four_cameras_and_key_metrics(legacy_python, theme):
    legacy_python(
        "driving",
        f"""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QApplication, QLabel
        from rd_core.settings import DrivingSettings, UISettings, VideoSafetySettings
        from rd_driving.main_window import MainWindow

        app = QApplication([])
        room = "vehicle-room-" * 9
        settings = DrivingSettings(
            room=room,
            session=0,
            ui=UISettings(theme={theme!r}),
            video=VideoSafetySettings(primary_view="right"),
        )
        window = MainWindow(settings=settings)
        window._session_id, window._room = settings.session, settings.room
        window._setup_control_page()
        window._stacked_widget.setCurrentWidget(window._control_page)
        window.show()
        navbar = window._navbar
        panel = window._control_panel
        video = window._multi_video_widget
        for width, height in ((1200, 750), (1920, 1080), (1200, 750)):
            window.resize(width, height)
            for name in ("front", "back", "left", "right"):
                video.set_camera_stats(name, 60, 1920, 1080, 999)
            app.processEvents()
            assert (window.width(), window.height()) == (width, height)
            assert navbar._session_text.text() == "0"
            assert navbar._room_text.accessibleName() == room
            assert "…" in navbar._room_text.text()
            assert not navbar._actions["退出会话"].visibleRegion().isEmpty()
            main = video.get_display("right")
            auxiliaries = [video.get_display(name) for name in ("left", "back", "front")]
            assert all(main.height() > 2 * display.height() for display in auxiliaries)
            assert [display.mapTo(video, QPoint()).x() for display in auxiliaries] == sorted(
                display.mapTo(video, QPoint()).x() for display in auxiliaries
            )
            assert all(not display.visibleRegion().isEmpty() for display in [main, *auxiliaries])
            for name in ("front", "back", "left", "right"):
                tile = video.get_display(name).parentWidget()
                label = tile.findChild(QLabel, "cameraMetrics")
                title = tile.findChild(QLabel, "cameraTitle")
                assert label is not None and tile.rect().contains(label.geometry())
                assert not label.visibleRegion().isEmpty()
                assert title.geometry().right() < label.geometry().left()
                assert title.geometry().center().y() == label.geometry().center().y()
                assert label.width() >= label.fontMetrics().horizontalAdvance(label.text())
                assert label.text() == "1920×1080\u200360\u2003999ms"
                assert "60 FPS" in label.toolTip()
                assert "60 FPS" in label.accessibleDescription()
            for item in (
                panel._action_buttons["video"], panel._action_buttons["control"],
                panel._gear, *panel._input_stats.values(),
                panel._vehicle_stats["speed_mps"], panel._confirmation_state,
            ):
                assert not item.visibleRegion().isEmpty()
        window.close()
        app.processEvents()
        """,
    )


def test_dashboard_control_status_tracks_worker_and_clears_on_logout(legacy_python):
    legacy_python(
        "driving",
        """
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import time
        from unittest.mock import patch
        from PyQt6.QtWidgets import QApplication
        from rd_core.video_safety import VideoSource
        from rd_driving.infrastructure.workers.control_system_thread import STATUS_TEXT
        from rd_driving.main_window import MainWindow

        class Worker:
            running = True
            stop_requested = False
            control_cancelled = False

            def isRunning(self):
                return self.running

            def request_stop(self):
                self.stop_requested = True

            def request_stop_control(self):
                self.control_cancelled = True
                return True

        app = QApplication([])
        with patch.object(MainWindow, "_start_services"):
            window = MainWindow(session_id="42", room="test-room")
        assert window.get_session_id() == 42
        window._setup_signals()
        window._services_running = True
        worker = window._control_thread = Worker()
        navbar = window._navbar
        channel = window._control_panel.get_connection_items()["quic"]
        signal = window._bridge.control_status_changed
        window._bridge.quic_status_changed.emit(True, STATUS_TEXT["registered"])
        for state, tone in (
            ("idle", "waiting"),
            ("waiting_input", "waiting"),
            ("waiting_neutral", "waiting"),
            ("waiting_control_window", "waiting"),
            ("waiting_channel", "waiting"),
            ("waiting_vehicle", "waiting"),
            ("active", "active"),
            ("paused", "blocked"),
            ("active", "active"),
        ):
            text = STATUS_TEXT[state]
            signal.emit(state, text)
            if state == "active":
                window._bridge.control_target_changed.emit("vehicle-42")
            if state == "paused":
                assert navbar._target_text.accessibleName() == "--"
            elif state == "active":
                assert navbar._target_text.accessibleName() == "vehicle-42"
                button = window._control_panel._action_buttons["control"]
                assert button.isEnabled() and button.text() == "停止控制"
            assert navbar._control_status.text() == text
            assert navbar._control_tone == tone
            assert (window._theme.success in navbar._control_field.styleSheet()) == (tone == "active")
            assert channel.is_online()
            assert channel._status_label.text() == STATUS_TEXT["registered"]

        window._bridge.control_target_changed.emit("vehicle-42")
        video = window._control_panel.get_connection_items()["video"]
        now = time.monotonic()
        window.video_gate.observe(
            1, now, VideoSource("vehicle-42", 42, "peer-recover"), captured_at=now
        )
        window._update_primary_video_status()
        assert video._status_label.text() == "传输中"
        assert video.is_online()
        window.video_gate.observe(
            1, now, VideoSource("another", 42, "peer-other"), captured_at=now
        )
        window._update_primary_video_status()
        assert video._status_label.text() == "画面与控制目标不符"
        assert not video.is_online()
        window.video_gate.observe(
            1, now, VideoSource("vehicle-42", 42, "peer-unknown")
        )
        window._update_primary_video_status()
        assert video._status_label.text() == "主画面延迟未知或过高"
        assert not video.is_online()
        window.video_gate.recovery_s = 0
        for source, expected in [
            (VideoSource("vehicle-42", 7, "peer-a"), "画面与控制目标不符"),
            (VideoSource("another", 42, "peer-b"), "画面与控制目标不符"),
            (VideoSource("vehicle-42", 42, "peer-c"), "传输中"),
        ]:
            now = time.monotonic()
            window.video_gate.observe(1, now, source, captured_at=now)
            window._update_primary_video_status()
            assert video._status_label.text() == expected
            assert navbar._control_tone == "active" and channel.is_online()

        signal.emit("retrying", STATUS_TEXT["retrying"])
        window._bridge.quic_status_changed.emit(False, STATUS_TEXT["disconnected"])
        control_button = window._control_panel._action_buttons["control"]
        assert control_button.text() == "停止控制" and control_button.isEnabled()
        control_button.click()
        assert worker.control_cancelled
        signal.emit("idle", STATUS_TEXT["idle"])
        assert control_button.text() == "开始控制" and control_button.isEnabled()

        login = window._login_page
        login._room_input.setText("saved-room")
        login._show_error("旧提示")
        navbar._actions["退出会话"].click()
        assert worker.stop_requested
        assert navbar._control_status.text() == "正在退出会话"
        signal.emit("active", STATUS_TEXT["active"])
        assert navbar._control_status.text() == "正在退出会话"
        worker.running = False
        window._finish_shutdown()
        assert window._stacked_widget.currentWidget() is login
        assert login._room_input.text() == "saved-room"
        assert not login._status_label.text()
        window.close()
        app.processEvents()
        """,
    )


def test_dashboard_camera_stats_follow_each_painted_view_and_clear_on_loss(legacy_python):
    legacy_python(
        "driving",
        """
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        import time
        from unittest.mock import patch
        import numpy as np
        from PyQt6.QtWidgets import QApplication, QLabel
        from rd_driving.main_window import MainWindow

        app = QApplication([])
        window = MainWindow()
        window._session_id, window._room = 42, "test-room"
        window._setup_control_page()
        window._services_running = True
        window._stacked_widget.setCurrentWidget(window._control_page)
        window.show()
        app.processEvents()

        video = window._multi_video_widget
        displays = {view: video.get_display(view) for view in window.fb.positions}
        metrics = {
            view: display.parentWidget().findChild(QLabel, "cameraMetrics")
            for view, display in displays.items()
        }
        assert all(label is not None and not label.visibleRegion().isEmpty()
                   for label in metrics.values())

        def text(view):
            return metrics[view].text()

        unavailable = "--×--\u2003--FPS\u2003--ms"
        window._update_camera_info()
        assert all(text(view) == unavailable for view in displays)

        frame = np.zeros((180, 320, 3), dtype=np.uint8)
        now = time.monotonic()
        measurements = {
            "front": (24, 83), "left": (18, 154), "right": (16, None), "back": (12, 227),
        }
        with patch("time.monotonic", return_value=now):
            for view, (_, latency) in measurements.items():
                captured_at = now - latency / 1000 if latency is not None else None
                window.fb.put(view, frame, received_at=now, captured_at=captured_at)
            app.processEvents()
            app.processEvents()
            for view, (fps, _) in measurements.items():
                displays[view]._fps = fps
            window._update_camera_info()
            assert text("front") == "320×180\u200324FPS\u200383ms"
            assert text("left") == "320×180\u200318FPS\u2003154ms"
            assert text("right") == "320×180\u200316FPS\u2003--ms"
            assert text("back") == "320×180\u200312FPS\u2003227ms"

            previous = now - window.settings.video.stale_frame_ms / 1000 - 1
            window.fb.put("front", frame, received_at=previous)
            video.check_expiry()
            assert text("front") == unavailable
            assert text("left") == "320×180\u200318FPS\u2003154ms"
            video.show_message_all("等待视频流...")
            assert all(text(view) == unavailable for view in displays)

        window.close()
        app.processEvents()
        """,
    )
