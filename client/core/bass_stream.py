"""Release BASS channels instead of only stopping them.

sound_lib streams hold a BASS handle, decoder buffers and the open file
until free() is called; stop() alone leaves all of that alive. Every voice
note played used to leak its decode stream plus its Tempo channel, so a
WinZapp left open all day accumulated handles, buffers and open temp files
that only a restart cleared.
"""


def free_bass_channel(channel) -> None:
    """Stop *channel* and free its BASS handle. Never raises.

    Safe on None, on NullSound-style stand-ins without free(), and on a
    handle already invalidated by a BASS_Free()/BASS_Init() device switch.
    """
    if channel is None:
        return
    try:
        channel.stop()
    except Exception:
        pass
    free = getattr(channel, "free", None)
    if callable(free):
        try:
            free()
        except Exception:
            pass
