"""Receive H.264 tracks inside GStreamer and hand the newest RGB frame to Qt."""

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from .gst import require_elements

_logger = logging.getLogger(__name__)
_TIMESTAMP_HISTORY = 64
_H264_AU = "video/x-h264,stream-format=byte-stream,alignment=au"


@dataclass(frozen=True)
class RGBFrame:
    width: int
    height: int
    stride: int
    data: bytes


def check_receiver_runtime(gst):
    """Return the first supported software H.264 decoder."""
    require_elements(
        gst, "rtph264depay", "h264parse", "capsfilter", "videoconvert", "appsink"
    )
    if gst.Gst.ElementFactory.find("avdec_h264") is not None:
        return "avdec_h264"
    require_elements(gst, "openh264dec")
    return "openh264dec"


def _rgb_frame(gst, sample):
    Gst, GstVideo = gst.Gst, gst.GstVideo
    buffer = sample.get_buffer()
    if buffer is None or buffer.has_flags(Gst.BufferFlags.CORRUPTED):
        return None
    caps = sample.get_caps()
    if caps is None:
        return None
    info = GstVideo.VideoInfo.new_from_caps(caps)
    if info is None or info.finfo.name != "RGB":
        return None
    width, height = info.width, info.height
    meta = GstVideo.buffer_get_video_meta(buffer)
    layout = meta if meta is not None else info
    stride, offset = layout.stride[0], layout.offset[0]
    row_size = width * 3
    if width < 1 or height < 1 or offset < 0 or stride < row_size:
        return None
    end = offset + (height - 1) * stride + row_size
    success, mapped = buffer.map(Gst.MapFlags.READ)
    if not success:
        return None
    try:
        data = mapped.data
        if end > len(data):
            return None
        if stride == row_size:
            pixels = bytes(data[offset:end])
        else:
            pixels = b"".join(
                data[position : position + row_size]
                for position in range(offset, end, stride)
            )
        return RGBFrame(width, height, row_size, pixels)
    finally:
        buffer.unmap(mapped)


@dataclass
class _Track:
    view: str
    bin: object
    sink: object
    pad: object = None
    probe_id: int = 0
    generation: int = 0
    sample_handler: int = 0
    eos_handler: int = 0
    current_ssrc: int | None = None
    timestamps: OrderedDict = field(default_factory=OrderedDict)
    pending: tuple | None = None
    dispatch: object = None
    last_frame_ns: int | None = None
    active: bool = False


class _Receiver:
    def __init__(
        self,
        gst,
        pipeline,
        webrtc,
        views_by_mid,
        on_frame,
        on_track_state,
        stale_frame_ms,
    ):
        self.gst = gst
        self.pipeline = pipeline
        self.webrtc = webrtc
        self.context = (
            gst.GLib.MainContext.get_thread_default() or gst.GLib.MainContext.default()
        )
        self.on_frame = on_frame
        self.on_track_state = on_track_state
        self.decoder = check_receiver_runtime(gst)
        self._lock = threading.Lock()
        self._closed = False
        self._tracks = {}
        self._pad_handlers = []
        self._stale_frame_ns = stale_frame_ms * 1_000_000
        self._timer = None
        try:
            for mid, view in views_by_mid.items():
                self._tracks[mid] = self._make_track(view)
            self._pad_handlers.append(webrtc.connect("pad-added", self._on_pad_added))
            self._pad_handlers.append(
                webrtc.connect("pad-removed", self._on_pad_removed)
            )
            self._timer = gst.GLib.timeout_source_new(
                max(1, min(stale_frame_ms // 4, 100))
            )
            self._timer.set_callback(self._expire)
            self._timer.attach(self.context)
            for pad in webrtc.srcpads:
                self._on_pad_added(webrtc, pad)
        except Exception:
            self.close()
            raise

    def _make_track(self, view):
        Gst = self.gst.Gst
        # Force depay to emit complete access units so it can wait for an IDR
        # after packet loss. No encoded frame is intentionally dropped in this bin.
        bin_ = Gst.parse_bin_from_description(
            "rtph264depay request-keyframe=true wait-for-keyframe=true ! "
            f"{_H264_AU} ! h264parse ! {self.decoder} ! videoconvert ! "
            "video/x-raw,format=RGB ! appsink name=frames emit-signals=true "
            "max-buffers=1 drop=true sync=false async=false wait-on-eos=false "
            "enable-last-sample=false",
            True,
        )
        sink = bin_.get_by_name("frames")
        bin_.set_name(f"h264-rx-{view}")
        track = _Track(view, bin_, sink)
        track.sample_handler = sink.connect("new-sample", self._sample, track)
        track.eos_handler = sink.connect("eos", self._eos, track)
        self.pipeline.add(bin_)
        if not bin_.sync_state_with_parent():
            sink.disconnect(track.sample_handler)
            sink.disconnect(track.eos_handler)
            bin_.set_state(Gst.State.NULL)
            self.pipeline.remove(bin_)
            raise RuntimeError(f"could not activate the H.264 receiver for {view}")
        return track

    def _track_for_pad(self, pad):
        transceiver = pad.get_property("transceiver")
        if transceiver is None:
            return None
        mid = transceiver.get_property("mid")
        if mid is None:
            # In 1.20 the m-line index can be available before MID is exposed.
            index = transceiver.get_property("mlineindex")
            remote = self.webrtc.get_property("remote-description")
            if remote is not None:
                # PyGObject exposes a borrowed SDP media object. Keep its
                # message alive while accessing the media attributes.
                sdp = remote.sdp
                if 0 <= index < sdp.medias_len():
                    media = sdp.get_media(index)
                    mid = media.get_attribute_val("mid")
        return self._tracks.get(mid)

    def _on_pad_added(self, _webrtc, pad):
        Gst = self.gst.Gst
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        track = self._track_for_pad(pad)
        if track is None:
            _logger.error("received a WebRTC pad without a negotiated H.264 view")
            return
        with self._lock:
            if self._closed or track.pad is not None:
                return
            track.pad = pad
            track.generation += 1
            track.current_ssrc = None
            track.timestamps.clear()
            track.probe_id = pad.add_probe(
                Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST,
                self._observe_rtp,
                track,
            )
        if pad.link(track.bin.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            self._on_pad_removed(self.webrtc, pad)
            self.webrtc.post_message(
                Gst.Message.new_error(
                    self.webrtc,
                    self.gst.GLib.Error.new_literal(
                        Gst.StreamError.quark(),
                        f"could not link H.264 RTP for {track.view}",
                        Gst.StreamError.FAILED,
                    ),
                    "",
                )
            )

    def _observe_rtp(self, pad, info, track):
        Gst, GstRtp = self.gst.Gst, self.gst.GstRtp
        if info.type & Gst.PadProbeType.BUFFER:
            buffers = (info.get_buffer(),)
        else:
            batch = info.get_buffer_list()
            if batch is None:
                return Gst.PadProbeReturn.OK
            buffers = (batch.get(index) for index in range(batch.length()))
        for buffer in buffers:
            if buffer is None or buffer.pts == Gst.CLOCK_TIME_NONE:
                continue
            valid, rtp = GstRtp.RTPBuffer.map(buffer, Gst.MapFlags.READ)
            if not valid:
                continue
            try:
                if not rtp.get_marker():
                    continue
                ssrc, timestamp = rtp.get_ssrc(), rtp.get_timestamp()
            finally:
                rtp.unmap()
            with self._lock:
                if self._closed or track.pad != pad:
                    break
                if track.current_ssrc != ssrc:
                    if track.current_ssrc is not None:
                        self._lose_track(track)
                    track.current_ssrc = ssrc
                pts = buffer.pts
                # Ambiguous PTS can occur after a clock discontinuity.
                previous = track.timestamps.get(pts, timestamp)
                track.timestamps[pts] = timestamp if previous == timestamp else None
                track.timestamps.move_to_end(pts)
                if len(track.timestamps) > _TIMESTAMP_HISTORY:
                    track.timestamps.popitem(last=False)
        return Gst.PadProbeReturn.OK

    def _sample(self, sink, track):
        Gst = self.gst.Gst
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buffer = sample.get_buffer()
        if buffer is None or buffer.has_flags(Gst.BufferFlags.CORRUPTED):
            return Gst.FlowReturn.OK
        with self._lock:
            if self._closed or track.pad is None:
                return Gst.FlowReturn.OK
            # Match the exact PTS instead of shifting a FIFO when the decoder
            # reorders or skips frames. An unmatched frame has unknown age.
            timestamp = track.timestamps.pop(buffer.pts, None)
            track.pending = (track.generation, sample, timestamp, time.monotonic_ns())
            self._schedule_dispatch(track)
        return Gst.FlowReturn.OK

    def _schedule_dispatch(self, track):
        # Called with _lock. Only one GLib source and one sample can be queued
        # per view even while the GUI thread is processing previous frames.
        if track.dispatch is None:
            source = self.gst.GLib.idle_source_new()
            source.set_callback(self._dispatch, track)
            track.dispatch = source
            source.attach(self.context)

    def _dispatch(self, track):
        with self._lock:
            track.dispatch = None
            pending, track.pending = track.pending, None
            if self._closed:
                return False
            inactive = track.active and track.last_frame_ns is None
            if inactive:
                track.active = False
        if inactive:
            self.on_track_state(track.view, False)
        if pending is None:
            return False
        generation, sample, timestamp, arrived = pending
        if time.monotonic_ns() - arrived >= self._stale_frame_ns:
            return False
        frame = _rgb_frame(self.gst, sample)
        if frame is not None:
            with self._lock:
                if self._closed or track.generation != generation or track.pad is None:
                    return False
                track.last_frame_ns = arrived
                first = not track.active
                track.active = True
            if first:
                self.on_track_state(track.view, True)
            self.on_frame(track.view, frame, timestamp, arrived)
        return False

    def _lose_track(self, track):
        # Called with _lock. Generation also invalidates a frame being copied.
        track.generation += 1
        track.current_ssrc = None
        track.timestamps.clear()
        track.pending = None
        track.last_frame_ns = None
        if track.active:
            self._schedule_dispatch(track)

    def _eos(self, _sink, track):
        with self._lock:
            if not self._closed:
                self._lose_track(track)

    def _on_pad_removed(self, _webrtc, pad):
        with self._lock:
            for track in self._tracks.values():
                if track.pad == pad:
                    probe_id, track.probe_id = track.probe_id, 0
                    track.pad = None
                    self._lose_track(track)
                    break
            else:
                return
        if probe_id:
            pad.remove_probe(probe_id)

    def _expire(self, *_args):
        now = time.monotonic_ns()
        with self._lock:
            if self._closed:
                return False
            for track in self._tracks.values():
                if (
                    track.pending is not None
                    and now - track.pending[-1] < self._stale_frame_ns
                ):
                    continue
                if (
                    track.last_frame_ns is not None
                    and now - track.last_frame_ns >= self._stale_frame_ns
                ):
                    self._lose_track(track)
        return True

    def handle_error(self, message):
        """Invalidate an affected view and let the peer recover the pipeline."""
        with self._lock:
            if not self._closed and message.src is not None:
                for track in self._tracks.values():
                    if message.src == track.bin or message.src.has_as_ancestor(
                        track.bin
                    ):
                        self._lose_track(track)
                        break
        return False

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            tracks = list(self._tracks.values())
            active_views = [track.view for track in tracks if track.active]
            for track in tracks:
                if track.dispatch is not None:
                    track.dispatch.destroy()
                    track.dispatch = None
                track.pending = None
                track.timestamps.clear()
        if self._timer is not None:
            self._timer.destroy()
        for handler in self._pad_handlers:
            self.webrtc.disconnect(handler)
        for track in tracks:
            track.sink.disconnect(track.sample_handler)
            track.sink.disconnect(track.eos_handler)
            if track.pad is not None:
                if track.probe_id:
                    track.pad.remove_probe(track.probe_id)
                track.pad.unlink(track.bin.get_static_pad("sink"))
            track.bin.set_state(self.gst.Gst.State.NULL)
            self.pipeline.remove(track.bin)
        for view in active_views:
            self.on_track_state(view, False)


def build_receiver(
    gst,
    pipeline,
    webrtc,
    views_by_mid,
    *,
    on_frame,
    on_track_state,
    stale_frame_ms=500,
):
    """Attach a native decoder branch for each validated video MID."""
    return _Receiver(
        gst, pipeline, webrtc, views_by_mid, on_frame, on_track_state, stale_frame_ms
    )
