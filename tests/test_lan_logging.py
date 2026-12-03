import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize(
    "role,module,folder",
    [
        ("vehicle", "rd_vehicle.main", "vehicle-camera-map"),
        ("driving", "rd_driving.cli", "driving-lan"),
        ("server", "rd_server.main", "server-lan"),
    ],
)
def test_lan_entry_logs_its_destination_even_when_preflight_fails(
    role, module, folder, tmp_path
):
    configs = tmp_path / "configs"
    configs.mkdir()
    config = configs / f"{role}.lan.yaml"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "configs" / config.name, config)
    env = {k: v for k, v in os.environ.items() if not k.startswith("RD_")}
    run = subprocess.run(
        [sys.executable, "-m", module, "--config", str(config), "--check-config"],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    assert run.returncode == 2, run.stderr
    path = tmp_path / "logs" / folder / "app.log"
    record = f"role={role} level=INFO file={path}"
    assert record in run.stderr
    saved = path.read_text(encoding="utf-8")
    assert record in saved and "startup failed" in saved


@pytest.mark.parametrize("trace_enabled", [False, True])
def test_normal_gui_entry_routes_video_trace_to_file(
    legacy_python, tmp_path, local_tls, monkeypatch, trace_enabled,
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("RD_VIDEO_TRACE", "1" if trace_enabled else "0")
    token = "fixture-" + "d" * 40
    room = "fixture-private-room"
    monkeypatch.setenv("TEST_ENTRY_TOKEN", token)
    path = tmp_path / "driving.yaml"
    path.write_text(yaml.safe_dump({
        "room": room,
        "logging": {"level": "INFO", "directory": "driving"},
        "credentials": {"token_env": "TEST_ENTRY_TOKEN"},
        "network": {"signaling_ca_file": str(local_tls[0]), "quic_ca_file": str(local_tls[0])},
    }))
    legacy_python("driving", f"""
        from contextlib import contextmanager, redirect_stderr
        from io import StringIO
        from PyQt6.QtCore import QTimer
        from rd_driving import main_window
        from rd_driving.cli import main

        original = main_window.shutdown_signals
        @contextmanager
        def stop_after_start(window):
            with original(window):
                QTimer.singleShot(50, window.close)
                yield
        main_window.shutdown_signals = stop_after_start
        stderr = StringIO()
        with redirect_stderr(stderr):
            assert main({["--config", str(path), "--connect"]!r}) == 0
        assert "Driving GUI event loop responding" in stderr.getvalue()
        assert "video_paint " not in stderr.getvalue()
    """)
    saved = (tmp_path / "driving" / "app.log").read_text(encoding="utf-8")
    assert "role=driving" in saved and "Driving GUI event loop responding" in saved
    assert token not in saved and room not in saved
    assert "video_paint " not in saved
    trace_path = tmp_path / "driving" / "video-trace.log"
    if trace_enabled:
        trace = trace_path.read_text(encoding="utf-8")
        assert "video_gui " in trace and "video_paint " in trace
        assert "Driving GUI event loop responding" not in trace
    else:
        assert not trace_path.exists()


def test_normal_server_entry_logs_tls_listener(legacy_python, tmp_path, runtime_factory):
    build, tokens = runtime_factory
    build(("signaling",))
    config = tmp_path / "authenticated-server.yaml"
    legacy_python("server", f"""
        import asyncio
        from rd_server.main import main
        from rd_server.runtime import ServerRuntime

        original = ServerRuntime.run
        async def stop_after_start(self, stop):
            async def stop_once_listening():
                while "signaling" not in self._listening:
                    await asyncio.sleep(0.005)
                stop.set()
            task = asyncio.create_task(stop_once_listening())
            try:
                await original(self, stop)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        ServerRuntime.run = stop_after_start
        assert main({["--config", str(config), "--set", f"logging.directory={tmp_path / 'server'}"]!r}) == 0
    """)
    saved = (tmp_path / "server" / "app.log").read_text(encoding="utf-8")
    assert "role=server" in saved and "Signaling listener ready" in saved and "TLS=True" in saved
    assert all(secret not in saved for secret in tokens.values())


def test_normal_vehicle_entry_starts_and_reaps_both_components(legacy_python, tmp_path, local_tls, monkeypatch):
    token = "fixture-" + "v" * 40
    monkeypatch.setenv("TEST_ENTRY_TOKEN", token)
    monkeypatch.setenv("RD_VIDEO_TRACE", "1")
    path = tmp_path / "vehicle.yaml"
    path.write_text(yaml.safe_dump({
        "controller": "mock",
        "logging": {"level": "INFO", "directory": "vehicle"},
        "credentials": {"token_env": "TEST_ENTRY_TOKEN"},
        "network": {"signaling_ca_file": str(local_tls[0]), "quic_ca_file": str(local_tls[0])},
    }))
    legacy_python("vehicle", f"""
        import asyncio
        from rd_vehicle.main import cli
        from rd_vehicle.processes import VehicleProcesses

        original = VehicleProcesses.run
        async def stop_after_start(self, stop=None, *, install_signals=False):
            stop = asyncio.Event()
            async def stop_once_healthy():
                while sum(bool(child.heartbeat_at) for child in self.children) < 2:
                    await asyncio.sleep(0.01)
                stop.set()
            task = asyncio.create_task(stop_once_healthy())
            try:
                await original(self, stop, install_signals=install_signals)
                assert len(self.outcomes) == 2
                assert all(not item["forced"] and item["exitcode"] == 0 for item in self.outcomes)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        VehicleProcesses.run = stop_after_start
        assert cli({["--config", str(path)]!r}) == 0
    """)
    saved = (tmp_path / "vehicle" / "app.log").read_text(encoding="utf-8")
    assert "role=vehicle " in saved
    for component in ("control", "media"):
        assert f"Vehicle {component} event loop responding" in saved
        records = (tmp_path / "vehicle" / component / "app.log").read_text(encoding="utf-8")
        assert f"role=vehicle-{component} " in records and token not in records
    assert (tmp_path / "vehicle" / "media" / "video-trace.log").is_file()
    assert not (tmp_path / "vehicle" / "control" / "video-trace.log").exists()
