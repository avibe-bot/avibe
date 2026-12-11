"""The two libopus calls the device voice path needs, over ctypes.

The library is never searched for: the host hands over the absolute path of the copy it downloaded
and verified (``vibe.voice_codec``), so a library elsewhere on the machine is never loaded.
"""
from __future__ import annotations

import ctypes

OK = 0
APPLICATION_VOIP = 2048
SET_BITRATE_REQUEST = 4002
GET_BITRATE_REQUEST = 4003
RESET_STATE = 4028
_MAX_PACKET = 4000


class OpusError(ValueError):
    """libopus refused a call; the code stays inside the device process."""


class Library:
    def __init__(self, path: str):
        lib = ctypes.CDLL(path)
        int_p = ctypes.POINTER(ctypes.c_int)
        lib.opus_decoder_create.argtypes = (ctypes.c_int32, ctypes.c_int, int_p)
        lib.opus_decoder_create.restype = ctypes.c_void_p
        lib.opus_decode.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                    ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int)
        lib.opus_decode.restype = ctypes.c_int
        lib.opus_decoder_destroy.argtypes = (ctypes.c_void_p,)
        lib.opus_decoder_ctl.argtypes = (ctypes.c_void_p, ctypes.c_int)
        lib.opus_decoder_ctl.restype = ctypes.c_int
        lib.opus_encoder_create.argtypes = (ctypes.c_int32, ctypes.c_int, ctypes.c_int, int_p)
        lib.opus_encoder_create.restype = ctypes.c_void_p
        lib.opus_encode.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                    ctypes.c_char_p, ctypes.c_int32)
        lib.opus_encode.restype = ctypes.c_int32
        # Variadic: only the fixed arguments are declared, so ctypes passes the rest the variadic
        # way (required on Apple silicon, where variadic arguments go on the stack).
        lib.opus_encoder_ctl.argtypes = (ctypes.c_void_p, ctypes.c_int)
        lib.opus_encoder_ctl.restype = ctypes.c_int
        lib.opus_encoder_destroy.argtypes = (ctypes.c_void_p,)
        self.lib = lib


def _created(handle, error: ctypes.c_int) -> int:
    if error.value != OK or not handle:
        raise OpusError(f"opus_create_{error.value}")
    return handle


class Decoder:
    def __init__(self, library: Library, rate: int, channels: int):
        error = ctypes.c_int()
        self._lib = library.lib
        self._channels = channels
        self._state = _created(self._lib.opus_decoder_create(rate, channels, ctypes.byref(error)), error)

    def decode(self, packet: bytes, frame_size: int) -> bytes:
        pcm = (ctypes.c_int16 * (frame_size * self._channels))()
        count = self._lib.opus_decode(self._state, packet, len(packet), pcm, frame_size, 0)
        if count < 0:
            raise OpusError(f"opus_decode_{count}")
        return bytes(pcm)[: count * self._channels * 2]

    def reset_state(self) -> None:
        result = self._lib.opus_decoder_ctl(self._state, RESET_STATE)
        if result != OK:
            raise OpusError(f"opus_ctl_{result}")

    def __del__(self):
        state, self._state = getattr(self, "_state", None), None
        if state:
            self._lib.opus_decoder_destroy(state)


class Encoder:
    def __init__(self, library: Library, rate: int, channels: int, application: int, bitrate: int):
        error = ctypes.c_int()
        self._lib = library.lib
        self._channels = channels
        self._state = _created(self._lib.opus_encoder_create(rate, channels, application, ctypes.byref(error)), error)
        result = self._lib.opus_encoder_ctl(self._state, SET_BITRATE_REQUEST, ctypes.c_int32(bitrate))
        if result != OK:
            raise OpusError(f"opus_ctl_{result}")

    @property
    def bitrate(self) -> int:
        value = ctypes.c_int32()
        result = self._lib.opus_encoder_ctl(self._state, GET_BITRATE_REQUEST, ctypes.byref(value))
        if result != OK:
            raise OpusError(f"opus_ctl_{result}")
        return value.value

    def encode(self, pcm: bytes, frame_size: int) -> bytes:
        if len(pcm) != frame_size * self._channels * 2:
            raise OpusError("opus_frame_size")
        samples = (ctypes.c_int16 * (frame_size * self._channels)).from_buffer_copy(pcm)
        out = ctypes.create_string_buffer(_MAX_PACKET)
        count = self._lib.opus_encode(self._state, samples, frame_size, out, _MAX_PACKET)
        if count < 0:
            raise OpusError(f"opus_encode_{count}")
        return out.raw[:count]

    def reset_state(self) -> None:
        result = self._lib.opus_encoder_ctl(self._state, RESET_STATE)
        if result != OK:
            raise OpusError(f"opus_ctl_{result}")

    def __del__(self):
        state, self._state = getattr(self, "_state", None), None
        if state:
            self._lib.opus_encoder_destroy(state)
