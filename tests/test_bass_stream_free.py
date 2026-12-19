"""Stopping playback must free the BASS channel, not just stop it.

Regression: every voice note leaked its decode stream and Tempo channel
(stop() only), so handles, buffers and open temp files accumulated for as
long as WinZapp stayed open.
"""

from core.bass_stream import free_bass_channel


class _Channel:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def stop(self):
        self.calls.append("stop")
        if self.fail:
            raise RuntimeError("invalid handle")

    def free(self):
        self.calls.append("free")
        if self.fail:
            raise RuntimeError("invalid handle")


def test_free_stops_then_frees():
    channel = _Channel()
    free_bass_channel(channel)
    assert channel.calls == ["stop", "free"]


def test_free_tolerates_none_missing_free_and_dead_handles():
    free_bass_channel(None)

    class _NoFree:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    no_free = _NoFree()
    free_bass_channel(no_free)
    assert no_free.stopped

    dead = _Channel(fail=True)
    free_bass_channel(dead)  # must not raise
    assert dead.calls == ["stop", "free"]
