"""Authenticated GStreamer publisher and receiver on the existing signaling service."""

import asyncio
import re
import time
from uuid import uuid4

from rd_core.configuration import ConfigError
from rd_core.logging import get_logger
from rd_core.media_signaling import SignalingClient, check_signaling_config
from rd_core.settings import VideoSafetySettings
from rd_core.video_clock_protocol import VIEWS
from rd_core.video_safety import VideoSource

from .clock import PublisherClock, ReceiverClock
from .gst import load_gst, require_elements, thread_context
from .peer import (
    PROTOCOL,
    MediaError,
    Peer,
    common_preflight,
    parse_sdp,
    validate_offer,
    video_mids,
)

logger = get_logger(__name__)
_GENERATION = re.compile(r"[a-f0-9]{32}")


def check_receiver_config(network, credentials):
    from .receiver import check_receiver_runtime

    check_signaling_config(network, credentials)
    gst = load_gst()
    common_preflight(gst, network)
    try:
        check_receiver_runtime(gst)
    except RuntimeError as error:
        raise ConfigError(str(error)) from error
    return gst


def check_sender_config(network, credentials, cameras):
    check_signaling_config(network, credentials)
    gst = load_gst()
    common_preflight(gst, network)
    require_elements(
        gst, "h264parse", "rtph264pay", "vaapih264enc", "videoconvert", "queue"
    )
    physical = [
        camera.source
        for camera in cameras
        if camera.source not in (None, "synthetic", "testsrc")
    ]
    if any(
        type(source) is not int
        and (not isinstance(source, str) or not source.startswith("/dev/"))
        for source in physical
    ):
        raise ConfigError(
            "GStreamer cameras require a Linux /dev path, a device index or a synthetic source"
        )
    if physical:
        require_elements(gst, "v4l2src", "jpegdec")
    if any(camera.source in (None, "synthetic", "testsrc") for camera in cameras):
        require_elements(gst, "videotestsrc")
    return gst


class _Session:
    def __init__(self, room, network, credentials, *, publication_session=None):
        self.room = room
        self.network = network
        self.credentials = credentials
        self.publication_session = publication_session
        self.signaling = SignalingClient(network, credentials)
        self.peer = None
        self.peer_id = None
        self.generation = None
        self._offer_mids = ()
        self._send_candidates = False
        self._status_callback = None
        self._runner = None
        self._closing = False
        self._connection_state = None
        self._connection_started = 0.0
        self._disconnected_at = None

    def set_status_callback(self, callback):
        self._status_callback = callback

    def _status(self, status, text):
        if self._status_callback is not None:
            self._status_callback(status, text)

    async def start(self):
        if self._runner is not None or self._closing:
            raise RuntimeError("GStreamer session is single-use")
        self.gst = self._preflight()
        self._runner = asyncio.current_task()
        original_delay = self.network.reconnect_delay_s
        delay = original_delay
        while not self._closing:
            joined_at = None
            try:
                self._status("connecting", "正在连接信令服务器")
                await self.signaling.connect()
                joined = await self.signaling.join(
                    self.room, session=self.publication_session
                )
                joined_at = time.monotonic()
                self._status("joined", "信令认证与房间加入已确认")
                await self._joined(joined)
                await self._listen()
            except (asyncio.CancelledError, ConfigError):
                raise
            except Exception as error:  # noqa: BLE001 - sanitize reconnect diagnostics
                logger.warning(
                    "GStreamer media connection ended (%s): %s",
                    type(error).__name__,
                    str(error)
                    if isinstance(error, MediaError)
                    else "signaling or runtime failure",
                )
                self._status("error", "H.264 媒体连接失败，等待重连")
            finally:
                try:
                    self._drop_peer()
                finally:
                    await self.signaling.close()
                    self._status("disconnected", "H.264 媒体已断开")
            if joined_at is not None and time.monotonic() - joined_at >= 30:
                delay = original_delay
            await asyncio.sleep(delay)
            delay = min(max(30.0, original_delay), delay * 2)

    async def close(self):
        self._closing = True
        if (
            self._runner is not None
            and self._runner != asyncio.current_task()
            and not self._runner.done()
        ):
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
        self._drop_peer()
        await self.signaling.close()

    async def _listen(self):
        receive = asyncio.create_task(
            self.signaling.recv(), name="gst-signaling-receive"
        )
        try:
            while True:
                events, _ = await asyncio.wait(
                    {receive}, timeout=0.01 if self.peer is not None else None
                )
                if events:
                    message = receive.result()
                    # No second websocket read until processing the first message.
                    await self._message(message)
                    receive = asyncio.create_task(
                        self.signaling.recv(), name="gst-signaling-receive"
                    )
                if self.peer is not None:
                    await self._tick()
        finally:
            receive.cancel()
            await asyncio.gather(receive, return_exceptions=True)

    def _new_peer(self, peer_id, generation):
        self._drop_peer()
        peer = Peer(self.gst, self.network, latency_ms=self._latency_ms)
        self.peer, self.peer_id, self.generation = peer, peer_id, generation
        self._connection_started = time.monotonic()
        return peer

    def _drop_peer(self):
        peer, peer_id = self.peer, self.peer_id
        self.peer = self.peer_id = self.generation = None
        self._offer_mids = ()
        self._send_candidates = False
        self._connection_state = self._disconnected_at = None
        if peer is not None:
            try:
                self._invalidate_peer(peer_id)
            finally:
                peer.close()

    def _invalidate_peer(self, peer_id):
        pass

    def _envelope(self, kind, **values):
        return {
            "type": kind,
            "to": self.peer_id,
            "media": PROTOCOL,
            "generation": self.generation,
            **values,
        }

    def _matches(self, message):
        return (
            self.peer is not None
            and message.get("from") == self.peer_id
            and message.get("media") == PROTOCOL
            and message.get("generation") == self.generation
        )

    async def _message(self, message):
        kind = message["type"]
        if kind == "new_peer":
            await self._new_member(message)
        elif kind == "peer_left":
            peer_id = message.get("id")
            if peer_id == self.peer_id:
                self._drop_peer()
                self._status("peer_left", "媒体对端已离开")
            self._member_left(peer_id)
        elif kind == "candidate" and self._matches(message):
            self.peer.add_remote_candidate(
                message.get("sdpMLineIndex"), message.get("candidate")
            )
        elif kind in {"offer", "answer"}:
            await self._description_message(message)

    def _member_left(self, peer_id):
        pass

    async def _tick(self):
        peer = self.peer
        state = peer.tick()
        now = time.monotonic()
        if state != self._connection_state:
            self._connection_state = state
            self._disconnected_at = now if state == "disconnected" else None
            if state == "connected":
                self._status("connected", "H.264 WebRTC 已连接")
        if (
            state in {"failed", "closed"}
            or (state in {"new", "connecting"} and now - self._connection_started > 15)
            or (self._disconnected_at is not None and now - self._disconnected_at > 4)
        ):
            raise MediaError("WebRTC connection timed out or failed")
        if self._send_candidates:
            for index, candidate in peer.local_candidates():
                await self.signaling.send(
                    self._envelope(
                        "candidate", sdpMLineIndex=index, candidate=candidate
                    )
                )
        await self._media_tick(peer)


class GStreamerPublisher(_Session):
    def __init__(
        self,
        room,
        network,
        credentials,
        *,
        publication_session,
        cameras,
        bitrate_kbps=750,
        latency_ms=50,
        stale_frame_ms=500,
    ):
        super().__init__(
            room, network, credentials, publication_session=publication_session
        )
        self._cameras = tuple(cameras)
        self._bitrate_kbps = bitrate_kbps
        self._latency_ms = latency_ms
        self._stale_frame_ms = stale_frame_ms

    def _preflight(self):
        if not 1 <= len(self._cameras) <= 4 or len(
            {camera.name for camera in self._cameras}
        ) != len(self._cameras):
            raise ConfigError(
                "GStreamer publisher requires one to four uniquely named cameras"
            )
        if not 1 <= self._bitrate_kbps <= 100_000 or not 0 <= self._latency_ms <= 5000:
            raise ConfigError("invalid GStreamer bitrate or latency")
        return check_sender_config(self.network, self.credentials, self._cameras)

    async def _joined(self, message):
        for peer_id in message["peers"]:
            await self._new_member(
                {"id": peer_id, "role": message.get("peer_roles", {}).get(peer_id)}
            )

    async def _new_member(self, message):
        peer_id = message.get("id")
        if (
            message.get("role") not in {"driving", "viewer"}
            or not isinstance(peer_id, str)
            or self.peer is not None
        ):
            return
        from .sender import build_sender

        peer = self._new_peer(peer_id, uuid4().hex)
        clock = PublisherClock()

        def track_state(view, streaming):
            if not streaming:
                clock.invalidate(view)

        def reply(probe, now_ns):
            response = clock.reply(probe, now_ns)
            if response is not None and self.peer is peer:
                peer.send_clock(response)

        with thread_context(peer.context):
            peer.media = build_sender(
                self.gst,
                peer.pipeline,
                peer.webrtc,
                self._cameras,
                on_capture=clock.record,
                on_track_state=track_state,
                bitrate_kbps=self._bitrate_kbps,
                stale_frame_ms=self._stale_frame_ms,
            )
            peer.start()
            peer.make_clock_channel(reply)

    async def _media_tick(self, peer):
        peer.media.tick()
        if self._send_candidates or not peer.media.ready():
            return
        offer = await peer.description("offer")
        self._offer_mids = video_mids(parse_sdp(self.gst, offer), "sendonly")
        if len(self._offer_mids) != len(peer.media.views):
            raise MediaError("GStreamer offered the wrong number of camera tracks")
        mapping = dict(zip(self._offer_mids, peer.media.views, strict=True))
        await peer.set_description("local", "offer", offer)
        await self.signaling.send(
            self._envelope("offer", sdp=offer, views_by_mid=mapping)
        )
        self._send_candidates = True

    async def _description_message(self, message):
        if message["type"] != "answer" or not self._matches(message):
            return
        answer = message.get("sdp")
        if video_mids(parse_sdp(self.gst, answer), "recvonly") != self._offer_mids:
            raise MediaError("GStreamer answer does not match offered video MIDs")
        await self.peer.set_description("remote", "answer", answer)


class GStreamerReceiver(_Session):
    def __init__(
        self,
        room,
        network,
        credentials,
        *,
        views=VIEWS,
        video_policy=None,
        latency_ms=50,
    ):
        super().__init__(room, network, credentials)
        self._views = frozenset(views)
        self._policy = video_policy or VideoSafetySettings()
        self._latency_ms = latency_ms
        self._publishers = {}
        self._frame_callback = None
        self._capture_time = False
        self._invalidate_callback = None
        self._track_invalidate_callback = None
        self._clock = None

    def _preflight(self):
        if (
            not self._views
            or not self._views.issubset(VIEWS)
            or not 0 <= self._latency_ms <= 5000
        ):
            raise ConfigError("invalid GStreamer receiver views or latency")
        return check_receiver_config(self.network, self.credentials)

    def on_frame(self, callback, *, include_capture_time=False):
        self._frame_callback = callback
        self._capture_time = include_capture_time

    def on_invalidate(self, callback):
        self._invalidate_callback = callback

    def on_track_invalidate(self, callback):
        self._track_invalidate_callback = callback

    async def _joined(self, message):
        self._publishers.clear()
        for peer_id in message["peers"]:
            await self._new_member(
                {
                    "id": peer_id,
                    "role": message.get("peer_roles", {}).get(peer_id),
                    "source": message.get("peer_sources", {}).get(peer_id),
                }
            )
        if not self._publishers:
            self._status("waiting_peer", "等待车端连接")

    async def _new_member(self, message):
        if message.get("role") != "vehicle":
            return
        peer_id = message.get("id")
        self._publishers[peer_id] = VideoSource.from_message(
            peer_id, message.get("source")
        )
        self._status("peer_joined", "车端在线，等待 H.264 视频")

    def _member_left(self, peer_id):
        self._publishers.pop(peer_id, None)

    def _invalidate_peer(self, peer_id):
        self._clock = None
        source = self._publishers.get(peer_id)
        if source is not None and self._invalidate_callback is not None:
            self._invalidate_callback(source)

    async def _description_message(self, message):
        if message["type"] != "offer" or message.get("media") != PROTOCOL:
            return
        from .receiver import build_receiver

        peer_id = message.get("from")
        generation = message.get("generation")
        source = self._publishers.get(peer_id)
        if (
            source is None
            or not isinstance(generation, str)
            or not _GENERATION.fullmatch(generation)
        ):
            return
        if self._matches(message):
            return
        offer = message.get("sdp")
        mapping = validate_offer(
            self.gst, offer, message.get("views_by_mid"), self._views
        )
        self._status("receiving_offer", "正在协商 H.264 视频")
        peer = self._new_peer(peer_id, generation)
        clock = self._clock = ReceiverClock()
        first_frame = True

        def frame(view, pixels, rtp_timestamp, received_at_ns):
            nonlocal first_frame
            if self.peer is not peer:
                return
            if self._frame_callback is not None:
                if self._capture_time:
                    captured_at = clock.capture_time(
                        view, rtp_timestamp, max(time.monotonic_ns(), received_at_ns)
                    )
                    self._frame_callback(view, pixels, source, captured_at)
                else:
                    self._frame_callback(view, pixels, source)
            if first_frame:
                first_frame = False
                self._status("receiving", "H.264 首帧已到达")

        def track_state(view, streaming):
            if self.peer is peer and not streaming:
                clock.invalidate(view)
                if self._track_invalidate_callback is not None:
                    self._track_invalidate_callback(view, source)

        def receive_clock(reply, now_ns):
            def accept():
                if self.peer is peer:
                    clock.accept(reply, now_ns)

            if not peer.loop.is_closed():
                peer.loop.call_soon_threadsafe(accept)

        with thread_context(peer.context):
            peer.media = build_receiver(
                self.gst,
                peer.pipeline,
                peer.webrtc,
                mapping,
                on_frame=frame,
                on_track_state=track_state,
                stale_frame_ms=self._policy.stale_frame_ms,
            )
            peer.accept_clock_channel(receive_clock)
            peer.start()
        await peer.set_description("remote", "offer", offer)
        answer = await peer.description("answer")
        if video_mids(parse_sdp(self.gst, answer), "recvonly") != tuple(mapping):
            raise MediaError("local GStreamer answer rejected a required H.264 track")
        await peer.set_description("local", "answer", answer)
        await self.signaling.send(self._envelope("answer", sdp=answer))
        self._send_candidates = True

    async def _media_tick(self, peer):
        if peer.can_send_clock():
            probe = self._clock.probe(time.monotonic_ns())
            if probe is not None:
                peer.send_clock(probe)
