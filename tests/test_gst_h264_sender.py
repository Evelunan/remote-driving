"""Native VA-API sender track isolation without opening a real camera."""

import asyncio
import os
import time
from dataclasses import replace

import pytest
from rd_core.async_compat import async_timeout
from rd_core.configuration import ConfigError
from rd_core.settings import CameraSettings, ClientNetworkSettings
from rd_gst_media.gst import load_gst
from rd_gst_media.peer import Peer, common_preflight, parse_sdp, video_mids
from rd_gst_media.sender import build_sender


def _avc_nal_types(data, length_size):
    """Inspect NAL headers in one length-prefixed H.264 access unit."""
    offset = 0
    while offset + length_size < len(data):
        length = int.from_bytes(data[offset : offset + length_size], "big")
        offset += length_size
        if length == 0 or offset + length > len(data):
            return
        yield data[offset] & 0x1F
        offset += length


@pytest.mark.asyncio
async def test_native_h264_remote_pli_and_unavailable_camera_recovery(
    tmp_path,
    monkeypatch,
):
    network = ClientNetworkSettings()
    tx = rx = None
    try:
        gst = load_gst()
        common_preflight(gst, network)
        tx, rx = (Peer(gst, network, latency_ms=50) for _ in range(2))
        front = CameraSettings(source="synthetic", width=320, height=240, fps=20)
        left = replace(front, name="left", source=str(tmp_path / "missing-video"))
        frames = {"front": [], "left": []}
        states = []
        tx.media = build_sender(
            gst,
            tx.pipeline,
            tx.webrtc,
            (front, left),
            on_capture=lambda view, rtp, _: frames[view].append(rtp),
            on_track_state=lambda view, streaming: states.append((view, streaming)),
        )
    except ConfigError as error:
        for peer in (tx, rx):
            if peer is not None:
                peer.close()
        if os.environ.get("RD_TEST_REQUIRE_GSTREAMER") == "1":
            raise
        pytest.skip(str(error))

    Gst = gst.Gst
    received = {"front": 0, "left": 0}
    sinks_by_mid = {}

    # Leave a large gap between autonomous IDRs so one after the PLI cannot
    # be mistaken for a regularly scheduled keyframe.
    front_track = tx.media.tracks[0]
    build_front = front_track._camera_bin

    def build_front_long_gop():
        branch = build_front()
        branch.get_by_name(
            f"h264_capture_0_{front_track.attempt}_encoder"
        ).set_property("keyframe-period", 1200)
        return branch

    monkeypatch.setattr(front_track, "_camera_bin", build_front_long_gop)

    def link_receiver(_webrtc, pad):
        mid = pad.get_property("transceiver").get_property("mid")
        pad.link(sinks_by_mid[mid].get_static_pad("sink"))

    rx.webrtc.connect("pad-added", link_receiver)

    async def pump_until(predicate):
        async with async_timeout(8):
            while not predicate():
                tx.tick()
                rx.tick()
                tx.media.tick()
                for origin, destination in ((tx, rx), (rx, tx)):
                    for index, candidate in origin.local_candidates():
                        destination.add_remote_candidate(index, candidate)
                await asyncio.sleep(0.01)

    try:
        tx.start()
        tx.make_clock_channel(lambda *_: None)
        await pump_until(tx.media.ready)
        assert ("left", False) in states and ("front", True) in states
        offer = await tx.description("offer")
        assert offer.count("profile-level-id=") == 2
        mids = video_mids(parse_sdp(gst, offer), "sendonly")
        assert len(mids) == len(tx.media.views) == 2
        for mid, view in zip(mids, tx.media.views, strict=True):
            sink = Gst.ElementFactory.make("fakesink")
            sink.set_property("sync", False)
            sink.set_property("async", False)
            sink.set_property("signal-handoffs", True)

            def handoff(_sink, _buffer, _pad, name=view):
                received[name] += 1

            sink.connect("handoff", handoff)
            rx.pipeline.add(sink)
            sinks_by_mid[mid] = sink
        rx.start()
        await tx.set_description("local", "offer", offer)
        await rx.set_description("remote", "offer", offer)
        answer = await rx.description("answer")
        await rx.set_description("local", "answer", answer)
        await tx.set_description("remote", "answer", answer)
        await pump_until(lambda: received["front"] >= 5 and len(frames["front"]) >= 5)
        assert received["left"] == 0
        assert ("left", True) not in states

        feedback = []
        pictures = []
        rtp_session = tx.webrtc.get_by_name("rtpbin").emit("get-internal-session", 0)
        assert rtp_session is not None

        def on_feedback(_session, packet_type, feedback_type, _, ssrc, _fci):
            if (
                packet_type == gst.GstRtp.RTCPType.PSFB
                and feedback_type == gst.GstRtp.RTCPFBType.PSFB_TYPE_PLI
                and ssrc == front_track.ssrc
            ):
                feedback.append(True)

        def on_picture(pad, info):
            buffer = info.get_buffer()
            delta = buffer.has_flags(Gst.BufferFlags.DELTA_UNIT)
            idr = False
            if not delta:
                caps = pad.get_current_caps().get_structure(0)
                decoder_config = caps.get_value("codec_data")
                length_size = 1 + (decoder_config.extract_dup(4, 1)[0] & 3)
                data = buffer.extract_dup(0, buffer.get_size())
                idr = 5 in _avc_nal_types(data, length_size)
            pictures.append((delta, idr))
            return Gst.PadProbeReturn.OK

        feedback_handler = rtp_session.connect("on-feedback-rtcp", on_feedback)
        encoded = front_track.bin.get_static_pad("src")
        picture_probe = encoded.add_probe(Gst.PadProbeType.BUFFER, on_picture)
        try:
            await pump_until(
                lambda: len(pictures) >= 5 and all(delta for delta, _ in pictures[-5:])
            )
            # Simulate the receiver's loss-recovery request at the RTP output
            # pad. GStreamer sends actual RTCP PLI over the peer connection.
            request = Gst.Structure.from_string(
                f"GstForceKeyUnit,ssrc=(uint){front_track.ssrc},"
                f"payload=(uint){front_track.payload_type},all-headers=(boolean)false"
            )[0]
            first_new_picture = len(pictures)
            front_sink = sinks_by_mid[mids[0]].get_static_pad("sink")
            front_sink.push_event(
                Gst.Event.new_custom(Gst.EventType.CUSTOM_UPSTREAM, request)
            )
            await pump_until(
                lambda: feedback and any(idr for _, idr in pictures[first_new_picture:])
            )
        finally:
            encoded.remove_probe(picture_probe)
            rtp_session.disconnect(feedback_handler)

        # Replace the missing camera with a working source on its next retry.
        # The same payloader, SDP MID and connection must remain in use.
        left_track = tx.media.tracks[1]
        left_track.camera = replace(left, source="synthetic")
        left_track.retry_at = time.monotonic_ns()
        previous = len(frames["front"])
        await pump_until(lambda: received["left"] >= 5 and len(frames["left"]) >= 5)
        assert ("left", True) in states and ("front", False) not in states
        assert len(frames["front"]) > previous
    finally:
        tx.close()
        rx.close()
