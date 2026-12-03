"""Explicit application logging; importing a library never creates handlers/files."""

import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

get_logger = logging.getLogger


class SampledControlLog:
    """Log zero transitions immediately, sample activity, and trace packets at DEBUG."""

    def __init__(self, logger):
        self.logger = logger
        self.epoch = None
        self.next_info = 0.0
        self.all_zero = False

    def write(self, epoch, message, *args, all_zero=False):
        if not self.logger.isEnabledFor(logging.INFO):
            return
        now = time.monotonic()
        if (
            epoch != self.epoch
            or all_zero != self.all_zero
            or (not all_zero and now >= self.next_info)
        ):
            self.epoch = epoch
            self.all_zero = all_zero
            self.next_info = now + 1
            self.logger.info(message, *args)
        else:
            self.logger.debug(message, *args)


def runtime_directory() -> Path:
    configured = os.environ.get("RD_RUNTIME_DIR")
    path = (
        Path(configured)
        if configured
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "remote-driving"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_video_trace(logger, event, data):
    logger.info("%s %s", event, json.dumps(data, separators=(",", ":")), extra={"video_trace": True})


def _is_video_trace(record):
    return getattr(record, "video_trace", False)


def configure_logging(
    level: str = "INFO", *, directory: Path | None = None, role="app", video_trace=False,
):
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                directory / "app.log",
                maxBytes=5_000_000,
                backupCount=3,
                encoding="utf-8",
            )
        )
    trace_file = None
    if video_trace and os.environ.get("RD_VIDEO_TRACE") == "1":
        trace_directory = directory if directory is not None else runtime_directory() / role
        trace_directory.mkdir(parents=True, exist_ok=True)
        trace_file = (trace_directory / "video-trace.log").resolve()
        trace_handler = logging.FileHandler(trace_file, encoding="utf-8")
        trace_handler.addFilter(_is_video_trace)
        for handler in handlers:
            handler.addFilter(lambda record: not _is_video_trace(record))
        handlers.append(trace_handler)
    logging.basicConfig(
        level=level,
        handlers=handlers,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    get_logger(__name__).info(
        "Logging configured role=%s level=%s file=%s pid=%d",
        role, level, (directory / "app.log").resolve() if directory else "stderr-only",
        os.getpid(),
    )
    if trace_file is not None:
        get_logger(__name__).info("Video trace file=%s", trace_file)
