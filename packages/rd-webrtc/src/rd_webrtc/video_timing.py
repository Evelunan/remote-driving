"""Correlate capture and display clocks without synchronized wall clocks."""

from __future__ import annotations

import logging
import math
import struct
import time
from collections import deque
from dataclasses import dataclass
from statistics import median

CHANNEL = "rd-video-clock-v2"
VIEWS = ("front", "back", "left", "right")
RATE = 90_000
MASK = (1 << 32) - 1

# The request carries the receiver's monotonic send time. The reply echoes it,
# adds the publisher's receive / send times, then appends per-view RTP anchors.
PROBE = struct.Struct("!Q")
REPLY = struct.Struct("!QQQ")
ANCHOR = struct.Struct("!BI")

SYNC_TTL = 5.0
PROBE_TIMEOUT_S = 1.0
BOOTSTRAP_INTERVAL_S = 0.2
STEADY_INTERVAL_S = 1.0
# A slow but valid probe still constrains the clock offset, albeit with a wide
# interval.  Reject only replies which took so long that the pending probe
# would otherwise have been replaced.  The low-RTT selector prevents these
# samples from displacing a better model.
MAX_PROBE_RTT_S = PROBE_TIMEOUT_S
MAX_SAMPLES = 32
MIN_DRIFT_SPAN_S = 10.0
MAX_DRIFT = 0.001  # Reject fits beyond +/-1000 ppm as a broken sample set.
RTT_FLOOR_S = 0.001
RTT_FILTER_FLOOR_S = 0.005

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaptureEstimate:
    """One capture instant expressed in the receiver's monotonic clock."""

    estimated_at: float
    earliest_at: float
    latest_at: float
    uncertainty_s: float
    sync_age_s: float
    minimum_rtt_s: float
    drift_ppm: float


@dataclass(frozen=True)
class _ClockSample:
    remote_midpoint: float
    local_midpoint: float
    corrected_rtt: float
    received_at: float


@dataclass(frozen=True)
class _ClockModel:
    slope: float
    intercept: float
    uncertainty_s: float
    minimum_rtt_s: float
    updated_at: float
    selected_samples: int

    def local_time(self, remote_time: float) -> float:
        return self.slope * remote_time + self.intercept


class PublisherTiming:
    def __init__(self, pc):
        self.origins = {}
        self.expired_frames = 0
        channel = pc.createDataChannel(CHANNEL, ordered=False, maxRetransmits=0)

        @channel.on("message")
        def reply(probe):
            if not isinstance(probe, bytes) or len(probe) != PROBE.size:
                return
            if channel.readyState != "open" or channel.bufferedAmount:
                return
            received_ns = time.monotonic_ns()
            sent_ns = time.monotonic_ns()
            sent = sent_ns / 1e9
            message = bytearray(
                REPLY.pack(PROBE.unpack(probe)[0], received_ns, sent_ns)
            )
            for view, (rtp, captured_at) in self.origins.items():
                ticks = rtp + round((sent - captured_at) * RATE)
                message.extend(ANCHOR.pack(view, ticks & MASK))
            channel.send(bytes(message))

    def bind(self, sender, track):
        """Learn aiortc 1.14's random RTP offset once, after a frame was sent."""
        if track.id not in VIEWS:
            return
        view = VIEWS.index(track.id)
        encode = sender._next_encoded_frame
        encoded_pts = None
        origin_learned = False

        async def next_fresh_frame(codec):
            nonlocal encoded_pts, origin_learned
            if not origin_learned and encoded_pts is not None:
                # The RTP loop requests the next frame only after transmitting
                # the preceding one. Dropped encoder inputs never set this key.
                wire_pts = sender._RTCRtpSender__rtp_timestamp
                self.origins[view] = (
                    (wire_pts - encoded_pts) & MASK,
                    track.capture_origin,
                )
                origin_learned = True
            frame = await encode(codec)
            if frame is not None:
                age = time.monotonic() - track.last_captured_at
                if age >= track.source.max_age_s:
                    self.expired_frames += 1
                    sender._RTCRtpSender__force_keyframe = True
                    if self.expired_frames == 1 or not self.expired_frames % 30:
                        logger.warning(
                            "video encoded frame expired view=%s age_ms=%.1f "
                            "dropped=%d",
                            track.id,
                            age * 1000,
                            self.expired_frames,
                        )
                    return None
                if not origin_learned:
                    encoded_pts = frame.timestamp
            return frame

        sender._next_encoded_frame = next_fresh_frame


class ReceiverTiming:
    def __init__(self):
        self.channel = None
        self.pending = None
        self.next_probe = 0.0
        self.samples = deque(maxlen=MAX_SAMPLES)
        self.model: _ClockModel | None = None
        self.anchors = {}
        self.anchor_received_at = 0.0
        self.rejected_probes = 0
        self._logged_ready = False
        self._logged_stale = False

    @property
    def probe_error_s(self):
        """Compatibility accessor for callers that need a conservative bound."""
        return self.model.uncertainty_s if self.model is not None else 0.0

    def attach(self, channel):
        if channel.label != CHANNEL:
            logger.warning("incompatible video clock data channel ignored")
            return
        if self.channel is not None:
            return
        self.channel = channel
        channel.on("message", self._reply)
        logger.info("video clock channel attached protocol=%s", CHANNEL)

    def _reply(self, message):
        if not isinstance(message, bytes) or self.pending is None:
            return
        size = len(message) - REPLY.size
        if not 0 <= size <= len(VIEWS) * ANCHOR.size or size % ANCHOR.size:
            return
        echoed, remote_received_ns, remote_sent_ns = REPLY.unpack_from(message)
        if echoed != self.pending:
            return

        local_received_ns = time.monotonic_ns()
        local_sent_ns = self.pending
        self.pending = None
        if remote_sent_ns < remote_received_ns or local_received_ns < local_sent_ns:
            self.rejected_probes += 1
            return

        local_elapsed = (local_received_ns - local_sent_ns) / 1e9
        remote_elapsed = (remote_sent_ns - remote_received_ns) / 1e9
        corrected_rtt = local_elapsed - remote_elapsed
        if not math.isfinite(corrected_rtt) or corrected_rtt < 0:
            self.rejected_probes += 1
            return
        if corrected_rtt > MAX_PROBE_RTT_S:
            self.rejected_probes += 1
            return

        # Standard four-timestamp correlation maps the two processing-interval
        # midpoints. A later affine fit accounts for monotonic-clock drift.
        sample = _ClockSample(
            remote_midpoint=(remote_received_ns + remote_sent_ns) / 2e9,
            local_midpoint=(local_sent_ns + local_received_ns) / 2e9,
            corrected_rtt=corrected_rtt,
            received_at=local_received_ns / 1e9,
        )
        self.samples.append(sample)
        self._fit_model()
        self.anchor_received_at = sample.received_at
        remote_sent = remote_sent_ns / 1e9
        self.anchors = {
            VIEWS[index]: (ticks, remote_sent)
            for index, ticks in ANCHOR.iter_unpack(message[REPLY.size :])
            if index < len(VIEWS)
        }
        diagnostics = self.diagnostics(sample.received_at)
        logger.debug("video clock sample: %s", diagnostics)
        if not self._logged_ready:
            logger.info("video clock ready: %s", diagnostics)
            self._logged_ready = True
        self._logged_stale = False

    def _fit_model(self):
        candidates = list(self.samples)
        if not candidates:
            self.model = None
            return
        ordered_rtts = sorted(sample.corrected_rtt for sample in candidates)
        lower = ordered_rtts[: max(1, (len(ordered_rtts) + 1) // 2)]
        center = median(lower)
        mad = median(abs(value - center) for value in lower)
        minimum_rtt = ordered_rtts[0]
        limit = minimum_rtt + max(RTT_FILTER_FLOOR_S, 3 * mad)
        selected = [sample for sample in candidates if sample.corrected_rtt <= limit]

        slope = 1.0
        intercept = median(
            sample.local_midpoint - sample.remote_midpoint for sample in selected
        )
        span = max(sample.remote_midpoint for sample in selected) - min(
            sample.remote_midpoint for sample in selected
        )
        if len(selected) >= 3 and span >= MIN_DRIFT_SPAN_S:
            weights = [
                1 / max(sample.corrected_rtt, RTT_FLOOR_S) ** 2
                for sample in selected
            ]
            total = sum(weights)
            remote_mean = sum(
                weight * sample.remote_midpoint
                for weight, sample in zip(weights, selected)
            ) / total
            local_mean = sum(
                weight * sample.local_midpoint
                for weight, sample in zip(weights, selected)
            ) / total
            variance = sum(
                weight * (sample.remote_midpoint - remote_mean) ** 2
                for weight, sample in zip(weights, selected)
            )
            if variance > 0:
                fitted = sum(
                    weight
                    * (sample.remote_midpoint - remote_mean)
                    * (sample.local_midpoint - local_mean)
                    for weight, sample in zip(weights, selected)
                ) / variance
                if abs(fitted - 1.0) <= MAX_DRIFT:
                    slope = fitted
                    intercept = local_mean - slope * remote_mean

        residual = max(
            abs(
                sample.local_midpoint
                - (slope * sample.remote_midpoint + intercept)
            )
            for sample in selected
        )
        self.model = _ClockModel(
            slope=slope,
            intercept=intercept,
            uncertainty_s=minimum_rtt / 2 + residual,
            minimum_rtt_s=minimum_rtt,
            updated_at=max(sample.received_at for sample in selected),
            selected_samples=len(selected),
        )

    def diagnostics(self, now=None):
        """Return a small snapshot suitable for logs and field diagnostics."""
        now = time.monotonic() if now is None else now
        model = self.model
        if model is None:
            return {
                "protocol": CHANNEL,
                "status": "calibrating",
                "samples": len(self.samples),
                "selected_samples": 0,
                "rejected_probes": self.rejected_probes,
            }
        model_age = max(0.0, now - model.updated_at)
        probe_age = max(0.0, now - self.anchor_received_at)
        return {
            "protocol": CHANNEL,
            "status": "ready" if probe_age < SYNC_TTL else "stale",
            "samples": len(self.samples),
            "selected_samples": model.selected_samples,
            "rejected_probes": self.rejected_probes,
            "minimum_rtt_ms": model.minimum_rtt_s * 1000,
            "uncertainty_ms": (
                model.uncertainty_s + model_age * MAX_DRIFT
            ) * 1000,
            "sync_age_ms": probe_age * 1000,
            "model_age_ms": model_age * 1000,
            "drift_ppm": (model.slope - 1.0) * 1e6,
        }

    def _request_probe(self, now):
        channel = self.channel
        if channel is None or channel.readyState != "open":
            return
        if self.pending is not None and now - self.pending / 1e9 >= PROBE_TIMEOUT_S:
            self.pending = None
        if self.pending is not None or now < self.next_probe or channel.bufferedAmount:
            return
        self.pending = time.monotonic_ns()
        channel.send(PROBE.pack(self.pending))
        interval = (
            BOOTSTRAP_INTERVAL_S
            if len(self.samples) < 5
            else STEADY_INTERVAL_S
        )
        self.next_probe = now + interval

    def capture_estimate(self, receiver, pts):
        """Return a decoded frame's capture interval on the local clock."""
        now = time.monotonic()
        self._request_probe(now)
        model = self.model
        if (
            model is None
            or now - self.anchor_received_at >= SYNC_TTL
        ):
            if model is not None and not self._logged_stale:
                logger.warning("video clock stale: %s", self.diagnostics(now))
                self._logged_stale = True
            return None
        anchor = self.anchors.get(receiver.track.id)
        if anchor is None:
            return None

        # aiortc 1.14 rebases decoded PTS to the first complete RTP frame.
        # Reversing its mapper also works after packet loss and 32-bit wrap.
        origin = receiver._RTCRtpReceiver__timestamp_mapper._origin
        if origin is None:
            return None
        anchor_ticks, anchor_remote_time = anchor
        delta = (pts + origin - anchor_ticks + (1 << 31)) & MASK
        remote_capture = anchor_remote_time + (delta - (1 << 31)) / RATE
        estimated = model.local_time(remote_capture)
        model_age = max(0.0, now - model.updated_at)
        sync_age = max(0.0, now - self.anchor_received_at)
        # A fresh probe arrives every second in steady state. Grow the bound
        # while extrapolating from the selected low-RTT samples. A newer valid
        # probe keeps the correlation live even when its queued RTT prevents it
        # from improving the center estimate.
        uncertainty = model.uncertainty_s + model_age * MAX_DRIFT
        if not math.isfinite(estimated) or estimated - uncertainty > now:
            return None
        # Capture necessarily happened before decode. If path asymmetry puts the
        # midpoint slightly in the future but its interval overlaps the past,
        # intersect that interval with this physical constraint instead of
        # turning an otherwise valid picture into "time unknown".
        earliest = estimated - uncertainty
        latest = min(estimated + uncertainty, now)
        estimated = (earliest + latest) / 2
        uncertainty = (latest - earliest) / 2
        return CaptureEstimate(
            estimated_at=estimated,
            earliest_at=earliest,
            latest_at=latest,
            uncertainty_s=uncertainty,
            sync_age_s=sync_age,
            minimum_rtt_s=model.minimum_rtt_s,
            drift_ppm=(model.slope - 1.0) * 1e6,
        )

    def capture_time(self, receiver, pts, *, conservative=False):
        """Compatibility wrapper returning one local capture timestamp."""
        estimate = self.capture_estimate(receiver, pts)
        if estimate is None:
            return None
        return estimate.earliest_at if conservative else estimate.estimated_at
