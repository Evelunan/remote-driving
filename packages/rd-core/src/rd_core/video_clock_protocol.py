"""Wire constants for the unreliable RD video capture clock data channel."""

import struct

CHANNEL = "rd-video-clock-v1"
VIEWS = ("front", "back", "left", "right")
RATE = 90_000
MASK = (1 << 32) - 1
PROBE = struct.Struct("!Q")
ANCHOR = struct.Struct("!BI")  # view index, RTP clock at the instant of reply
SYNC_TTL = 5.0
MAX_PROBE_ERROR_S = 0.050
