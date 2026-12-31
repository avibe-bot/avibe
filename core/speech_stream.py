"""Speech sent while it is still being made: the events of avibe.bot, and the same ones from this host to its page.

``audio`` with ``seq`` from 0 without a gap and the sound, then exactly one last event: ``done`` with the total, or
``abort`` with a code. The contract is avibe.bot's ("Streamed speech", ``POST /v1/audio/speech``). Whoever gets neither of
the last ones has a broken piece, however the connection ended.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any, AsyncIterator

CONTENT_TYPE = "text/event-stream"
MEDIA_TYPE = f"{CONTENT_TYPE}; profile=avibe-speech-v1"
#: The most sound one event may hold. avibe.bot sends at most 2,880 bytes.
_MAX_SOUND = 9_600


def event(name: str, **data: Any) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def sound(seq: int, mp3: bytes) -> bytes:
    return event("audio", seq=seq, mp3_b64=base64.b64encode(mp3).decode("ascii"))


async def sounds(lines: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The MP3 out of the lines of a stream, as it comes. Anything but a whole stream that says ``done`` is a ``ValueError``."""
    name, seq, total = b"", 0, 0
    async for line in lines:
        if line.startswith(b"event: "):
            name = line[7:].strip()
        if not line.startswith(b"data: "):
            continue
        try:
            data = json.loads(line[6:])
            if name == b"done" and data["total_bytes"] == total > 0:
                return
            if name != b"audio" or data["seq"] != seq:
                raise ValueError(name)
            mp3 = base64.b64decode(data["mp3_b64"], validate=True)
        except (ValueError, TypeError, KeyError, binascii.Error, RecursionError) as error:
            raise ValueError("voice_upstream_unavailable" if name == b"abort" else "invalid_audio") from error
        if not 0 < len(mp3) <= _MAX_SOUND or not seq and not mp3.startswith((b"ID3", b"\xff")):
            raise ValueError("invalid_audio")
        seq, total = seq + 1, total + len(mp3)
        yield mp3
    raise ValueError("voice_upstream_unavailable")
