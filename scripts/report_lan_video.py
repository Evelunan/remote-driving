"""Join LAN video trace batches and summarize fixed one-minute windows."""

import argparse
import json
import math
import re
from collections import defaultdict
from pathlib import Path

VIEWS = ("front", "back", "left", "right")
MINUTE_US = 60_000_000
TRACE = re.compile(r"\b(video_tx|video_rx|video_paint|video_gui|video_loop|video_camera) (?=\{)")
EVENTS = (
    "pli_calls", "input_full", "input_age", "input_drop", "input_worker_drop",
    "keyframe_decode_failed", "decoder_recoveries", "obsolete_output", "pending_overwrite",
    "track_overwrite",
)


def load_logs(paths):
    records = defaultdict(list)
    skipped = 0
    seen = set()
    for path in paths:
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                marker = TRACE.search(line)
                if marker is None:
                    continue
                try:
                    row = json.loads(line[marker.end():])
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                kind = marker[1]
                identity = (
                    kind, row.get("view"), row.get("generation"), row.get("ssrc"),
                    row.get("base_us", row.get("read_at_s")), row.get("end_us"),
                )
                if identity not in seen:
                    seen.add(identity)
                    records[kind].append(row)
    return records, skipped


def percentiles_us(values):
    samples = sorted(v for v in values if v is not None)
    return {
        f"p{p}": round(samples[math.ceil(len(samples) * p / 100) - 1] / 1000, 3)
        if samples else None
        for p in (50, 95, 99)
    }


def window_coverage(rows, start, end):
    covered = 0
    cursor = start
    for row in sorted(rows, key=lambda row: row["base_us"]):
        left = max(cursor, row["base_us"])
        right = min(end, row["end_us"])
        if right > left:
            covered += right - left
            cursor = right
    return round(covered / 1e6, 6)


def sent_frames(rows):
    frames = {}
    for row in rows:
        for sample in row["samples"]:
            frame = dict(zip(row["columns"], sample))
            key = row["generation"], row["ssrc"], frame["rtp"]
            frames[key] = frame
    return frames


def window_summary(start, rx_rows, paint_rows, tx, assembled, decoded, consumed, painted):
    end = start + MINUTE_US
    receiving = [row for row in rx_rows if row["base_us"] < end and row["end_us"] > start]
    ended = [row for row in receiving if start <= row["end_us"] < end]
    stage_samples = defaultdict(list)
    counts = {}
    matches = set()
    assemble_index = dict(assembled)
    decode_index = dict(decoded)
    consume_index = dict(consumed)
    for name, frames, stamp in (
        ("assembled", assembled, 3), ("decoded", decoded, 4), ("consumed", consumed, 5),
    ):
        current = [(key, sample) for key, sample in frames if start <= sample[stamp] < end]
        counts[name] = len(current)
        for key, sample in current:
            if name == "assembled":
                if sample[2] is not None:
                    stage_samples["rtp_assembly"].append(sample[3] - sample[2])
                if key in tx and key[1] is not None:
                    matches.add(key)
                    sent = tx[key]
                    stage_samples["read_to_send"].append(sent["sent_us"] - sent["read_us"])
                    stage_samples["encoder_wait"].append(sent["start_us"] - sent["queued_us"])
                    stage_samples["encode"].append(sent["end_us"] - sent["start_us"])
            elif name == "decoded" and sample[2] is not None:
                stage_samples["decode_input_wait"].append(sample[3] - sample[2])
                stage_samples["decode"].append(sample[4] - sample[3])
            elif name == "consumed":
                stage_samples["track_wait"].append(sample[3] - sample[2])
                stage_samples["bgr_conversion"].append(sample[4] - sample[3])
                stage_samples["publish_callback"].append(sample[5] - sample[4])
                if sample[6] is not None:
                    stage_samples["clock_probe_error"].append(sample[7])
                if key[1] is not None and key in decode_index:
                    stage_samples["decode_to_track"].append(sample[2] - decode_index[key][4])
                assembly = assemble_index.get(key)
                sent = tx.get(key)
                if key[1] is not None and assembly and sent and sample[6] is not None and assembly[2] is not None:
                    captured_locally = sample[5] - sample[6]
                    stage_samples["estimated_network"].append(
                        assembly[2] - captured_locally - (sent["sent_us"] - sent["read_us"])
                    )

    paint = [(key, sample) for key, sample in painted if start <= sample[3] < end]
    paint_stamps = sorted(sample[3] for _, sample in paint)
    bounds = [start, *paint_stamps, end]
    ages = [sample[5] for _, sample in paint if sample[5] is not None]
    joined_paint = 0
    for key, sample in paint:
        stage_samples["qt_paint"].append(sample[4])
        rx = consume_index.get(key)
        if rx is None or key[1] is None:
            continue
        stage_samples["publish_to_paint"].append(sample[3] - rx[5])
        if key in assemble_index and key in tx:
            joined_paint += 1
    return {
        "start_us": start, "end_us": end,
        "paint_trace_coverage_s": window_coverage(paint_rows, start, end),
        "modes": sorted({row["mode"] for row in receiving}),
        "rtp_packets": sum(row.get("rtp_packets", 0) for row in ended),
        **counts,
        "painted": len(paint),
        "fps": {name: round(n / 60, 3) for name, n in (*counts.items(), ("painted", len(paint)))},
        "clock_unknown": len(paint) - len(ages),
        "clock_known": len(ages),
        "capture_age_ms": percentiles_us(ages),
        "max_picture_gap_ms": round(max(b - a for a, b in zip(bounds, bounds[1:])) / 1000, 3),
        "matched_tx_rx": len(matches),
        "matched_tx_rx_paint": joined_paint,
        "queues": {
            name: {
                "peak": max((row[name][1] for row in receiving), default=None),
                "max_sampled_oldest_ms": max((row[name][2] / 1000 for row in receiving), default=None),
            }
            for name in ("input", "pending", "notifications", "track")
        },
        "events": {name: sum(row.get(name, 0) for row in ended) for name in EVENTS},
        "recovery_events": [
            event for row in receiving for event in row.get("recovery_events", [])
            if start <= event[-1] < end
        ],
        "stages_ms": {name: percentiles_us(samples) for name, samples in stage_samples.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vehicle", type=Path, nargs="+", required=True)
    parser.add_argument("--driving", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--start-us", type=int)
    parser.add_argument("--skip-seconds", type=int, default=0)
    args = parser.parse_args()
    if args.minutes < 1 or args.skip_seconds < 0:
        parser.error("expected positive --minutes and nonnegative --skip-seconds")
    records, skipped = load_logs([*args.vehicle, *args.driving])
    start = args.start_us
    if start is None:
        if not records["video_paint"]:
            parser.error("no video_paint samples; check RD_VIDEO_TRACE and the driving log")
        start = min(row["base_us"] for row in records["video_paint"])
    start += args.skip_seconds * 1_000_000
    end = start + args.minutes * MINUTE_US
    report = {
        "start_us": start, "end_us": end, "malformed_trace_rows": skipped,
        "resources": [
            {"kind": tag, **row} for tag in ("video_gui", "video_loop") for row in records[tag]
            if row["base_us"] < end and row["end_us"] > start
        ],
        "vehicle": {},
        "views": {},
    }
    for view in VIEWS:
        rx = [row for row in records["video_rx"] if row["view"] == view]
        ui = [row for row in records["video_paint"] if row["view"] == view]
        sender_rows = [row for row in records["video_tx"] if row["view"] == view]
        tx = sent_frames(sender_rows)
        camera_rows = [row for row in records["video_camera"] if row["view"] == view]
        report["vehicle"][view] = {
            "send_frames": sum(row["frames"] for row in sender_rows),
            "send_packets": sum(row["packets"] for row in sender_rows),
            "camera_reads": sum(row["reads"] for row in camera_rows),
            "driver_pts_missing": sum(row["driver_pts_missing"] for row in camera_rows),
            "driver_pts_resets": max((row["driver_pts_resets"] for row in camera_rows), default=0),
        }
        stages = [
            [((row["generation"], *sample[:2]), sample) for row in rx for sample in row[stage]]
            for stage in ("assembled", "decoded", "consumed")
        ]
        painted = [(tuple(sample[:3]), sample) for row in ui for sample in row["samples"]]
        report["views"][view] = [
            window_summary(window, rx, ui, tx, *stages, painted)
            for window in range(start, end, MINUTE_US)
        ]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()
