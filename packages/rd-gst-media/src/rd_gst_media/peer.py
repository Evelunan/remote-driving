"""Own a single native WebRTC peer, its ICE and GLib event processing."""

import asyncio
import re
import time
from collections import deque
from threading import Lock

from rd_core.configuration import ConfigError
from rd_core.video_clock_protocol import ANCHOR, CHANNEL, PROBE, VIEWS

from .gst import ice_urls, require_elements, thread_context

PROTOCOL = "rd-gst-h264-v1"
MAX_CANDIDATES = 128
_MAX_MEDIA = 5
_MAX_CLOCK_MESSAGE = PROBE.size + len(VIEWS) * ANCHOR.size
_MID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class MediaError(RuntimeError):
    pass


def common_preflight(gst, network):
    require_elements(gst, "webrtcbin", "nicesrc", "nicesink")
    ice_urls(network.ice_servers)


def parse_sdp(gst, text):
    if not isinstance(text, str) or not text or "\0" in text:
        raise MediaError("invalid SDP text")
    status, message = gst.GstSdp.SDPMessage.new()
    if status != gst.GstSdp.SDPResult.OK or (
        gst.GstSdp.sdp_message_parse_buffer(text.encode(), message)
        != gst.GstSdp.SDPResult.OK
    ):
        raise MediaError("could not parse SDP")
    return message


def video_mids(message, direction):
    """Accept only our bundled H.264 video tracks and capture clock channel."""
    if not 2 <= message.medias_len() <= _MAX_MEDIA:
        raise MediaError("unexpected number of SDP media descriptions")
    videos = []
    all_mids = set()
    data_channels = 0
    for index in range(message.medias_len()):
        media = message.get_media(index)
        mid = media.get_attribute_val("mid")
        if not mid or not _MID_RE.fullmatch(mid) or mid in all_mids:
            raise MediaError("missing or repeated SDP MID")
        all_mids.add(mid)
        if media.get_port() == 0 and media.get_attribute_val("bundle-only") is None:
            raise MediaError("SDP rejects a required media description")
        if media.get_media() == "application" and media.get_proto() == "UDP/DTLS/SCTP":
            data_channels += 1
            continue
        if media.get_media() != "video" or media.get_proto() != "UDP/TLS/RTP/SAVPF":
            raise MediaError("unexpected SDP media transport")
        attributes = {
            item.key: item.value
            for item in (media.get_attribute(i) for i in range(media.attributes_len()))
            if item.key in {"sendonly", "recvonly", "sendrecv", "inactive"}
        }
        if set(attributes) != {direction}:
            raise MediaError("unexpected SDP video direction")
        codecs = [
            media.get_attribute(i).value
            for i in range(media.attributes_len())
            if media.get_attribute(i).key == "rtpmap"
        ]
        codec_names = {codec.upper().split()[-1] for codec in codecs if codec}
        if "H264/90000" not in codec_names or not codec_names.issubset(
            {"H264/90000", "RTX/90000", "RED/90000", "ULPFEC/90000"}
        ):
            raise MediaError("unexpected SDP video codec")
        videos.append(mid)
    group = (message.get_attribute_val("group") or "").split()
    if (
        data_channels != 1
        or not videos
        or group[:1] != ["BUNDLE"]
        or set(group[1:]) != all_mids
    ):
        raise MediaError("SDP must bundle H.264 video with one clock channel")
    return tuple(videos)


def validate_offer(gst, text, views_by_mid, allowed_views):
    mids = video_mids(parse_sdp(gst, text), "sendonly")
    if (
        not isinstance(views_by_mid, dict)
        or set(views_by_mid) != set(mids)
        or any(
            not isinstance(view, str) or view not in allowed_views
            for view in views_by_mid.values()
        )
        or len(set(views_by_mid.values())) != len(mids)
    ):
        raise MediaError("invalid SDP MID-to-view mapping")
    return {mid: views_by_mid[mid] for mid in mids}


class Peer:
    def __init__(self, gst, network, *, latency_ms):
        self.gst = gst
        self.loop = asyncio.get_running_loop()
        self.context = gst.GLib.MainContext.new()
        self.pipeline = gst.Gst.Pipeline.new(None)
        self.webrtc = gst.Gst.ElementFactory.make("webrtcbin", None)
        if self.pipeline is None or self.webrtc is None:
            raise ConfigError("could not create GStreamer WebRTC pipeline")
        self.webrtc.set_property(
            "bundle-policy", gst.GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE
        )
        self.webrtc.set_property("latency", latency_ms)
        if gst.Gst.version()[:2] == (1, 20):
            # webrtcbin 1.20 stores a floating ICE object. PyGObject sinks the
            # reference on first access, so restore the bin's owning reference
            # before releasing the wrapper. libnice's UPnP callbacks can race
            # peer teardown on Jammy, and LAN or configured TURN needs no UPnP.
            ice = self.webrtc.get_property("ice-agent")
            if ice.__grefcount__ == 1:
                ice._ref()
            ice.get_property("agent").set_property("upnp", False)
        stun, turn = ice_urls(network.ice_servers)
        if stun is not None:
            self.webrtc.set_property("stun-server", stun)
        for uri in turn:
            if not self.webrtc.emit("add-turn-server", uri):
                raise ConfigError("GStreamer rejected a configured TURN server")
        self.pipeline.add(self.webrtc)
        self.bus = self.pipeline.get_bus()
        self._lock = Lock()
        self._local_candidates = deque(maxlen=MAX_CANDIDATES)
        self._remote_candidates = []
        self._remote_media = 0
        self._closed = False
        self._tokens = [self.webrtc.connect("on-ice-candidate", self._on_candidate)]
        self._channel_token = None
        self.channel = None
        self.media = None
        self._network_timeout = max(5.0, network.register_timeout_s)

    def start(self):
        with thread_context(self.context):
            if (
                self.pipeline.set_state(self.gst.Gst.State.PLAYING)
                == self.gst.Gst.StateChangeReturn.FAILURE
            ):
                raise MediaError("could not start GStreamer WebRTC pipeline")

    def tick(self):
        gst = self.gst.Gst
        for _ in range(32):
            if not self.context.iteration(False):
                break
        for _ in range(32):
            message = self.bus.pop_filtered(gst.MessageType.ERROR | gst.MessageType.EOS)
            if message is None:
                break
            if (
                message.type != gst.MessageType.ERROR
                or self.media is None
                or not self.media.handle_error(message)
            ):
                raise MediaError(
                    f"GStreamer pipeline {message.type.value_nicks[-1]} in {message.src.get_name()}"
                )
        return self.webrtc.get_property("connection-state").value_nick

    def _on_candidate(self, _webrtc, index, candidate):
        with self._lock:
            if not self._closed and candidate:
                self._local_candidates.append((index, candidate))

    def local_candidates(self):
        with self._lock:
            current = tuple(self._local_candidates)
            self._local_candidates.clear()
        return current

    def add_remote_candidate(self, index, candidate):
        if (
            type(index) is not int
            or not 0 <= index < _MAX_MEDIA
            or not isinstance(candidate, str)
            or len(candidate) > 2048
            or not candidate.startswith("candidate:")
            or any(c in candidate for c in "\r\n\0")
        ):
            raise MediaError("invalid GStreamer ICE candidate")
        if not self._remote_media:
            if len(self._remote_candidates) >= MAX_CANDIDATES:
                raise MediaError("too many early GStreamer ICE candidates")
            self._remote_candidates.append((index, candidate))
        elif index < self._remote_media:
            self.webrtc.emit("add-ice-candidate", index, candidate)
        else:
            raise MediaError("GStreamer ICE candidate m-line is out of range")

    async def _promise(self, action, argument, *, result_field=None, extract=None):
        Gst = self.gst.Gst
        future = self.loop.create_future()

        def resolve(result, error):
            if not future.done():
                if error is None:
                    future.set_result(result)
                else:
                    future.set_exception(error)

        def changed(promise, _data):
            try:
                if promise.wait() != Gst.PromiseResult.REPLIED:
                    raise MediaError(f"GStreamer {action} was interrupted")
                reply = promise.get_reply()
                if reply is not None and reply.has_field("error"):
                    raise MediaError(f"GStreamer {action} failed")
                result = None
                if result_field is not None:
                    if reply is None or not reply.has_field(result_field):
                        raise MediaError(f"GStreamer {action} returned no SDP")
                    # The SDP is borrowed from the promise reply in GI 1.20.
                    description = reply.get_value(result_field)
                    result = description.sdp.as_text()
                if extract is not None:
                    result = extract(reply)
                self.loop.call_soon_threadsafe(resolve, result, None)
            except Exception as error:  # noqa: BLE001 - propagate GI callback failures
                if not self.loop.is_closed():
                    self.loop.call_soon_threadsafe(resolve, None, error)

        promise = Gst.Promise.new_with_change_func(changed, None)
        with thread_context(self.context):
            self.webrtc.emit(action, argument, promise)
        try:
            return await asyncio.wait_for(future, self._network_timeout)
        finally:
            if future.cancelled():
                promise.interrupt()

    async def description(self, kind):
        return await self._promise(f"create-{kind}", None, result_field=kind)

    async def stats(self, pad=None):
        """Snapshot webrtcbin statistics, optionally for one RTP pad."""
        return await self._promise("get-stats", pad, extract=lambda reply: reply.copy())

    async def set_description(self, side, kind, text):
        message = parse_sdp(self.gst, text)
        count = message.medias_len()
        sdp_type = self.gst.GstWebRTC.WebRTCSDPType
        description = self.gst.GstWebRTC.WebRTCSessionDescription.new(
            sdp_type.OFFER if kind == "offer" else sdp_type.ANSWER, message
        )
        await self._promise(f"set-{side}-description", description)
        if side == "remote":
            self._remote_media = count
            for index, candidate in self._remote_candidates:
                self.add_remote_candidate(index, candidate)
            self._remote_candidates.clear()

    def make_clock_channel(self, receive):
        options = self.gst.Gst.Structure.new_empty("application/data-channel")
        options.set_value("ordered", False)
        options.set_value("max-retransmits", 0)
        self._attach_channel(
            self.webrtc.emit("create-data-channel", CHANNEL, options), receive
        )
        if self.channel is None:
            raise MediaError("could not create GStreamer capture clock channel")

    def accept_clock_channel(self, receive):
        self._tokens.append(
            self.webrtc.connect(
                "on-data-channel",
                lambda _element, channel: self._attach_channel(channel, receive),
            )
        )

    def _attach_channel(self, channel, receive):
        if channel is None or channel.get_property("label") != CHANNEL:
            return
        with self._lock:
            if self._closed or self.channel is not None:
                return
            self.channel = channel
            self._channel_token = channel.connect(
                "on-message-data",
                lambda _, data: (
                    receive(data.get_data(), time.monotonic_ns())
                    if data is not None and data.get_size() <= _MAX_CLOCK_MESSAGE
                    else None
                ),
            )

    def can_send_clock(self):
        channel = self.channel
        return (
            channel is not None
            and channel.get_property("ready-state")
            == self.gst.GstWebRTC.WebRTCDataChannelState.OPEN
            and channel.get_property("buffered-amount") == 0
        )

    def send_clock(self, message):
        if self.can_send_clock():
            self.channel.send_data(self.gst.GLib.Bytes.new(message))

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._channel_token is not None:
                self.channel.disconnect(self._channel_token)
        for token in self._tokens:
            self.webrtc.disconnect(token)
        try:
            with thread_context(self.context):
                self.pipeline.set_state(self.gst.Gst.State.NULL)
        finally:
            if self.media is not None:
                self.media.close()
