from types import SimpleNamespace

import pytest
from rd_webrtc import video_timing as timing


class Clock:
    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return round(self.now * 1e9)


def receiver(name, origin):
    item = SimpleNamespace(track=SimpleNamespace(id=name))
    item._RTCRtpReceiver__timestamp_mapper = SimpleNamespace(_origin=origin)
    return item


def reply(clock, timer, *, sent, remote_received, remote_sent, anchors=()):
    timer.pending = round(sent * 1e9)
    message = timing.REPLY.pack(
        timer.pending,
        round(remote_received * 1e9),
        round(remote_sent * 1e9),
    ) + b"".join(timing.ANCHOR.pack(*anchor) for anchor in anchors)
    timer._reply(message)


@pytest.mark.asyncio
async def test_publisher_drops_frames_which_expire_during_encoding(monkeypatch):
    clock = Clock(10.0)
    monkeypatch.setattr(timing, "time", clock)
    frames = [
        SimpleNamespace(timestamp=value) for value in (100, 200, 300, 400)
    ]

    async def encode(codec):
        return frames.pop(0)

    sender = SimpleNamespace(
        _next_encoded_frame=encode,
        _RTCRtpSender__rtp_timestamp=0,
        _RTCRtpSender__force_keyframe=False,
    )
    track = SimpleNamespace(
        id="front",
        source=SimpleNamespace(max_age_s=0.1),
        capture_origin=9.0,
        last_captured_at=9.8,
    )
    publisher = timing.PublisherTiming.__new__(timing.PublisherTiming)
    publisher.origins, publisher.expired_frames = {}, 0
    publisher.bind(sender, track)

    assert await sender._next_encoded_frame(None) is None
    assert publisher.expired_frames == 1
    assert sender._RTCRtpSender__force_keyframe

    track.last_captured_at = 9.95
    assert (await sender._next_encoded_frame(None)).timestamp == 200
    sender._RTCRtpSender__rtp_timestamp = 1200
    assert (await sender._next_encoded_frame(None)).timestamp == 300
    assert publisher.origins[0] == (1000, 9.0)

    track.last_captured_at = 9.0
    assert await sender._next_encoded_frame(None) is None
    assert publisher.expired_frames == 2


def test_four_timestamp_clock_matches_rebased_pts_through_wrap(monkeypatch):
    clock = Clock(100.04)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 101
    reply(
        clock,
        timer,
        sent=100.0,
        remote_received=500.010,
        remote_sent=500.012,
        anchors=((0, 900), (1, 40_000)),
    )

    # Both tracks lost their first frame. Only front has wrapped since.
    front = timer.capture_estimate(receiver("front", -10_000), 1_900)
    back = timer.capture_estimate(receiver("back", 10_000), 12_000)
    assert front.estimated_at == pytest.approx(99.921)
    assert back.estimated_at == pytest.approx(99.821)
    assert front.uncertainty_s == pytest.approx(0.019)
    assert timer.capture_estimate(receiver("left", 0), 0) is None
    assert timer.capture_time(
        receiver("back", 10_000), 12_000, conservative=True
    ) == pytest.approx(99.802)


def test_high_rtt_refreshes_sync_without_replacing_a_good_model(monkeypatch):
    clock = Clock(20.010)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 100
    reply(
        clock,
        timer,
        sent=20.0,
        remote_received=120.005,
        remote_sent=120.005,
        anchors=((0, 90_000),),
    )
    clock.now = 20.25
    reply(
        clock,
        timer,
        sent=20.1,
        remote_received=120.11,
        remote_sent=120.11,
        anchors=((0, 99_000),),
    )
    assert timer.model.intercept == pytest.approx(-100)
    assert timer.model.minimum_rtt_s == pytest.approx(0.010)
    assert timer.model.updated_at == pytest.approx(20.010)
    assert timer.anchors["front"] == (99_000, 120.11)
    assert timer.diagnostics()["status"] == "ready"
    assert timer.diagnostics()["sync_age_ms"] == pytest.approx(0)
    assert timer.diagnostics()["model_age_ms"] == pytest.approx(240)
    estimate = timer.capture_estimate(receiver("front", 0), 99_000)
    assert estimate is not None
    assert estimate.earliest_at <= 20.11 <= estimate.latest_at

    clock.now += timing.SYNC_TTL + 0.01
    assert timer.capture_estimate(receiver("front", 0), 0) is None
    timer._reply(
        timing.REPLY.pack(round(20.1e9), round(120.11e9), round(120.11e9))
    )
    assert timer.capture_estimate(receiver("front", 0), 0) is None


def test_low_rtt_window_fits_clock_drift_and_rejects_queueing(monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 10_000
    slope, offset = 1.0001, -900.0

    for remote in (1000.0, 1005.0, 1010.0):
        local = slope * remote + offset
        clock.now = local + 0.005
        reply(
            clock,
            timer,
            sent=local - 0.005,
            remote_received=remote,
            remote_sent=remote,
            anchors=((0, 1_000_000),),
        )

    # This sample spent much longer in the reverse path. Its midpoint is biased,
    # so it must not influence the low-RTT fit.
    remote = 1012.5
    local = slope * remote + offset
    clock.now = local + 0.080
    reply(
        clock,
        timer,
        sent=local - 0.001,
        remote_received=remote,
        remote_sent=remote,
        anchors=((0, 1_045_000),),
    )

    remote = 1015.0
    local = slope * remote + offset
    clock.now = local + 0.005
    reply(
        clock,
        timer,
        sent=local - 0.005,
        remote_received=remote,
        remote_sent=remote,
        anchors=((0, 1_090_000),),
    )
    assert timer.model.slope == pytest.approx(slope, abs=1e-8)
    assert (timer.model.slope - 1) * 1e6 == pytest.approx(100, abs=0.01)
    assert timer.model.minimum_rtt_s == pytest.approx(0.010)
    diagnostics = timer.diagnostics(clock.now)
    assert diagnostics["status"] == "ready"
    assert diagnostics["samples"] == 5
    assert diagnostics["selected_samples"] == 4
    assert diagnostics["minimum_rtt_ms"] == pytest.approx(10)
    assert diagnostics["drift_ppm"] == pytest.approx(100, abs=0.01)

    # The latest RTP anchor is at remote=1015.0. This frame was captured 100 ms
    # earlier, and its known local truth remains inside the reported interval.
    estimate = timer.capture_estimate(receiver("front", 0), 1_081_000)
    truth = slope * 1014.9 + offset
    assert estimate.estimated_at == pytest.approx(truth, abs=1e-7)
    assert estimate.earliest_at <= truth <= estimate.latest_at
    assert estimate.drift_ppm == pytest.approx(100, abs=0.01)


def test_path_asymmetry_is_reported_as_uncertainty(monkeypatch):
    clock = Clock(100.039)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 200
    # Remote clock is local+400 s. Forward delay is 1 ms and reverse delay 39 ms.
    reply(
        clock,
        timer,
        sent=99.999,
        remote_received=500.0,
        remote_sent=500.0,
        anchors=((0, 90_000),),
    )
    estimate = timer.capture_estimate(receiver("front", 0), 90_000)
    assert estimate.estimated_at == pytest.approx(100.019)
    assert estimate.uncertainty_s == pytest.approx(0.020)
    assert estimate.earliest_at <= 100.0 <= estimate.latest_at


def test_future_midpoint_is_clipped_when_its_interval_overlaps_now(monkeypatch):
    clock = Clock(100.0)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 200
    reply(
        clock,
        timer,
        sent=99.96,
        remote_received=500.0,
        remote_sent=500.0,
        anchors=((0, 90_000),),
    )

    clock.now = 100.01
    estimate = timer.capture_estimate(receiver("front", 0), 93_150)
    assert estimate is not None
    assert estimate.earliest_at == pytest.approx(99.995)
    assert estimate.latest_at == pytest.approx(clock.now)
    assert estimate.estimated_at == pytest.approx(100.0025)
    assert estimate.uncertainty_s == pytest.approx(0.007505)

    # An interval which is wholly after decode is still invalid RTP timing.
    assert timer.capture_estimate(receiver("front", 0), 95_400) is None


def test_diagnostics_report_rejected_and_stale_probes(monkeypatch):
    clock = Clock(10.2)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 100
    reply(
        clock,
        timer,
        sent=9.0,
        remote_received=110.1,
        remote_sent=110.1,
    )
    assert timer.diagnostics()["status"] == "calibrating"
    assert timer.diagnostics()["rejected_probes"] == 1

    clock.now = 11.01
    reply(
        clock,
        timer,
        sent=11.0,
        remote_received=111.005,
        remote_sent=111.005,
    )
    assert timer.diagnostics()["status"] == "ready"
    clock.now += timing.SYNC_TTL + 0.01
    assert timer.diagnostics()["status"] == "stale"


def test_exceptionally_low_rtt_does_not_starve_normal_followups(monkeypatch):
    clock = Clock(0)
    monkeypatch.setattr(timing, "time", clock)
    timer = timing.ReceiverTiming()
    timer.channel = SimpleNamespace(
        readyState="open", bufferedAmount=0, send=lambda _: None
    )
    timer.next_probe = 1000
    for remote, half_rtt in (
        (200.0, 0.0001),
        (206.0, 0.004),
        (212.0, 0.004),
        (218.0, 0.004),
        (224.0, 0.004),
    ):
        local = remote - 100
        clock.now = local + half_rtt
        reply(
            clock,
            timer,
            sent=local - half_rtt,
            remote_received=remote,
            remote_sent=remote,
            anchors=((0, 90_000),),
        )
    diagnostics = timer.diagnostics()
    assert diagnostics["status"] == "ready"
    assert diagnostics["selected_samples"] == 1
    assert diagnostics["sync_age_ms"] == pytest.approx(0)
    assert diagnostics["model_age_ms"] == pytest.approx(24_003.9)
    estimate = timer.capture_estimate(receiver("front", 0), 90_000)
    assert estimate is not None
    assert estimate.earliest_at <= 124 <= estimate.latest_at


def test_probe_bootstrap_timeout_and_malformed_reply(monkeypatch):
    clock = Clock(10.0)
    monkeypatch.setattr(timing, "time", clock)
    sent = []
    timer = timing.ReceiverTiming()
    channel = SimpleNamespace(
        label=timing.CHANNEL,
        readyState="open",
        bufferedAmount=0,
        send=sent.append,
        on=lambda *_: None,
    )
    timer.attach(channel)
    assert timer.capture_estimate(receiver("front", 0), 0) is None
    assert len(sent) == 1 and timer.pending == round(10e9)
    timer._reply(b"bad")
    assert timer.pending == round(10e9)

    clock.now += timing.PROBE_TIMEOUT_S + 0.01
    timer.capture_estimate(receiver("front", 0), 0)
    assert len(sent) == 2 and timer.pending == round(clock.now * 1e9)
