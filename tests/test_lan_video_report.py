import json
import subprocess
import sys
from pathlib import Path


def test_report_joins_frame_and_counts_window_edges_and_missing_anchors(tmp_path):
    sender = tmp_path / "sender.log"
    receiver = tmp_path / "receiver.log"
    output = tmp_path / "report.json"

    def row(kind, **fields):
        return f"2026-01-01 00:00:00 INFO fixture: {kind} {json.dumps(fields)}\n"

    sender.write_text(row("video_tx", view="front", generation="g", ssrc=7, base_us=900_000,
                          elapsed_us=1_000_000, packets=2, frames=2,
                          columns=["rtp", "read_us", "queued_us", "start_us", "end_us", "sent_us"],
                          samples=[[1, 100, 150, 200, 250, 300], [2, 400, 450, 500, 550, 600]]))
    receiver.write_text(
        row("video_rx", view="front", generation="g", base_us=0, end_us=1_000_000,
            mode="bounded", rtp_packets=2, assembled=[[7, 1, 399_000, 400_000]],
            decoded=[[7, 1, 401_000, 402_000, 403_000]],
            consumed=[[7, 1, 404_000, 405_000, 406_000, 407_000, 10_000, 500]],
            input=[0, 4, 0], pending=[0, 1, 0], notifications=[0, 1, 0], track=[0, 1, 0])
        + row("video_paint", view="front", base_us=0, end_us=60_000_000,
              samples=[["g", 7, 1, 410_000, 500, 13_000], ["g", 7, 2, 1_000_000, 500, None]])
        + row("video_paint", view="front", base_us=60_000_000, end_us=120_000_000, samples=[])
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "report_lan_video.py"
    subprocess.run([
        sys.executable, str(script), "--vehicle", str(sender), "--driving", str(receiver),
        "--output", str(output), "--minutes", "2", "--start-us", "0",
    ], check=True, timeout=10)
    report = json.loads(output.read_text())
    front, empty = report["views"]["front"]
    assert front["painted"] == 2 and front["clock_unknown"] == 1
    assert front["capture_age_ms"]["p99"] == 13
    assert front["max_picture_gap_ms"] == 59_000
    assert front["matched_tx_rx"] == front["matched_tx_rx_paint"] == 1
    assert front["stages_ms"]["estimated_network"]["p99"] == 1.8
    assert front["queues"]["input"]["peak"] == 4
    assert empty["capture_age_ms"]["p99"] is None
    assert empty["paint_trace_coverage_s"] == 60 and empty["max_picture_gap_ms"] == 60_000
    assert report["views"]["back"][0]["paint_trace_coverage_s"] == 0
