import asyncio
import threading
from collections import Counter
from types import SimpleNamespace

import pytest
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcrtpreceiver import RemoteStreamTrack


@pytest.mark.asyncio
async def test_stalled_loop_delivers_latest_with_one_notification():
    from rd_webrtc.receive_decoder import LatestOutput

    trace = SimpleNamespace(lock=threading.Lock(), counts=Counter())
    output = LatestOutput(trace)
    loop = asyncio.get_running_loop()
    output.offer(-1, (None, None, None, None, 0))
    await asyncio.sleep(0)
    assert output.qsize() == 1

    def produce():
        for serial in range(100):
            output.offer(serial, (None, None, None, None, serial))
        loop.call_soon_threadsafe(ready.set)

    ready = asyncio.Event()
    thread = threading.Thread(target=produce)
    thread.start()
    thread.join(1)  # Deliberately stall the receiving loop.
    assert not thread.is_alive()
    pending, notices = output.pending_stats(100)
    assert pending == [1, 1, 1] and notices[0:2] == [1, 1]
    assert trace.counts["pending_overwrite"] == 99
    await asyncio.wait_for(ready.wait(), 1)
    assert output.get_nowait()[0] == 99
    assert trace.counts["track_overwrite"] == 1
    assert output.empty()


@pytest.mark.asyncio
async def test_close_wakes_consumer_and_discards_late_delivery():
    from rd_webrtc.receive_decoder import LatestOutput

    track = RemoteStreamTrack("video")
    trace = SimpleNamespace(lock=threading.Lock(), counts={})
    old = track._queue = LatestOutput(trace)
    consumer = asyncio.create_task(track.recv())
    await asyncio.sleep(0)
    old.offer("stale", (None, None, None, None, 0))
    old.close()
    old.offer("later", (None, None, None, None, 0))
    with pytest.raises(MediaStreamError):
        await asyncio.wait_for(consumer, 1)
    fresh = RemoteStreamTrack("video")
    fresh._queue = LatestOutput(trace)
    fresh._queue.offer("fresh", (None, None, None, None, 1))
    assert (await asyncio.wait_for(fresh.recv(), 1))[0] == "fresh"
    assert old.empty()
