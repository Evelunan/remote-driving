"""Isolate each H.264 capture branch behind a stable WebRTC RTP sender pad."""

import logging
import time
from collections import OrderedDict
from fractions import Fraction
from secrets import randbelow
from threading import Lock

from .gst import require_elements

logger = logging.getLogger(__name__)

STARTUP_TIMEOUT_NS = 3_000_000_000
RETRY_INTERVAL_NS = 1_000_000_000
MAX_CAPTURE_TIMESTAMPS = 64
SYNTHETIC_SOURCES = (None, "testsrc", "synthetic")


class _Track:
    def __init__(self, sender, camera, index, bitrate_kbps):
        self.sender = sender
        self.camera = camera
        self.mode = camera.width, camera.height, camera.fps
        self.bitrate_kbps = bitrate_kbps
        self.prefix = f"h264_capture_{index}_"
        self.bin = None
        self.attempt = 0
        self.retry_at = 0
        self.started_at = 0
        self.initial_attempt_finished = False
        self.streaming = False
        self.lock = Lock()
        self.capture_times = OrderedDict()
        self.last_rtp_at = 0
        self.eos = False

        gst, webrtc = sender.gst, sender.webrtc
        self.payload_type = 96 + index
        self.ssrc = 1 + randbelow(0xFFFFFFFE)
        self.payloader = gst.Gst.ElementFactory.make("rtph264pay")
        self.payloader.set_property("pt", self.payload_type)
        self.payloader.set_property("ssrc", self.ssrc)
        self.payloader.set_property("config-interval", -1)
        self.payloader.set_property("aggregate-mode", "zero-latency")
        sender.pipeline.add(self.payloader)
        self.sink_pad = webrtc.request_pad_simple("sink_%u")
        if self.sink_pad is None:
            sender.pipeline.remove(self.payloader)
            raise RuntimeError("could not request a WebRTC sender pad")
        try:
            self.transceiver = self.sink_pad.get_property("transceiver")
            self.transceiver.set_property(
                "direction", gst.GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY
            )
            self.transceiver.set_property("do-nack", True)
            # An unavailable camera can acquire its first SPS/PPS after SDP
            # negotiation. Advertising its RTP format also reserves its MID.
            self.set_rtp_preferences()
            self.rtp_pad = self.payloader.get_static_pad("src")
            if self.rtp_pad.link(self.sink_pad) != gst.Gst.PadLinkReturn.OK:
                raise RuntimeError("could not link the H.264 RTP payloader to WebRTC")
            self.rtp_probe = self.rtp_pad.add_probe(
                gst.Gst.PadProbeType.BUFFER | gst.Gst.PadProbeType.BUFFER_LIST,
                self._observe_rtp,
            )
        except Exception:
            webrtc.release_request_pad(self.sink_pad)
            sender.pipeline.remove(self.payloader)
            raise

    def set_rtp_preferences(self, profile=None):
        description = (
            "application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,"
            f"payload={self.payload_type},packetization-mode=(string)1,ssrc=(uint){self.ssrc}"
        )
        if profile is not None:
            description += (
                f",profile-level-id=(string){profile},level-asymmetry-allowed=(string)1"
            )
        self.transceiver.set_property(
            "codec-preferences", self.sender.gst.Gst.Caps.from_string(description)
        )

    def _observe_rtp(self, _pad, info):
        gst = self.sender.gst
        if info.type & gst.Gst.PadProbeType.BUFFER_LIST:
            buffers = info.get_buffer_list()
            if buffers is not None:
                for index in range(buffers.length()):
                    self._observe_rtp_buffer(buffers.get(index))
        else:
            self._observe_rtp_buffer(info.get_buffer())
        # webrtcbin blocks its sink data until SDP is set. Forward CAPS for
        # negotiation but avoid blocking or queueing video before DTLS is ready.
        if not self.sender.connected:
            return gst.Gst.PadProbeReturn.DROP
        return gst.Gst.PadProbeReturn.OK

    def _observe_rtp_buffer(self, buffer):
        if buffer is None:
            return
        gst = self.sender.gst
        mapped, rtp = gst.GstRtp.RTPBuffer.map(buffer, gst.Gst.MapFlags.READ)
        if not mapped:
            return
        try:
            if not rtp.get_marker():
                return
            timestamp = rtp.get_timestamp()
        finally:
            rtp.unmap()
        with self.lock:
            if self.bin is None:
                return
            self.last_rtp_at = time.monotonic_ns()
            captured_at = self.capture_times.pop(buffer.pts, None)
        if captured_at is not None and self.sender.connected:
            self.sender.on_capture(self.camera.name, timestamp, captured_at)

    def _observe_capture(self, pad, info, attempt):
        gst = self.sender.gst
        buffer = info.get_buffer()
        segment = pad.get_sticky_event(gst.Gst.EventType.SEGMENT, 0)
        if buffer is not None and segment is not None:
            running_pts = segment.parse_segment().to_running_time(
                gst.Gst.Format.TIME, buffer.pts
            )
            observed_at = time.monotonic_ns()
            running_now = self.sender.pipeline.get_current_running_time()
            if not 0 <= running_pts <= running_now < gst.Gst.CLOCK_TIME_NONE:
                return gst.Gst.PadProbeReturn.OK
            captured_at = observed_at - (running_now - running_pts)
            with self.lock:
                if self.bin is not None and attempt == self.attempt:
                    self.capture_times[buffer.pts] = captured_at
                    if len(self.capture_times) > MAX_CAPTURE_TIMESTAMPS:
                        self.capture_times.popitem(last=False)
        return gst.Gst.PadProbeReturn.OK

    def _observe_events(self, _pad, info, attempt):
        gst = self.sender.gst
        if info.get_event().type == gst.Gst.EventType.EOS:
            with self.lock:
                if attempt == self.attempt:
                    self.eos = True
            return gst.Gst.PadProbeReturn.DROP
        return gst.Gst.PadProbeReturn.OK

    def _camera_bin(self):
        gst = self.sender.gst.Gst
        camera = self.camera
        fps = Fraction(str(camera.fps)).limit_denominator(1001)
        size = f"width={camera.width},height={camera.height},framerate={fps.numerator}/{fps.denominator}"
        name = f"{self.prefix}{self.attempt}"
        source_name = f"{name}_source"
        synthetic = camera.source in SYNTHETIC_SOURCES
        if synthetic:
            source = f"videotestsrc name={source_name} is-live=true pattern=ball"
        else:
            source = (
                f"v4l2src name={source_name} ! image/jpeg,{size}"
                f" ! jpegdec name={name}_jpeg ! videoconvert name={name}_convert"
            )
        description = (
            f"{source} ! video/x-raw,format=NV12,{size}"
            f" ! queue name={name}_queue leaky=downstream max-size-buffers=1"
            " max-size-bytes=0 max-size-time=0"
            f" ! vaapih264enc name={name}_encoder rate-control=cbr"
            f" bitrate={self.bitrate_kbps} keyframe-period={round(fps)} max-bframes=0"
            " ! video/x-h264,profile=constrained-baseline"
            f" ! h264parse name={name}_parser"
            f" ! capsfilter name={name}_au"
            " caps=video/x-h264,stream-format=avc,alignment=au"
        )
        branch = gst.parse_bin_from_description(description, True)
        branch.set_name(name)
        capture = branch.get_by_name(source_name)
        if synthetic:
            # Preserve the RTP timeline when a synthetic source restarts at PTS zero.
            capture.set_property(
                "timestamp-offset", self.sender.pipeline.get_current_running_time()
            )
        else:
            device = (
                f"/dev/video{camera.source}"
                if isinstance(camera.source, int)
                else camera.source
            )
            capture.set_property("device", device)
        capture.get_static_pad("src").add_probe(
            gst.PadProbeType.BUFFER, self._observe_capture, self.attempt
        )
        branch.get_static_pad("src").add_probe(
            gst.PadProbeType.EVENT_DOWNSTREAM, self._observe_events, self.attempt
        )
        return branch

    def _start(self, now):
        gst = self.sender.gst.Gst
        self.attempt += 1
        branch = self._camera_bin()
        self.sender.pipeline.add(branch)
        with self.lock:
            self.bin = branch
        self.started_at = now
        if (
            branch.get_static_pad("src").link(self.payloader.get_static_pad("sink"))
            != gst.PadLinkReturn.OK
            or not branch.sync_state_with_parent()
        ):
            self.fail("could not start the capture pipeline", now)

    def _stop(self):
        with self.lock:
            branch = self.bin
            self.bin = None
            self.capture_times.clear()
            self.last_rtp_at = 0
            self.eos = False
        if branch is not None:
            branch.set_state(self.sender.gst.Gst.State.NULL)
            branch.get_static_pad("src").unlink(self.payloader.get_static_pad("sink"))
            self.sender.pipeline.remove(branch)

    def fail(self, description, now):
        logger.warning("H.264 camera %s unavailable: %s", self.camera.name, description)
        self._stop()
        self.retry_at = now + RETRY_INTERVAL_NS
        self.initial_attempt_finished = True
        self.streaming = False
        self.sender.on_track_state(self.camera.name, False)

    def tick(self, now):
        if self.bin is None:
            if now >= self.retry_at:
                self._start(now)
            return
        with self.lock:
            last_rtp_at, eos = self.last_rtp_at, self.eos
        if eos:
            self.fail("capture ended", now)
        elif last_rtp_at:
            if now - last_rtp_at >= self.sender.stale_frame_ns:
                self.fail("video frames stopped arriving", now)
            elif not self.streaming:
                self.initial_attempt_finished = self.streaming = True
                self.sender.on_track_state(self.camera.name, True)
        elif now - self.started_at >= STARTUP_TIMEOUT_NS:
            self.fail("no encoded frames arrived at startup", now)

    def handle_error(self, source, description):
        name = source.get_name()
        from_current_branch = self.bin is not None and (
            source == self.bin or source.has_as_ancestor(self.bin)
        )
        if from_current_branch or name.startswith(self.prefix):
            current_name = f"{self.prefix}{self.attempt}"
            if self.bin is not None and (
                from_current_branch
                or name == current_name
                or name.startswith(f"{current_name}_")
            ):
                self.fail(description, time.monotonic_ns())
            return True
        return False

    def close(self):
        self._stop()
        self.rtp_pad.remove_probe(self.rtp_probe)
        self.rtp_pad.unlink(self.sink_pad)
        self.sender.webrtc.release_request_pad(self.sink_pad)
        self.payloader.set_state(self.sender.gst.Gst.State.NULL)
        self.sender.pipeline.remove(self.payloader)

    def request_keyframe(self):
        gst = self.sender.gst
        self.payloader.get_static_pad("sink").push_event(
            gst.GstVideo.video_event_new_upstream_force_key_unit(
                gst.Gst.CLOCK_TIME_NONE, True, 0
            )
        )


class H264Sender:
    """Use the owning loop to tick, route bus errors, and close the pipeline.

    Capture PTS is mapped to the monotonic clock on the source thread.
    RTP timestamps are reported after packetization by a streaming thread.
    """

    def __init__(
        self,
        gst,
        pipeline,
        webrtc,
        cameras,
        on_capture,
        on_track_state,
        bitrate_kbps,
        stale_frame_ms,
    ):
        self.gst = gst
        self.pipeline = pipeline
        self.webrtc = webrtc
        self.views = tuple(camera.name for camera in cameras)
        self.on_capture = on_capture
        self.on_track_state = on_track_state
        self.connected = False
        self.stale_frame_ns = stale_frame_ms * 1_000_000
        self.tracks = []
        webrtc.set_property("bundle-policy", "max-bundle")
        try:
            for index, camera in enumerate(cameras):
                self.tracks.append(_Track(self, camera, index, bitrate_kbps))
        except Exception:
            self.close()
            raise

    def tick(self):
        """Start and monitor capture branches after the parent reaches PLAYING."""
        connected = (
            self.webrtc.get_property("connection-state").value_nick == "connected"
        )
        just_connected = connected and not self.connected
        self.connected = connected
        now = time.monotonic_ns()
        for track in self.tracks:
            track.tick(now)
            if just_connected and track.streaming:
                track.request_keyframe()

    def ready(self):
        """Prepare an offer after each camera's first streaming attempt."""
        if not all(track.initial_attempt_finished for track in self.tracks):
            return False
        profiles = {}
        for track in self.tracks:
            caps = track.sink_pad.get_current_caps()
            if track.streaming and caps is not None:
                profile = caps.get_structure(0).get_string("profile-level-id")
                if profile is not None:
                    profiles.setdefault(track.mode, profile)
        if not profiles:
            return False
        for track in self.tracks:
            if not track.streaming and track.mode in profiles:
                # A missing camera has no SPS yet. A live camera in the same
                # mode supplies the actual VA-API profile and level in the offer.
                track.set_rtp_preferences(profiles[track.mode])
        return True

    def handle_error(self, message):
        """Return whether an ERROR message was isolated to one camera branch."""
        if message.src is None or message.type != self.gst.Gst.MessageType.ERROR:
            return False
        error, _ = message.parse_error()
        return any(track.handle_error(message.src, str(error)) for track in self.tracks)

    def close(self):
        self.connected = False
        for track in self.tracks:
            track.close()
        self.tracks.clear()


def build_sender(
    gst,
    pipeline,
    webrtc,
    cameras,
    *,
    on_capture,
    on_track_state,
    bitrate_kbps=750,
    stale_frame_ms=500,
):
    """Add one VA-API H.264 RTP stream per camera, in configuration order."""
    required = ("rtph264pay", "vaapih264enc", "h264parse")
    if any(camera.source not in SYNTHETIC_SOURCES for camera in cameras):
        required += ("v4l2src", "jpegdec", "videoconvert")
    if any(camera.source in SYNTHETIC_SOURCES for camera in cameras):
        required += ("videotestsrc",)
    require_elements(gst, *required)
    return H264Sender(
        gst,
        pipeline,
        webrtc,
        cameras,
        on_capture,
        on_track_state,
        bitrate_kbps,
        stale_frame_ms,
    )
