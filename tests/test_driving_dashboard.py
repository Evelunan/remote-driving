import pytest


def test_dashboard_driving_layout_and_menu(legacy_python):
    legacy_python(
        "driving",
        r"""
        import os
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QApplication, QFrame
        from rd_core.settings import DrivingSettings, VideoSafetySettings
        from rd_core.wire import VehicleStatus
        from rd_driving.main_window import MainWindow
        from rd_driving.ui.widgets.multi_video_widget import (
            LAYOUT_DRIVING, LAYOUT_FRONT_DOMINANT, LAYOUT_GRID,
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
        back = video.get_display("back")
        assert video._layout_mode == LAYOUT_FRONT_DOMINANT
        assert window._layout_actions[LAYOUT_FRONT_DOMINANT].isChecked()
        assert main.height() > 2 * left.height()
        assert main.height() > 2 * right.height()
        window._layout_actions[LAYOUT_DRIVING].trigger()
        app.processEvents()
        assert video._layout_mode == LAYOUT_DRIVING
        assert window._layout_actions[LAYOUT_DRIVING].isChecked()
        assert left.mapTo(video, QPoint()).x() < main.mapTo(video, QPoint()).x() < right.mapTo(video, QPoint()).x()
        assert back.mapTo(video, QPoint()).y() > main.mapTo(video, QPoint()).y()
        assert main.width() > left.width() and main.width() > right.width()
        assert left.height() == right.height()
        assert left.height() == main.height()
        assert back.mapTo(video, QPoint()).x() == main.mapTo(video, QPoint()).x()
        assert video.width() > 800
        assert window._control_panel.isVisible()
        assert window._control_panel._vehicle_card.isVisible()
        assert window._control_panel._panel.isAncestorOf(window._control_panel._vehicle_card)
        assert window._control_panel._vehicle_card.mapTo(window, QPoint()).x() > video.mapTo(window, QPoint()).x()
        assert window._control_panel._action_area.isVisible()
        assert window._details_action.isChecked()
        assert window._details_action.text() == "隐藏详细状态"
        assert not window._control_page.findChildren(QFrame, "drivingStatusBar")
        assert window._menu_bar.isVisible()
        assert [action.text() for action in window._menu_bar.actions()] == ["视图", "会话"]
        assert window._menu_bar.styleSheet().find(window._theme.bg_secondary) >= 0
        assert f"background: {window._theme.bg_secondary}" in window._menu_bar.styleSheet()
        assert not hasattr(window, "_layout_buttons")
        vehicle = window._control_panel._vehicle_card
        stats = window._control_panel._vehicle_stats
        assert stats["is_autodrive"]._label.text() == "驾驶使能"
        assert "不表示正在自主驾驶" in stats["is_autodrive"].toolTip()
        assert len({stats[key].mapTo(vehicle, QPoint()).y() for key in (
                "speed_mps", "shift_level", "steering_deg", "is_autodrive"
        )}) <= 2
        assert window._control_panel._action_area.mapTo(window, QPoint()).y() < video.mapTo(window, QPoint()).y()
        for button in (window._control_panel._action_buttons["video"],
                       window._control_panel._action_buttons["control"]):
            assert button.mapTo(window, QPoint()).x() + button.width() <= window.width()

        window._control_panel.set_vehicle_status(VehicleStatus(speed_mps=3.5))
        assert "3.5" in window._control_panel._vehicle_stats["speed_mps"]._value.text()
        window._control_panel.clear_vehicle_status("反馈已过期")
        assert "过期" in window._control_panel._vehicle_note.text()

        window._control_panel.set_connection_status("video", True, "传输中")
        assert window._control_panel.get_connection_items()["video"]._status_label.text() == "传输中"
        window._details_action.trigger()
        app.processEvents()
        assert not window._control_panel.isVisible()
        window._details_action.trigger()
        app.processEvents()
        assert window._control_panel.isVisible()

        window._layout_actions[LAYOUT_GRID].trigger()
        app.processEvents()
        assert video._layout_mode == LAYOUT_GRID
        assert window._layout_actions[LAYOUT_GRID].isChecked()
        assert abs(left.height() - main.height()) <= 1
        assert abs(right.height() - main.height()) <= 1
        assert all(not video.get_display(name).visibleRegion().isEmpty()
                   for name in ("front", "back", "left", "right"))

        window._layout_actions[LAYOUT_FRONT_DOMINANT].trigger()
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
        assert video._layout_mode == "front_dominant"
        assert window._layout_actions["front_dominant"].isChecked()
        for width, height in ((1200, 750), (1920, 1080), (1200, 750)):
            window.resize(width, height)
            for name in ("front", "back", "left", "right"):
                video.set_camera_stats(name, 60, 1920, 1080, 999)
            app.processEvents()
            assert (window.width(), window.height()) == (width, height)
            assert navbar._session_text.text() == "0"
            assert navbar._room_text.accessibleName() == room
            assert "…" in navbar._room_text.text()
            assert not window._menu_bar.visibleRegion().isEmpty()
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
                panel._vehicle_stats["speed_mps"],
            ):
                assert not item.visibleRegion().isEmpty()
            for item in (panel._gear, *panel._input_stats.values()):
                assert not item.visibleRegion().isEmpty()
            assert not panel._command_state.visibleRegion().isEmpty()
            assert not panel._command_delay.visibleRegion().isEmpty()
            window._details_action.trigger()
            app.processEvents()
            assert not panel.isVisible()
            window._details_action.trigger()
            app.processEvents()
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
            control = window._control_panel.get_connection_items()["control"]
            assert control._status_label.text() == text
            assert control.is_online() == (tone == "active")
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
            assert control.is_online() and channel.is_online()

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
        window._logout_action.trigger()
        assert worker.stop_requested
        assert control._status_label.text() == "正在退出会话"
        signal.emit("active", STATUS_TEXT["active"])
        assert control._status_label.text() == "正在退出会话"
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
            "front": (24, 83, 4), "left": (18, 154, 9),
            "right": (16, None, None), "back": (12, 227, 12),
        }
        with patch("time.monotonic", return_value=now):
            for view, (_, latency, uncertainty) in measurements.items():
                captured_at = now - latency / 1000 if latency is not None else None
                window.fb.put(
                    view, frame, received_at=now, captured_at=captured_at,
                    capture_uncertainty_s=(
                        uncertainty / 1000 if uncertainty is not None else None
                    ),
                )
            app.processEvents()
            app.processEvents()
            for view, (fps, _, _) in measurements.items():
                displays[view]._fps = fps
            window._update_camera_info()
            assert text("front") == "320×180\u200324\u200383±4ms"
            assert text("left") == "320×180\u200318\u2003154±9ms"
            assert text("right") == "320×180\u200316FPS\u2003--ms"
            assert text("back") == "320×180\u200312\u2003227±12ms"

            previous = now - window.settings.video.stale_frame_ms / 1000 - 1
            window.fb.put("front", frame, received_at=previous)
            video.check_expiry()
            assert text("front") == unavailable
            assert text("left") == "320×180\u200318\u2003154±9ms"
            video.show_message_all("等待视频流...")
            assert all(text(view) == unavailable for view in displays)

        window.close()
        app.processEvents()
        """,
    )
