import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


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
