"""Fixed CoreS3 Opus clock and bounded WAV conversion."""
from __future__ import annotations

import audioop
import io
import struct
import wave

HEADER = struct.Struct("!HHIII")
FRAME_BYTES = 1920


def pack_audio(opus: bytes, timestamp: int = 0) -> bytes:
    if not 0 < len(opus) <= 8192:
        raise ValueError("invalid_packet")
    return HEADER.pack(2, 0, 0, timestamp, len(opus)) + opus


def unpack_audio(data: bytes) -> bytes:
    if len(data) < HEADER.size:
        raise ValueError("invalid_packet")
    version, kind, reserved, _, size = HEADER.unpack_from(data)
    if (version, kind, reserved) != (2, 0, 0) or not 0 < size <= 8192 or len(data) != HEADER.size + size:
        raise ValueError("invalid_packet")
    return data[HEADER.size:]


def wav_bytes(pcm: bytes, rate: int = 16000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(pcm)
    return out.getvalue()


def _library(path: str | None = None):
    """libopus from the copy the host installed and verified for voice hardware, never a search."""
    from . import opus

    if path is None:
        try:
            from core.voice_codec_runtime import verified_library
        except ImportError as exc:
            raise ImportError("opus_unavailable") from exc
        path = verified_library()
    if path is None:
        raise ImportError("opus_unavailable")
    try:
        return opus.Library(str(path))
    except OSError as exc:
        raise ImportError("opus_unavailable") from exc


class Codec:
    def __init__(self, library_path: str | None = None):
        from . import opus

        library = _library(library_path)
        self.decoder = opus.Decoder(library, 16000, 1)
        self.encoder = opus.Encoder(library, 16000, 1, opus.APPLICATION_VOIP, 24000)

    def decode(self, packet: bytes) -> bytes:
        from .opus import OpusError

        try:
            pcm = self.decoder.decode(unpack_audio(packet), 960)
        except OpusError:
            raise ValueError("invalid_opus") from None
        if len(pcm) != FRAME_BYTES:
            raise ValueError("invalid_frame_duration")
        return pcm

    def encode(self, pcm: bytes) -> bytes:
        if len(pcm) != FRAME_BYTES:
            raise ValueError("invalid_frame_duration")
        return pack_audio(self.encoder.encode(pcm, 960))

    def output_frames(self, data: bytes, *, reset: bool = True) -> list[bytes]:
        if len(data) > 2_000_000:
            raise ValueError("audio_too_large")
        with wave.open(io.BytesIO(data), "rb") as audio:
            if (
                audio.getnchannels() != 1 or audio.getsampwidth() != 2
                or audio.getframerate() != 24000 or audio.getcomptype() != "NONE"
                or not 0 < audio.getnframes() <= 24000 * 40
            ):
                raise ValueError("invalid_cloud_wav")
            pcm = audio.readframes(audio.getnframes())
            if len(pcm) != audio.getnframes() * 2:
                raise ValueError("truncated_cloud_wav")
        pcm, _ = audioop.ratecv(pcm, 2, 1, 24000, 16000, None)
        if reset:
            self.encoder.reset_state()
        return [
            self.encode(pcm[offset:offset + FRAME_BYTES].ljust(FRAME_BYTES, b"\0"))
            for offset in range(0, len(pcm), FRAME_BYTES)
        ]

    async def output_stream(self, chunks):
        """Keep both clocks continuous; pad only after verified input exhaustion."""
        self.encoder.reset_state()
        state = None
        tail = bytearray()
        async for chunk in chunks:
            if not chunk or len(chunk) % 2:
                raise ValueError("invalid_audio")
            pcm, state = audioop.ratecv(chunk, 2, 1, 24000, 16000, state)
            tail.extend(pcm)
            complete = len(tail) // FRAME_BYTES * FRAME_BYTES
            for offset in range(0, complete, FRAME_BYTES):
                yield self.encode(tail[offset:offset + FRAME_BYTES])
            del tail[:complete]
        if tail:
            yield self.encode(tail.ljust(FRAME_BYTES, b"\0"))


FRAME_MS = 60
ONSET_FRAMES = 2  # Consecutive frames above the start level begin an utterance.
END_SILENCE_FRAMES = 8  # 0.48 s below the end level ends it.
NO_SPEECH_FRAMES = 84  # 5.04 s without a confirmed start ends the round; nothing is transcribed.
MAX_FRAMES = 167  # 10.02 s of audio at most (preroll included); then it is transcribed as is.
PREROLL_FRAMES = 5  # 300 ms kept before the onset, so the first syllable is not cut.
# Noise floor: 20th percentile of the most recent frames already judged non-speech (1.2 s window),
# trusted from 5 samples on. Until then a conservative initial floor is used, so detection starts
# with the first frame and opening speech never calibrates the floor. The floor only moves on
# non-speech frames and is frozen once speech starts.
FLOOR_INIT, FLOOR_WINDOW, FLOOR_TRUSTED = 50, 20, 5
# Thresholds follow the floor, not absolute levels: devices differ in gain and noise suppression
# (the CoreS3 sends a noise-suppressed stream: floor 3-6, normal speech peaks 586-3290 measured
# 2026-12-10). Start: 3x the floor or 30 above it, at least 40; no upper cap, so a loud steady room
# cannot pass for speech by exceeding a capped level. End: 2x the floor or 15 above it, at least 25,
# never above start. The minimums only keep digital near-silence from counting.
START_MIN, END_MIN = 40, 25
# Fewer frames above the end level than this between onset and the quiet that follows is a click, a knock or the
# speaker's tail after playback, not a word (the shortest Chinese syllable is ~200-250 ms). It is
# dropped and listening continues; nothing is transcribed.
MIN_VOICED_FRAMES = 4
# Speech keeps most frames above the end level between its onset and its end; keystrokes and knocks
# leave most of them at the floor.
VOICED_SHARE = 0.5
# The CoreS3 powers its ADC off after 15 s without reads, and the restart pop at the next
# listen/start (~0.18 s, RMS 9000-12500) is handled by the rules above and below rather than by
# ignoring the first frames, so an immediate short reply ("好") is still heard: three or four pop
# frames are dropped as too short for a word, never become floor (they are above the start level),
# and a pop that does reach STT is refused there and ends the turn as not heard.
# A clip with fewer voiced frames than this (0.48 s) whose transcript comes back empty or refused
# was not heard: the turn ends quietly and listening goes on, the conversation does not fail.
SHORT_CLIP_FRAMES = 8
# A start is confirmed only if energy moved. Normally the quiet preroll already shows the rise. When
# the round opens loud (no quiet frame yet), the first clear change decides: energy falling back to
# under 1/STEADY_RATIO of the loudest frame means it was speech; energy rising to STEADY_RATIO x the
# quietest frame after CONFIRM_FRAMES of steady level means the steady stretch was the room, which
# then becomes floor samples. Energy steady for STEADY_FRAMES (a fan, a hum) is also the room.
CONFIRM_FRAMES, STEADY_FRAMES, STEADY_RATIO = 6, 25, 2.0


class Utterance:
    """Bounded energy endpoint detector over 60 ms frames of 16 kHz PCM. Every round ends: on quiet
    after speech (``silence``), at MAX_FRAMES (``max``), or with no confirmed speech after
    NO_SPEECH_FRAMES (``no_speech``). ``threshold`` fixes both levels (legacy v1); None adapts.
    ``quiet`` carries the previous round's non-speech samples on the same connection."""

    def __init__(self, threshold: int | None = None, quiet: list[int] | None = None):
        self.fixed = threshold
        self.voiced_frames = 0
        self.quiet: list[int] = list(quiet or [])[-FLOOR_WINDOW:]
        self.frames: list[bytes] = []
        self.preroll: list[bytes] = []
        self.levels: list[int] = []
        self.silence = 0
        self.onset = 0
        self.started = False  # Provisional until confirmed (adaptive only).
        self.confirmed = False
        self.onset_frame: int | None = None
        self.end_frame: int | None = None
        self.onset_at: float | None = None
        self.candidate_end_level = 0  # The end level in force at onset: every end path judges by it.
        self.false_onsets = 0
        self.short_bursts = 0
        self.above = 0  # Pre-onset frames at or above the start level.
        self.floor = self._floor()
        self.start_level, self.end_level = self._thresholds()

    def _floor(self) -> int:
        if len(self.quiet) < FLOOR_TRUSTED:
            return FLOOR_INIT
        return sorted(self.quiet)[len(self.quiet) // 5]

    def _thresholds(self) -> tuple[int, int]:
        if self.fixed is not None:
            return self.fixed, self.fixed
        start = max(START_MIN, 3 * self.floor, self.floor + 30)
        end = min(start, max(END_MIN, 2 * self.floor, self.floor + 15))
        return start, end

    def _learn(self, levels: list[int]) -> None:
        self.quiet = (self.quiet + levels)[-FLOOR_WINDOW:]
        self.floor = self._floor()
        self.start_level, self.end_level = self._thresholds()

    def feed(self, pcm: bytes) -> str | None:
        """Add one 60 ms frame; return why the utterance ended (silence, max, no_speech) or None."""
        import time

        level = audioop.rms(pcm, 2)
        self.levels.append(level)
        if not self.started:
            self.preroll = (self.preroll + [pcm])[-PREROLL_FRAMES:]
            if level >= self.start_level:
                self.onset += 1
                self.above += 1
            else:
                self.onset = 0
                if self.fixed is None:
                    self._learn([level])
            if self.onset < ONSET_FRAMES:
                return "no_speech" if len(self.levels) >= NO_SPEECH_FRAMES else None
            self.started = True
            self.confirmed = self.fixed is not None
            self.onset_frame = len(self.levels) - ONSET_FRAMES
            self.onset_at = time.monotonic()
            self.frames = list(self.preroll)
            self.silence = 0
            self.candidate_end_level = self.end_level
            window = self.levels[max(0, self.onset_frame - PREROLL_FRAMES):]
            self.confirmed = self.confirmed or max(window) >= STEADY_RATIO * max(1, min(window))
            return None
        self.frames.append(pcm)
        if not self.confirmed:
            restarted = self._confirm(level)
            if restarted is not None or not self.started:
                return restarted
        self.silence = 0 if level >= self.candidate_end_level else self.silence + 1
        if self.silence >= END_SILENCE_FRAMES:
            return self._finish(len(self.levels) - END_SILENCE_FRAMES, "silence")
        if self.fixed is None and len(self.levels) - self.onset_frame > STEADY_FRAMES:
            window = self.levels[-STEADY_FRAMES:]
            if min(window) >= self.candidate_end_level and max(window) < STEADY_RATIO * max(1, min(window)):
                # 1.5 s of unchanging energy keeps no speaker going: the room changed (a fan, a hum).
                # What came before it is judged first, by the levels it was captured under; only
                # then does the new room become floor.
                ended = self._finish(len(self.levels) - STEADY_FRAMES, "silence")
                self._learn(window)
                return ended
        if len(self.frames) >= MAX_FRAMES:
            return self._finish(len(self.levels) - self.silence, "max")
        return None

    def _finish(self, end_frame: int, reason: str) -> str | None:
        """The one way a candidate ends, on every path (quiet, steady room, 10 s, wall clock): keep
        it as speech, or drop it (adaptive only) when its start was never confirmed, or it is too
        short or too sparse for words. ``end_frame`` is just past its last voiced frame on every
        path, and it is judged by the end level in force at its onset, never a floor learned later."""
        span = self.levels[self.onset_frame:end_frame]
        voiced = sum(1 for value in span if value >= self.candidate_end_level)
        if self.fixed is None and not self.confirmed:
            self.false_onsets += 1
            return self._drop()
        if self.fixed is None and (voiced < MIN_VOICED_FRAMES or voiced < VOICED_SHARE * len(span)):
            # Too short or too sparse for words (a knock, keystrokes, the speaker's tail).
            self.short_bursts += 1
            return self._drop()
        self.end_frame = end_frame
        self.voiced_frames = voiced
        return reason

    def _drop(self) -> str | None:
        """Forget the candidate and keep listening; nothing is transcribed."""
        self.started = self.confirmed = False
        self.onset, self.onset_frame, self.onset_at, self.silence = 0, None, None, 0
        self.preroll, self.frames = self.frames[-PREROLL_FRAMES:], []
        return "no_speech" if len(self.levels) >= NO_SPEECH_FRAMES else None

    def expire(self) -> str:
        """The wall clock ran out before the frames did (the device stopped sending). A candidate
        is judged exactly as at a frame end, by the same finalizer; otherwise it is no speech."""
        if self.started and self._finish(len(self.levels) - self.silence, "wall_max") == "wall_max":
            return "wall_max"
        self.started = self.confirmed = False
        self.onset, self.onset_frame, self.onset_at, self.silence = 0, None, None, 0
        self.frames = []
        return "wall_no_speech"

    def _confirm(self, level: int) -> str | None:
        """Settle a provisional start (adaptive only). Returns an end reason if the round ends."""
        earlier = self.levels[max(0, self.onset_frame - PREROLL_FRAMES):-1]
        since = len(self.levels) - 1 - self.onset_frame
        if level * STEADY_RATIO <= max(earlier) or (level >= STEADY_RATIO * max(1, min(earlier)) and since < CONFIRM_FRAMES):
            self.confirmed = True  # Fell back, or rose right at the start: a speaker.
            return None
        rose = level >= STEADY_RATIO * max(1, min(earlier))
        if not rose and since + 1 < STEADY_FRAMES:
            return None
        # The steady stretch was the room: learn it, forget the start, judge this frame afresh.
        self.false_onsets += 1
        self._learn(self.levels[self.onset_frame:-1] if rose else self.levels[self.onset_frame:])
        self.started, self.onset, self.onset_frame, self.onset_at, self.silence = False, 0, None, None, 0
        self.preroll, self.frames = self.frames[-PREROLL_FRAMES:], []
        if rose and level >= self.start_level:
            self.onset = 1
            self.above += 1
        return "no_speech" if len(self.levels) >= NO_SPEECH_FRAMES else None

    def stats(self) -> dict:
        """Numbers only: frame energies, thresholds in force and decisions, never audio or text."""
        levels = sorted(self.levels) or [0]
        ms = lambda frame: None if frame is None else frame * FRAME_MS  # noqa: E731
        before = self.levels[:self.onset_frame] if self.onset_frame is not None else self.levels
        return {"frames": len(self.levels), "rms_min": levels[0], "rms_median": levels[len(levels) // 2],
                "rms_max": levels[-1], "floor": self.floor, "start_level": self.start_level,
                "end_level": self.end_level, "floor_samples": len(self.quiet),
                "above_permille": min(1000, 1000 * self.above // len(before)) if before else 0,
                "false_onsets": self.false_onsets, "short_bursts": self.short_bursts, "voiced_ms": self.voiced_frames * FRAME_MS, "onset_ms": ms(self.onset_frame), "end_ms": ms(self.end_frame),
                "buffered_ms": len(self.frames) * FRAME_MS if self.started else 0}

    def wav(self) -> bytes:
        return wav_bytes(b"".join(self.frames))
