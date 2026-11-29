from .frame_buffer import Frame, FrameBuffer

__all__ = ["Frame", "FrameBuffer", "WebRTCReceiver"]


def __getattr__(name):
    if name == "WebRTCReceiver":
        from .webrtc_reciver import WebRTCReceiver

        return WebRTCReceiver
    raise AttributeError(name)
