import pytest
from rd_core.configuration import ConfigError
from rd_gst_media.gst import load_gst
from rd_gst_media.receiver import RGBFrame, _rgb_frame


@pytest.fixture
def gst():
    try:
        return load_gst()
    except ConfigError as error:
        pytest.skip(str(error))


def test_gst_rgb_frame_removes_row_padding(gst):
    Gst = gst.Gst
    caps = Gst.Caps.from_string("video/x-raw,format=RGB,width=3,height=2")
    first = bytes(range(1, 10))
    second = bytes(range(10, 19))
    # GStreamer aligns a packed RGB row to four bytes by default.
    buffer = Gst.Buffer.new_wrapped(first + b"xyz" + second + b"xyz")
    sample = Gst.Sample.new(buffer, caps, None, None)
    assert _rgb_frame(gst, sample) == RGBFrame(3, 2, 9, first + second)


def test_gst_rgb_frame_rejects_incomplete_pixels(gst):
    Gst = gst.Gst
    caps = Gst.Caps.from_string("video/x-raw,format=RGB,width=3,height=2")
    buffer = Gst.Buffer.new_wrapped(bytes(20))
    sample = Gst.Sample.new(buffer, caps, None, None)
    assert _rgb_frame(gst, sample) is None
