"""Compare native H.264 and current VP8 on one host with WSS and Qt offscreen.

With --config, this opens its configured cameras after the viewer joins.
Each run owns its devices and uses a private signaling room on loopback.
"""

import argparse
import asyncio
import importlib.metadata
import json
import math
import os
import platform
import secrets
import ssl
import tempfile
import threading
import time
from concurrent.futures import Future
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

from media_probe import VIEWS, distribution, rates
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication
from rd_core.auth import AuthProvider
from rd_core.configuration import ConfigError, load_config
from rd_core.settings import (
    AuthSettings,
    CameraSettings,
    ClientNetworkSettings,
    CredentialSettings,
    PrincipalSettings,
    SignalingSettings,
    VehicleSettings,
)
from rd_driving.infrastructure.video.frame_buffer import FrameBuffer
from rd_driving.ui.widgets.multi_video_widget import MultiVideoWidget
from rd_server.signaling.server import SignalingServer
from simulate_control import temporary_tls

ROOM = "h264-benchmark"
SESSION = 42
VEHICLE_TOKEN = "RD_H264_BENCH_VEHICLE_TOKEN"
DRIVING_TOKEN = "RD_H264_BENCH_DRIVING_TOKEN"


class Measurements:
    def __init__(self, views):
        self.lock = threading.Lock()
        self.started = 0.0
        self.window = None
        self.window_end = None
        self.first_paint = {}
        self.dimensions = {view: set() for view in views}
        self.deliveries = {view: [] for view in views}
        self.paints = {view: [] for view in views}

    def record(self, view, captured_at, *, painted=False, dimensions=None):
        now = time.monotonic()
        with self.lock:
            if painted and self.started:
                self.first_paint.setdefault(view, now)
            if (
                self.window is not None
                and self.window <= now
                and (self.window_end is None or now < self.window_end)
            ):
                if dimensions is not None:
                    self.dimensions[view].add(dimensions)
                target = self.paints if painted else self.deliveries
                age_ms = (
                    (now - captured_at) * 1000
                    if captured_at is not None and 0 <= captured_at <= now
                    else None
                )
                target[view].append((now, age_ms))

    def ready(self):
        with self.lock:
            return self.first_paint.keys() == self.paints.keys()

    def summarize(self, end):
        def view_rates(samples):
            return rates([now for now, _ in samples], self.window, end)

        def view_ages(samples):
            return distribution(
                [age for now, age in samples if now < end and age is not None]
            )

        result = {}
        with self.lock:
            for view, paint_samples in self.paints.items():
                paint_times = [self.window]
                paint_times.extend(now for now, _ in paint_samples if now < end)
                paint_times.append(end)
                gaps = [
                    (next_paint - previous) * 1000
                    for previous, next_paint in pairwise(paint_times)
                ]
                result[view] = {
                    "first_paint_ms": (self.first_paint[view] - self.started) * 1000,
                    "dimensions": sorted(self.dimensions[view]),
                    "delivered": view_rates(self.deliveries[view]),
                    "painted": view_rates(paint_samples),
                    "delivery_capture_age_ms": view_ages(self.deliveries[view]),
                    "paint_capture_age_ms": view_ages(paint_samples),
                    "paint_gaps_ms": distribution(gaps),
                    "paint_gaps_over_500ms": sum(gap > 500 for gap in gaps),
                }
        return result


def observe_paints(widget, measurements):
    for view in measurements.paints:
        display = widget._displays[view]
        original = display.update_frame

        def update(
            frame,
            frame_id,
            *,
            on_presented=None,
            captured_at=None,
            pixel_format="bgr24",
            view=view,
            original=original,
        ):
            def painted():
                measurements.record(view, captured_at, painted=True)
                if on_presented is not None:
                    on_presented()

            return original(
                frame,
                frame_id,
                on_presented=painted,
                captured_at=captured_at,
                pixel_format=pixel_format,
            )

        display.update_frame = update


async def outbound_rtp(backend, publisher, receiver):
    """Measure each RTP SSRC using the actual sender-side octet counter."""
    streams = {}
    if backend == "h264":
        peer = publisher.peer
        if peer is None or peer.media is None:
            return streams
        for track in peer.media.tracks:
            payloader_stats = track.payloader.get_property("stats")
            ssrc = payloader_stats.get_value("ssrc")
            stats = await peer.stats(track.sink_pad)
            for index in range(stats.n_fields()):
                row = stats.get_value(stats.nth_field_name(index))
                if (
                    row.get_name() == "outbound-rtp"
                    and row.get_value("ssrc") == ssrc
                    and row.has_field("bytes-sent")
                ):
                    streams[track.camera.name] = (
                        ssrc,
                        row.get_value("bytes-sent"),
                        row.get_value("timestamp") / 1000,
                    )
                    break
    else:
        # The production VP8 streamer owns its peer. Its RTCP sender reports
        # arrive at the receiver with the actual sender octets and report time.
        for peer in receiver.peers.values():
            for transceiver in peer.pc.getTransceivers():
                incoming = transceiver.receiver
                if incoming.track is None:
                    continue
                if (
                    not transceiver._codecs
                    or transceiver._codecs[0].mimeType.lower() != "video/vp8"
                ):
                    raise RuntimeError(f"non-VP8 stream on {incoming.track.id}")
                for row in (await incoming.getStats()).values():
                    if row.type == "remote-outbound-rtp" and row.remoteTimestamp:
                        streams[incoming.track.id] = (
                            row.ssrc,
                            row.bytesSent,
                            row.remoteTimestamp.timestamp(),
                        )
    return streams


def bitrate(before, after, view):
    if view not in before or view not in after:
        return None
    old_ssrc, old_octets, old_time = before[view]
    ssrc, octets, timestamp = after[view]
    if old_ssrc != ssrc or timestamp <= old_time or octets < old_octets:
        return None
    return (octets - old_octets) * 8 / (timestamp - old_time) / 1000


async def run(args, settings, cache, measurements, stop):
    credentials = {
        name: secrets.token_urlsafe(32) for name in (VEHICLE_TOKEN, DRIVING_TOKEN)
    }
    previous = {name: os.environ.get(name) for name in credentials}
    os.environ.update(credentials)
    try:
        with tempfile.TemporaryDirectory(prefix="rd-h264-bench-") as directory:
            return await run_wss(
                args, settings, cache, measurements, stop, credentials, Path(directory)
            )
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


async def run_wss(args, settings, cache, measurements, stop, credentials, directory):
    tls = temporary_tls(directory)
    ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_context.load_cert_chain(tls.cert, tls.key)
    auth = AuthProvider(
        AuthSettings(
            (
                PrincipalSettings(
                    "bench-vehicle", "vehicle", VEHICLE_TOKEN, (SESSION,), (ROOM,)
                ),
                PrincipalSettings(
                    "bench-driver", "driving", DRIVING_TOKEN, (SESSION,), (ROOM,)
                ),
            )
        ),
        environ=credentials,
    )
    server = SignalingServer(
        SignalingSettings(host="127.0.0.1", port=0), tls_context=ssl_context, auth=auth
    )
    await server.start()
    tasks = []
    receiver = publisher = None
    try:
        port = server._server.sockets[0].getsockname()[1]
        network = ClientNetworkSettings(
            signaling_url=f"wss://127.0.0.1:{port}", signaling_ca_file=tls.cert
        )
        vehicle_credentials = CredentialSettings(VEHICLE_TOKEN)
        driving_credentials = CredentialSettings(DRIVING_TOKEN)
        views = tuple(measurements.paints)
        received_settings = replace(
            settings,
            room=ROOM,
            session=SESSION,
            network=network,
            credentials=vehicle_credentials,
        )
        if args.backend == "h264":
            from rd_gst_media.session import GStreamerPublisher, GStreamerReceiver

            publisher = GStreamerPublisher(
                ROOM,
                network,
                vehicle_credentials,
                publication_session=SESSION,
                cameras=settings.cameras,
                bitrate_kbps=args.bitrate_kbps,
            )
            receiver = GStreamerReceiver(
                ROOM,
                network,
                driving_credentials,
                views=views,
                video_policy=settings.video,
                latency_ms=args.latency_ms,
            )
            start_publisher = publisher.start
        else:
            from rd_driving.infrastructure.video.webrtc_reciver import WebRTCReceiver
            from rd_vehicle.main import start_streaming

            receiver = WebRTCReceiver(
                ROOM,
                network,
                driving_credentials,
                views=views,
                video_policy=settings.video,
                low_latency_vp8=args.low_latency_vp8,
            )

            def start_publisher():
                return start_streaming(received_settings)

        generation = cache.begin_session()

        def frame(view, pixels, source, captured_at):
            metadata = {
                "generation": generation,
                "source": source,
                "captured_at": captured_at,
            }
            if args.backend == "h264":
                dimensions = (pixels.width, pixels.height)
                cache.put_rgb(
                    view,
                    pixels.data,
                    width=pixels.width,
                    height=pixels.height,
                    stride=pixels.stride,
                    **metadata,
                )
            else:
                dimensions = (pixels.shape[1], pixels.shape[0])
                cache.put(view, pixels, **metadata)
            measurements.record(view, captured_at, dimensions=dimensions)

        receiver.on_frame(frame, include_capture_time=True)
        receiver.on_invalidate(
            lambda source: cache.invalidate_source(source, generation=generation)
        )
        if args.backend == "h264":
            receiver.on_track_invalidate(
                lambda view, source: cache.invalidate_source(
                    source, generation=generation, view=view
                )
            )
        with measurements.lock:
            measurements.started = time.monotonic()
        tasks.append(asyncio.create_task(start_publisher(), name="bench-publisher"))
        tasks.append(asyncio.create_task(receiver.start(), name="bench-receiver"))

        async def until(predicate, timeout):
            deadline = time.monotonic() + timeout + 0.1
            while not predicate():
                if stop.is_set():
                    raise RuntimeError("benchmark interrupted")
                for task in tasks:
                    if task.done():
                        task.result()
                        raise RuntimeError(f"{task.get_name()} unexpectedly exited")
                if time.monotonic() >= deadline:
                    raise RuntimeError("benchmark timed out waiting for frames")
                await asyncio.sleep(0.01)

        await until(measurements.ready, 24)
        warmup_end = time.monotonic() + args.warmup
        await until(lambda: time.monotonic() >= warmup_end, args.warmup)
        before = await outbound_rtp(args.backend, publisher, receiver)
        with measurements.lock:
            begin = measurements.window = time.monotonic()
            cpu = time.process_time()
        await until(lambda: time.monotonic() - begin >= args.seconds, args.seconds)
        with measurements.lock:
            end = measurements.window_end = time.monotonic()
            cpu_pct = 100 * (time.process_time() - cpu) / (end - begin)
        after = await outbound_rtp(args.backend, publisher, receiver)
        result = measurements.summarize(end)
        if args.backend == "h264":
            runtime = {
                "gstreamer": receiver.gst.Gst.version_string(),
                "encoder": "vaapih264enc",
                "decoder": receiver.peer.media.decoder if receiver.peer else None,
            }
        else:
            runtime = {"codec": "video/VP8", "encoder": "libvpx"}
            runtime.update(
                (name, importlib.metadata.version(name)) for name in ("aiortc", "av")
            )
        for view, data in result.items():
            data["rtp_payload_kbps"] = bitrate(before, after, view)
        return {
            "duration_s": end - begin,
            "process_cpu_percent_one_core": cpu_pct,
            "runtime": runtime,
            "views": result,
        }
    finally:
        try:
            if receiver is not None:
                await receiver.close()
        finally:
            try:
                if publisher is not None:
                    await publisher.close()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await server.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("h264", "vp8"), required=True)
    parser.add_argument(
        "--config", type=Path, help="vehicle YAML with physical cameras"
    )
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--warmup", type=float, default=2)
    parser.add_argument("--bitrate-kbps", type=int, default=750, help="H.264 target")
    parser.add_argument(
        "--latency-ms", type=int, default=50, help="H.264 receiver buffer"
    )
    parser.add_argument(
        "--low-latency-vp8",
        default=True,
        action=argparse.BooleanOptionalAction,
        help="use the current LAN receiver setting for VP8",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not (math.isfinite(args.seconds) and 0.5 <= args.seconds <= 60):
        parser.error("--seconds must be finite and in the range 0.5–60")
    if not (math.isfinite(args.warmup) and 0 <= args.warmup <= 30):
        parser.error("--warmup must be finite and in the range 0–30")
    if not (1 <= args.bitrate_kbps <= 100_000 and 0 <= args.latency_ms <= 5000):
        parser.error("invalid H.264 bitrate or latency")
    try:
        settings = (
            load_config(VehicleSettings, "vehicle", path=args.config, environ={}).value
            if args.config is not None
            else VehicleSettings(
                cameras=tuple(CameraSettings(view, "synthetic") for view in VIEWS)
            )
        )
    except ConfigError as error:
        parser.error(str(error))
    if settings.camera_fallback_source is not None:
        parser.error("benchmark requires a distinct camera source per configured view")

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text('{"valid": false, "status": "started"}\n')
    measurements = Measurements(tuple(camera.name for camera in settings.cameras))
    cache = FrameBuffer()
    app = QApplication([])
    widget = MultiVideoWidget(
        cache,
        stale_frame_ms=settings.video.stale_frame_ms,
        primary_view=settings.video.primary_view,
    )
    observe_paints(widget, measurements)
    widget.resize(1280, 720)
    widget.show()
    refresh = QTimer()
    refresh.timeout.connect(widget.check_expiry)
    refresh.start(16)
    stop, outcome = threading.Event(), Future()
    monitor = QTimer()
    monitor.timeout.connect(lambda: app.quit() if outcome.done() else None)
    monitor.start(10)

    def worker():
        try:
            outcome.set_result(
                asyncio.run(run(args, settings, cache, measurements, stop))
            )
        except BaseException as error:  # noqa: BLE001 - propagate thread failure
            outcome.set_exception(error)

    backend = threading.Thread(target=worker, name="h264-benchmark")
    backend.start()
    try:
        app.exec()
    finally:
        stop.set()
        monitor.stop()
        refresh.stop()
        backend.join(20)
        widget.close()
    if backend.is_alive():
        raise RuntimeError("benchmark worker did not stop")
    result = outcome.result()
    valid = all(
        view["delivered"]["count"] and view["painted"]["count"]
        for view in result["views"].values()
    )
    report = {
        "schema": "rd-h264-benchmark/1",
        "valid": valid,
        "scope": "local WSS/WebRTC and Qt offscreen, no QUIC or driving hardware",
        "cpu_scope": "one process including publisher, receiver, signaling and Qt",
        "capture_age_scope": (
            "source-clock estimate mapped through RTP; VP8 uses capture read completion, "
            "H.264 uses GStreamer V4L2/stream PTS; excludes physical display and exposure"
        ),
        "rtp_bitrate_scope": (
            "sender payload octets; VP8 samples most recent RTCP sender reports, "
            "H.264 samples local sender statistics"
        ),
        "backend": args.backend,
        "warmup_s": args.warmup,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "qt_platform": app.platformName(),
        "input_config": str(args.config) if args.config else None,
        "camera_requests": {
            camera.name: {
                "source": camera.source,
                "width": camera.width,
                "height": camera.height,
                "fps": camera.fps,
                "vp8_capture_backend": camera.capture_backend
                if args.backend == "vp8"
                else None,
            }
            for camera in settings.cameras
        },
        "h264_target_kbps": args.bitrate_kbps if args.backend == "h264" else None,
        "h264_receiver_latency_ms": args.latency_ms if args.backend == "h264" else None,
        "low_latency_vp8": args.low_latency_vp8 if args.backend == "vp8" else None,
        **result,
    }
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(args.output)
    if not valid:
        raise SystemExit("A configured view delivered or painted no frames")


if __name__ == "__main__":
    main()
