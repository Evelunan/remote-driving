"""Standalone H.264 media service. The original vehicle owns control separately."""

import argparse
import asyncio
import signal
from pathlib import Path

from rd_core.configuration import ConfigError, cli_overrides, load_config
from rd_core.logging import configure_logging, get_logger
from rd_core.settings import VehicleSettings
from rd_core.video_clock_protocol import VIEWS

from .session import GStreamerPublisher, check_sender_config

logger = get_logger(__name__)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Remote-driving vehicle GStreamer H.264 media service"
    )
    parser.add_argument("--config", type=Path, help="vehicle YAML; otherwise RD_CONFIG")
    parser.add_argument("--set", action="append", metavar="FIELD=VALUE")
    parser.add_argument(
        "--view",
        action="append",
        choices=VIEWS,
        help="publish only these configured views",
    )
    parser.add_argument(
        "--bitrate-kbps",
        type=int,
        default=750,
        help="CBR target per view (default: 750)",
    )
    parser.add_argument(
        "--latency-ms",
        type=int,
        default=50,
        help="WebRTC jitter buffer in ms (default: 50)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="check credentials and plugins without opening cameras",
    )
    args = parser.parse_args(argv)
    try:
        args.settings = load_config(
            VehicleSettings,
            "vehicle",
            path=args.config,
            overrides=cli_overrides(args.set),
        ).value
        selected = args.view or [camera.name for camera in args.settings.cameras]
        args.cameras = tuple(
            camera for camera in args.settings.cameras if camera.name in selected
        )
        if args.settings.camera_fallback_source is not None:
            raise ConfigError(
                "GStreamer media requires one configured source per published view; set camera_fallback_source=null"
            )
        if len(args.cameras) != len(selected):
            raise ConfigError("each --view must name a distinct configured camera")
        if not 1 <= args.bitrate_kbps <= 100_000 or not 0 <= args.latency_ms <= 5000:
            raise ConfigError(
                "expected --bitrate-kbps in 1..100000 and --latency-ms in 0..5000"
            )
    except ConfigError as error:
        parser.error(str(error))
    return args


async def run(args):
    settings = args.settings
    publisher = GStreamerPublisher(
        settings.room,
        settings.network,
        settings.credentials,
        publication_session=settings.session,
        cameras=args.cameras,
        bitrate_kbps=args.bitrate_kbps,
        latency_ms=args.latency_ms,
        stale_frame_ms=settings.video.stale_frame_ms,
    )
    publisher.set_status_callback(
        lambda status, text: logger.info("%s %s", status, text)
    )
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    media = asyncio.create_task(publisher.start(), name="gst-h264-vehicle")
    wait_stop = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(
            {media, wait_stop}, return_when=asyncio.FIRST_COMPLETED
        )
        if media in done:
            media.result()
    finally:
        wait_stop.cancel()
        await asyncio.gather(wait_stop, return_exceptions=True)
        try:
            await publisher.close()
        finally:
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)


def main(argv=None):
    args = parse_args(argv)
    directory = args.settings.logging.directory
    configure_logging(
        args.settings.logging.level,
        directory=None if directory is None else directory / "h264-media",
    )
    try:
        if args.check_config:
            check_sender_config(
                args.settings.network, args.settings.credentials, args.cameras
            )
            logger.info("GStreamer H.264 vehicle configuration is valid")
        else:
            asyncio.run(run(args))
    except (ConfigError, OSError) as error:
        logger.error("H.264 vehicle startup failed: %s", error)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
