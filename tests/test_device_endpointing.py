"""Voice hardware turns: every listening round ends, only an explicit wake starts a conversation.

The plugin hears 60 ms Opus frames from the device. These tests feed synthetic 16 kHz frames shaped
like rooms and speakers (a quiet room, a noisy room, a quiet speaker, a steady loud room, speech that
starts with the first frame) through the real endpoint detector, and run the real Conversation with
a scripted device and host: phase rules, nested time limits and the fixed-vocabulary turn log.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import random
import struct
import sys
import wave
from pathlib import Path

import pytest

from tests.fixtures.voice_codec import voice_codec  # noqa: F401 - fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging" / "avibe-device"))

from avibe_device import codec as endpoint  # noqa: E402

RATE = 16000


def pack(samples: list[float]) -> list[bytes]:
    """Whole 60 ms frames of int16 PCM."""
    return [struct.pack("<960h", *[max(-32768, min(32767, int(v))) for v in samples[i:i + 960]])
            for i in range(0, len(samples) - 959, 960)]


def noise(seconds: float, rms: float, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0, rms) for _ in range(int(RATE * seconds))]


def speech(seconds: float, peak: float, floor: float, seed: int, *, syllables: float = 4.0) -> list[float]:
    """Voice-like: a 180 Hz voice with harmonics under syllables that rise and fall, over room noise."""
    rng = random.Random(seed)
    out = []
    for i in range(int(RATE * seconds)):
        t = i / RATE
        envelope = math.sin(math.pi * syllables * t) ** 2
        voice = math.sin(2 * math.pi * 180 * t) + 0.5 * math.sin(2 * math.pi * 360 * t) + 0.25 * math.sin(2 * math.pi * 540 * t)
        out.append(peak * 1.21 * envelope * voice + rng.gauss(0, floor))
    return out


def flat(seconds: float, rms: float, floor: float, seed: int) -> list[float]:
    """A steady voiced stretch (one long vowel), the hardest start to tell from a loud room."""
    rng = random.Random(seed)
    return [rms * 1.26 * (math.sin(2 * math.pi * 180 * i / RATE) + 0.5 * math.sin(2 * math.pi * 360 * i / RATE))
            + rng.gauss(0, floor) for i in range(int(RATE * seconds))]


def run(frames: list[bytes], threshold=None, quiet=None):
    utterance = endpoint.Utterance(threshold, quiet)
    for index, pcm in enumerate(frames):
        reason = utterance.feed(pcm)
        if reason:
            return reason, index + 1, utterance
    return None, len(frames), utterance


@pytest.mark.parametrize(("name", "samples", "onset_s"), [
    ("quiet room", noise(0.5, 60, 1) + speech(1.5, 2500, 60, 2) + noise(5.5, 60, 3), 0.5),
    ("noisy room", noise(1.0, 700, 4) + speech(1.5, 4000, 700, 5) + noise(5.5, 700, 6), 1.0),
    ("quiet speaker", noise(0.5, 50, 7) + speech(1.5, 500, 50, 8) + noise(5.5, 50, 9), 0.5),
    # Review regressions: speech from the very first frame, with no quiet lead-in.
    ("no lead-in, syllables", speech(0.9, 925, 40, 10) + noise(5.5, 40, 11), 0.0),
    ("no lead-in, one long vowel", flat(0.9, 925, 40, 12) + noise(5.5, 40, 13), 0.0),
    ("quiet short phrase", noise(0.3, 50, 14) + speech(0.5, 500, 50, 15) + noise(5.5, 50, 16), 0.3),
])
def test_speech_is_found_and_ends_on_the_quiet_after_it(name, samples, onset_s):
    reason, consumed, utterance = run(pack(samples))
    assert reason == "silence", name
    stats = utterance.stats()
    # Found where it starts (within the frames a syllable takes to rise), never calibrated away.
    assert stats["onset_ms"] is not None and abs(stats["onset_ms"] - onset_s * 1000) <= 4 * endpoint.FRAME_MS, (name, stats)
    # Ends 0.48 s after the voice stops, and what goes to STT holds the whole phrase.
    assert stats["end_ms"] is not None and consumed == stats["end_ms"] // endpoint.FRAME_MS + endpoint.END_SILENCE_FRAMES
    assert stats["buffered_ms"] >= stats["end_ms"] - stats["onset_ms"], (name, stats)
    assert all(isinstance(value, int) or value is None for value in stats.values())
    assert stats["start_level"] > stats["floor"] and stats["end_level"] > stats["floor"]


@pytest.mark.parametrize("rms", [700, 2500, 6000])
def test_a_steady_loud_room_is_not_speech(rms):
    """No upper cap on the start level: steady energy from the first frame is the room, not a voice."""
    reason, consumed, utterance = run(pack(noise(12, rms, 20)))
    assert reason == "no_speech" and consumed == endpoint.NO_SPEECH_FRAMES
    stats = utterance.stats()
    assert stats["buffered_ms"] == 0 and stats["false_onsets"] >= 1
    assert stats["floor"] >= rms * 0.8 and stats["start_level"] >= 2 * stats["floor"]


def test_a_steady_room_then_a_voice_learns_the_room_first():
    samples = noise(2.0, 2500, 21) + speech(1.5, 14000, 2500, 22) + noise(5.5, 2500, 23)
    reason, consumed, utterance = run(pack(samples))
    assert reason == "silence"
    stats = utterance.stats()
    assert stats["false_onsets"] >= 1 and stats["floor"] >= 2000
    assert abs(stats["onset_ms"] - 2000) <= 4 * endpoint.FRAME_MS


def test_someone_who_keeps_talking_is_cut_at_ten_seconds():
    reason, consumed, utterance = run(pack(speech(15, 3000, 60, 24, syllables=5)))
    assert reason == "max"
    assert len(utterance.frames) == endpoint.MAX_FRAMES
    assert len(utterance.frames) * endpoint.FRAME_MS <= 10_020
    assert utterance.wav()


@pytest.mark.parametrize("floor", [40, 900, 1800])
def test_nobody_speaking_ends_the_round_after_five_seconds(floor):
    reason, consumed, utterance = run(pack(noise(8, floor, 25)))
    assert reason == "no_speech" and consumed == endpoint.NO_SPEECH_FRAMES
    assert not utterance.started and utterance.stats()["buffered_ms"] == 0


def test_the_floor_carries_over_and_only_learns_from_non_speech():
    _, _, first = run(pack(noise(0.6, 300, 26) + speech(1.0, 4000, 300, 27) + noise(1.0, 300, 28)))
    assert 250 <= first.floor <= 360  # The room, not the voice.
    assert max(first.quiet) < first.start_level
    # The next round starts already calibrated: a quiet voice at once is still found.
    reason, _, second = run(pack(speech(0.9, 1500, 300, 29) + noise(5.5, 300, 30)), quiet=first.quiet)
    assert reason == "silence" and second.stats()["onset_ms"] <= 2 * endpoint.FRAME_MS


def burst(seconds: float, rms: float, seed: int) -> list[float]:
    """A click or the speaker's tail: broadband, loud, short."""
    return noise(seconds, rms, seed)


# CoreS3 levels measured 2026-12-10 (noise-suppressed uplink): floor 3-6, speech peaks 586-3290,
# and after long replies a 0.18 s burst peaking at RMS 9000-11600 from the first frame.
@pytest.mark.parametrize(("name", "samples"), [
    ("quiet speaker on the real board", noise(0.6, 4, 50) + speech(1.2, 300, 4, 51) + noise(1.0, 4, 52)),
    ("board, speech from the first frame", speech(1.2, 586, 4, 53) + noise(1.0, 4, 54)),
    ("board, loud speech", noise(0.6, 4, 55) + speech(1.0, 3290, 4, 56) + noise(1.0, 4, 57)),
])
def test_thresholds_follow_the_floor_not_absolute_levels(name, samples):
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason == "silence", (name, utterance.stats())
    assert utterance.stats()["start_level"] <= 60


@pytest.mark.parametrize("rms", [85, 9132, 11653])
def test_a_burst_too_short_for_a_word_is_dropped_and_listening_continues(rms):
    samples = burst(0.18, rms, 60) + noise(6, 4, 61)
    reason, consumed, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason == "no_speech" and consumed == endpoint.NO_SPEECH_FRAMES
    assert utterance.stats()["short_bursts"] == 1 and utterance.stats()["buffered_ms"] == 0


def test_after_a_burst_a_real_phrase_is_still_heard():
    samples = burst(0.18, 11653, 62) + noise(1.0, 4, 63) + speech(1.2, 586, 4, 64) + noise(1.0, 4, 65)
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason == "silence" and utterance.stats()["short_bursts"] == 1
    assert abs(utterance.stats()["onset_ms"] - 1180) <= 4 * endpoint.FRAME_MS


@pytest.mark.parametrize("lead", [0.0, 0.03], ids=["frame-aligned", "straddling"])
def test_the_microphone_restart_pop_is_not_a_word_and_never_floor(lead):
    """The CoreS3 pop at listen/start (~0.18 s, RMS 9000-12500) with no guard window."""
    samples = noise(lead, 4, 65) + burst(0.18, 11653, 66) + noise(6, 4, 67)
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    stats = utterance.stats()
    if lead == 0.0:
        assert reason == "no_speech" and stats["short_bursts"] == 1
    else:  # Straddling four frames it may pass as a word; then STT refuses it and the turn is not heard.
        assert reason in {"no_speech", "silence"} and stats["voiced_ms"] <= 4 * endpoint.FRAME_MS
    assert max(utterance.quiet) < 50  # The pop never became floor.


def test_an_immediate_short_reply_is_heard():
    """"好" right after listen/start: four voiced frames from the first frame, then quiet."""
    samples = speech(0.24, 900, 4, 68, syllables=1 / 0.24) + noise(1.5, 4, 69)
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason == "silence" and utterance.stats()["onset_ms"] == 0


@pytest.mark.parametrize(("name", "samples"), [
    ("steady loud frames", noise(0.42, 3000, 100)),
    ("a knock", burst(0.12, 6000, 101) + noise(0.12, 4, 102)),
])
def test_a_stalled_stream_never_sends_an_unvalidated_candidate(name, samples):
    """The wall clock ends capture when frames stop; the candidate is judged like any other."""
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason is None and utterance.started, name  # A provisional start, then the device stalls.
    assert utterance.expire() == "wall_no_speech" and not utterance.started and utterance.frames == []


def test_a_stalled_stream_after_real_speech_is_still_transcribed():
    reason, _, utterance = run(pack(noise(0.3, 4, 103) + speech(1.0, 900, 4, 104)), quiet=[4, 5, 6, 3, 4, 5])
    assert reason is None and utterance.started
    assert utterance.expire() == "wall_max" and utterance.frames


@pytest.mark.parametrize("carried", [None, [4, 5, 6, 3, 4, 5]], ids=["cold", "after-a-quiet-board"])
@pytest.mark.parametrize("rms", [30, 55, 80])
def test_steady_medium_noise_never_starts_an_utterance(rms, carried):
    """A fan or hum at floor 30-80 with nobody speaking: nothing buffered, nothing sent, in 5 s."""
    reason, consumed, utterance = run(pack(noise(6, rms, 80 + rms)), quiet=carried)
    assert reason == "no_speech" and consumed == endpoint.NO_SPEECH_FRAMES
    assert utterance.stats()["buffered_ms"] == 0 and not utterance.started


def clicks(seconds: float, floor: float, seed: int, *, every=(0.12, 0.3), loud=(300, 3000)) -> list[float]:
    """Keystrokes or knocks: 20-40 ms broadband clicks at irregular intervals over a quiet floor."""
    rng = random.Random(seed)
    out = noise(seconds, floor, seed + 1)
    at = rng.uniform(0, every[1])
    while at < seconds - 0.05:
        start, length, level = int(at * RATE), int(rng.uniform(0.02, 0.04) * RATE), rng.uniform(*loud)
        for i in range(start, min(len(out), start + length)):
            out[i] += rng.gauss(0, level) * (1 - (i - start) / length)
        at += rng.uniform(*every)
    return out


@pytest.mark.parametrize(("name", "samples"), [
    ("one keystroke", clicks(0.05, 5, 90, every=(1, 1)) + noise(6, 5, 91)),
    ("a knock on the desk", burst(0.12, 6000, 92) + noise(6, 5, 93)),
    ("a few keystrokes", clicks(0.6, 5, 94, every=(0.2, 0.4)) + noise(6, 5, 95)),
    ("typing for three seconds", clicks(3, 5, 96) + noise(6, 5, 97)),
    ("fan spin-up click then hum", burst(0.1, 2000, 98) + noise(6, 40, 99)),
])
def test_short_sounds_on_a_quiet_board_are_not_speech(name, samples):
    reason, _, utterance = run(pack(samples), quiet=[4, 5, 6, 3, 4, 5])
    assert reason == "no_speech", (name, utterance.stats())
    assert utterance.stats()["buffered_ms"] == 0


QUIET_BOARD = [4, 5, 6, 3, 4, 5]
SAYING = speech(1.0, 900, 4, 110)  # ~0.6 s of voiced frames rising and falling.


def ending(samples, *, stall=False):
    utterance = endpoint.Utterance(None, QUIET_BOARD)
    reason = None
    for pcm in pack(samples):
        reason = utterance.feed(pcm)
        if reason:
            break
    if reason is None and stall:
        reason = utterance.expire()
    return reason, utterance


# Every way a candidate can end, each with speech that must be kept and non-speech that must be
# dropped. They all go through one finalizer, judged by the levels in force at the candidate's onset.
@pytest.mark.parametrize(("path", "samples", "stall", "kept", "reason"), [
    ("quiet", noise(0.3, 4, 111) + SAYING + noise(1.0, 4, 112), False, True, "silence"),
    ("quiet", noise(0.3, 4, 113) + burst(0.12, 6000, 114) + noise(6, 4, 115), False, False, "no_speech"),
    ("steady room", noise(0.3, 4, 116) + SAYING + noise(2.0, 1000, 117), False, True, "silence"),
    ("steady room", noise(0.3, 4, 118) + noise(6, 1000, 119), False, False, "no_speech"),
    ("ten seconds", speech(12, 3000, 4, 120, syllables=5), False, True, "max"),
    ("ten seconds", clicks(12, 5, 121, every=(0.25, 0.45)), False, False, "no_speech"),
    ("wall clock", noise(0.3, 4, 122) + speech(0.9, 900, 4, 123), True, True, "wall_max"),
    ("wall clock", noise(0.3, 4, 124) + burst(0.12, 6000, 125) + noise(0.06, 4, 126), True, False, "wall_no_speech"),
])
def test_every_end_path_keeps_speech_and_drops_the_rest(path, samples, stall, kept, reason):
    ended, utterance = ending(samples, stall=stall)
    assert ended == reason, (path, utterance.stats())
    assert bool(utterance.frames) is kept and utterance.started is kept, path
    if kept:
        assert utterance.stats()["voiced_ms"] >= endpoint.MIN_VOICED_FRAMES * endpoint.FRAME_MS


def flat_frames(*runs):
    """Constant-level frames: (count, rms) runs, deterministic, for exact path comparisons."""
    out = []
    for count, rms in runs:
        frame = struct.pack("<960h", *[int(rms * math.sqrt(2) * math.sin(2 * math.pi * 180 * i / RATE)) for i in range(960)])
        out += [frame] * count
    return out


def test_a_pause_under_480_ms_keeps_the_same_utterance_open():
    utterance = endpoint.Utterance(None, QUIET_BOARD)
    for pcm in flat_frames((10, 5), (8, 800), (7, 5)):
        assert utterance.feed(pcm) is None
    onset = utterance.onset_frame
    # A 420 ms hesitation followed by speech remains inside this utterance.
    for pcm in flat_frames((8, 800), (7, 5)):
        assert utterance.feed(pcm) is None
    assert utterance.onset_frame == onset
    assert utterance.feed(flat_frames((1, 5))[0]) == "silence"
    assert utterance.stats()["voiced_ms"] == 960


@pytest.mark.parametrize("stall_after", list(range(0, 13)))
def test_the_verdict_does_not_depend_on_when_the_frames_stop(stall_after):
    """A short reply judged on the quiet path, or cut off by the wall clock anywhere in the quiet
    after it, gets the same verdict: the span ends at the last voiced frame on every path."""
    frames = flat_frames((10, 5), (8, 800), (stall_after, 5))
    utterance = endpoint.Utterance(None, QUIET_BOARD)
    reason = None
    for pcm in frames:
        reason = utterance.feed(pcm)
        if reason:
            break
    if reason is None:
        reason = utterance.expire()
    assert reason in {"silence", "wall_max"} and utterance.stats()["voiced_ms"] == 8 * endpoint.FRAME_MS


@pytest.mark.parametrize("stall", [False, True], ids=["quiet path", "wall clock"])
def test_an_unconfirmed_start_is_never_speech_on_any_path(stall):
    """Opens loud with no quiet preroll and never clearly falls back or rises: unconfirmed."""
    frames = flat_frames((8, 160), (12 if not stall else 6, 90))
    utterance = endpoint.Utterance(None, [50] * 6)
    reason = None
    for pcm in frames:
        reason = utterance.feed(pcm)
        if reason:
            break
    if reason is None and stall:
        reason = utterance.expire()
    assert reason in {None, "wall_no_speech"} and not utterance.started and utterance.frames == []
    assert utterance.stats()["false_onsets"] == 1


def test_a_new_room_level_never_judges_the_speech_before_it():
    """Codex repro: speech followed by a steady RMS 1000 room was dropped once the room became floor."""
    samples = noise(0.3, 4, 127)
    samples += [v for i in range(10) for v in noise(0.06, 300 if i % 2 else 900, 128 + i)]
    samples += noise(2.0, 1000, 140)
    ended, utterance = ending(samples)
    assert ended == "silence" and utterance.stats()["floor"] >= 800  # Kept, then the room was learned.


def test_bounds_hold_for_any_frame_sequence():
    """Whatever arrives, a round ends within no-speech + the steady guard + max frames."""
    rng = random.Random(7)
    bound = endpoint.NO_SPEECH_FRAMES + endpoint.STEADY_FRAMES + endpoint.MAX_FRAMES
    for trial in range(30):
        samples: list[float] = []
        while len(samples) < RATE * 30:
            kind = rng.choice(["noise", "speech", "flat"])
            seconds, level = rng.choice([0.2, 0.6, 1.5, 3]), rng.choice([30, 300, 900, 2500, 8000])
            samples += (noise(seconds, level, rng.randrange(10**6)) if kind == "noise"
                        else speech(seconds, level, 50, rng.randrange(10**6)) if kind == "speech"
                        else flat(seconds, level, 50, rng.randrange(10**6)))
        reason, consumed, _ = run(pack(samples))
        assert reason in {"silence", "max", "no_speech"}
        assert consumed <= bound


def test_legacy_fixed_threshold_is_unchanged_in_meaning():
    voiced = struct.pack("<960h", *[int(6000 * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(960)])
    reason, consumed, utterance = run([voiced] * 3 + [b"\0" * 1920] * 14, threshold=600)
    assert reason == "silence" and utterance.start_level == utterance.end_level == 600


def test_round_timing_nests_inside_the_boards_watchdogs():
    from avibe_device import server

    assert endpoint.MAX_FRAMES * endpoint.FRAME_MS <= 10_100
    assert endpoint.NO_SPEECH_FRAMES * endpoint.FRAME_MS <= 5_100
    assert server.MAX_SPEECH_SECONDS > endpoint.MAX_FRAMES * endpoint.FRAME_MS / 1000
    assert server.NO_SPEECH_SECONDS > endpoint.NO_SPEECH_FRAMES * endpoint.FRAME_MS / 1000
    assert endpoint.END_SILENCE_FRAMES * endpoint.FRAME_MS == 480
    # The board gives 60 s for a reply after listening and 45 s for playback to drain.
    assert server.ACK_SECONDS + server.PROCESS_SECONDS <= 60 - 10
    assert server.PLAYBACK_SECONDS <= 45 - 5
    assert 2 * server.ACK_SECONDS + server.MAX_PLAYBACK_FRAMES * endpoint.FRAME_MS / 1000 <= server.PLAYBACK_SECONDS
    assert server.OPEN_SECONDS <= 5


# --- Conversation: a scripted device and host around the real turn loop -------------------------

def tts_wav(seconds: float = 0.2) -> str:
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\0" * int(48000 * seconds))
    return base64.b64encode(out.getvalue()).decode()


class FakeSocket:
    """What aiohttp's WebSocketResponse yields to ``Conversation.receive``: TEXT and BINARY messages."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()

    def put(self, value):
        from aiohttp import WSMsgType

        kind, data = (WSMsgType.BINARY, value) if isinstance(value, bytes) else (WSMsgType.TEXT, json.dumps(value))
        self.queue.put_nowait(type("Message", (), {"type": kind, "data": data})())

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.queue.get()


class ScriptedDevice:
    """The firmware's side of local voice: echoes controls, streams one utterance per round."""

    def __init__(self, socket, codec, rounds, *, on=None):
        self.socket, self.codec, self.rounds = socket, codec, list(rounds)
        self.sent = []
        self.on = on or {}
        self.streaming = None

    def push(self, value):
        self.socket.put(value)

    async def send_json(self, value):
        self.sent.append(value)
        key = (value["type"], value.get("state"))
        if key in self.on:
            await self.on[key](self, value)
            return
        if value["type"] == "listen":
            if value["state"] == "stop" and self.streaming:
                self.streaming.cancel()  # The device stops capturing when told to.
            self.push(dict(value))
            if value["state"] == "start" and self.rounds:
                packets = [self.codec.encode(pcm) for pcm in self.rounds.pop(0)]

                async def stream():
                    for packet in packets:  # Paced like a device (faster than real time).
                        self.push(packet)
                        await asyncio.sleep(0.002)
                self.streaming = asyncio.get_running_loop().create_task(stream())
        elif value["type"] == "tts" and value["state"] == "start":
            self.push({**value, "type": "playback", "state": "started"})
        elif value["type"] == "tts" and value["state"] == "stop":
            self.push({**value, "type": "playback", "state": "drained",
                       "boundary": "queues_empty_after_output_write", "tail_guard_ms": 80})

    async def send_bytes(self, value):
        self.sent.append(len(value))


class ScriptedScope:
    activate = None  # Legacy scripted transport has no signed takeover gate.

    def __init__(self, *, delays=None, fail=None):
        self.calls = []
        self.delays = delays or {}
        self.fail = fail or {}
        self.pairing = type("P", (), {"read": staticmethod(lambda: {"bot": "tilt"})})()
        self.device = None

    async def send_json(self, value):
        await self.device.send_json(value)

    async def send_bytes(self, value):
        await self.device.send_bytes(value)

    async def call(self, action, **arguments):
        self.calls.append((action, arguments.get("bot")))
        await asyncio.sleep(self.delays.get(action, 0))
        if action in self.fail:
            raise self.fail[action]
        if action == "open":
            return {"conversation_id": "c1"}
        if action == "transcribe":
            return {"text": "你好"}
        assert action == "speech"
        return {"audio": tts_wav()}

    async def voice_turn(self, conversation_id, request_id, audio, *, emit):
        self.calls.append(("voice_turn", None))
        raise ValueError("device_realtime_unavailable")

    async def answer(self, conversation_id, request_id, text, *, emit=None):
        self.calls.append(("answer", text))
        await asyncio.sleep(self.delays.get("answer", 0))
        if "answer" in self.fail:
            raise self.fail["answer"]
        if emit is not None:
            import time

            await emit({"event": "first_text", "at_ns": time.monotonic_ns()})
            await emit({"event": "sentence", "text": "你好。", "at_ns": time.monotonic_ns()})
        return "你好。"


WAKE = {"type": "listen", "state": "detect", "protocol_version": 1, "route_revision": 4,
        "wakeword_id": "xiaowai-xiaowai"}
HELLO = {"type": "hello", "version": 2, "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1,
                                                         "frame_duration": 60}, "features": {"avibe_voice": 1}}
SAID = pack(noise(0.5, 60, 40) + speech(1.2, 2500, 60, 41) + noise(1.0, 60, 42))
NOTHING = pack(noise(5.6, 60, 43))


def conversation_with(rounds, *, wake=True, scope=None, on=None, **options):
    from avibe_device import server
    from avibe_device.codec import Codec

    events = []
    scope = scope or ScriptedScope()
    socket = FakeSocket()
    conversation = server.Conversation(socket, scope, threshold=None, settling=0.01, trigger_timeout=0.3,
                                       diagnostics=lambda action, **fields: events.append((action, fields)), **options)
    scope.device = ScriptedDevice(socket, Codec(), rounds, on=on)
    scope.device.push(dict(HELLO))

    async def say_wake():
        while not scope.device.sent:
            await asyncio.sleep(0.005)
        scope.device.push({**WAKE, "session_id": conversation.session_id})
    return conversation, scope, events, (say_wake() if wake else None)


async def drive(conversation, wake, timeout=20):
    """The listener's shape: receiver and turn loop race; the first to finish ends the connection."""
    if wake is not None:
        asyncio.get_running_loop().create_task(wake)
    tasks = [asyncio.create_task(conversation.receive()), asyncio.create_task(conversation.run())]
    done, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    assert done, ("the connection never ended", conversation.phase, conversation.turns)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        task.result()


def turns(events):
    return [fields for action, fields in events if action == "turn"]


def end(events):
    return [fields for action, fields in events if action == "conversation_end"][-1]


def only_numbers_and_enums(events):
    from avibe_device import server

    for action, fields in events:
        for key, value in fields.items():
            assert value is None or isinstance(value, int) or (
                isinstance(value, str) and (value in server.PHASES or value in server.OUTCOMES
                                            or value in server.CODES or value in server.REASONS
                                            or value in {"wake", "silence", "max", "no_speech", "wall_max",
                                                         "wall_no_speech"})), (action, key, value)
    assert "你好" not in json.dumps(events, ensure_ascii=False)


@pytest.mark.asyncio
async def test_a_wake_turn_reaches_stt_answer_and_speech_then_ends_without_speech(voice_codec):  # noqa: F811
    conversation, scope, events, wake = conversation_with([SAID, NOTHING])
    await drive(conversation, wake)
    assert [call[0] for call in scope.calls] == ["open", "voice_turn", "transcribe", "answer", "speech"]
    assert scope.calls[0] == ("open", "tilt")
    first, second = turns(events)
    assert (first["turn"], first["reason"], first["outcome"], first["phase"]) == (1, "silence", "ok", "settle")
    assert first["speech_frames"] > 0 and all(first[k + "_ms"] >= 0 for k in ("capture", "stt", "answer", "tts", "playback"))
    assert (second["turn"], second["reason"], second["outcome"]) == (2, "no_speech", "no_speech")
    assert end(events) == {**end(events), "outcome": "ok", "turns": 2, "trigger": "wake"}
    only_numbers_and_enums(events)


@pytest.mark.asyncio
async def test_a_connection_without_a_wake_event_closes_without_listening(voice_codec):  # noqa: F811
    """A tap is not inferred from silence: no trigger, no microphone, no host work."""
    conversation, scope, events, wake = conversation_with([SAID], wake=False)
    await drive(conversation, wake)
    assert scope.calls == []
    assert [sent["type"] for sent in scope.device.sent] == ["hello"]  # No listen/start, no microphone.
    assert end(events)["outcome"] == "no_trigger" and end(events)["turns"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("label", "message", "phase", "code"), [
    ("second hello while answering", dict(HELLO), "answer", "unexpected_hello"),
    ("wake while answering", dict(WAKE), "answer", "unexpected_detect"),
    ("wake during playback", dict(WAKE), "playback", "unexpected_detect"),
    ("audio while answering", b"\0" * 40, "answer", "unexpected_audio"),
    ("stray control while transcribing", {"type": "listen", "state": "start"}, "stt", "unexpected_control"),
])
async def test_controls_the_phase_does_not_expect_end_the_connection_at_once(voice_codec, label, message, phase, code):  # noqa: F811
    """The receiver rejects it on arrival, while the turn is still busy, and no TTS goes out."""
    conversation, scope, events, wake = conversation_with([SAID])
    forever = asyncio.Event()

    def stray():
        return message if isinstance(message, bytes) else {**message, "session_id": conversation.session_id}

    if phase in {"answer", "stt"}:
        original_call, original_answer = scope.call, scope.answer

        async def stall():
            scope.device.push(stray())
            await forever.wait()

        async def call(action, **arguments):
            if phase == "stt" and action == "transcribe":
                scope.calls.append((action, None))
                await stall()
            return await original_call(action, **arguments)

        async def answer(*args, **kwargs):
            await stall()
            return await original_answer(*args, **kwargs)
        scope.call, scope.answer = call, answer
    else:  # The device says something after it echoed tts/start, while frames are going out.
        async def started(device, value):
            device.push({**value, "type": "playback", "state": "started"})
            device.push(stray())
        scope.device.on[("tts", "start")] = started
    with pytest.raises(ValueError, match=code):
        await drive(conversation, wake, timeout=10)
    assert conversation.closed_by == code
    if phase != "playback":
        assert not any(isinstance(s, dict) and s.get("type") == "tts" for s in scope.device.sent)
    turn = turns(events)[-1]
    assert (turn["phase"], turn["outcome"], turn["code"]) == (phase, "rejected", code)
    assert end(events)["outcome"] == "rejected"
    only_numbers_and_enums(events)


@pytest.mark.asyncio
async def test_open_has_its_own_short_limit(voice_codec, monkeypatch):  # noqa: F811
    from avibe_device import server

    monkeypatch.setattr(server, "OPEN_SECONDS", 0.1)
    conversation, scope, events, wake = conversation_with([SAID], scope=ScriptedScope(delays={"open": 5}))
    with pytest.raises(asyncio.TimeoutError):
        await drive(conversation, wake)
    assert end(events)["phase"] == "open" and end(events)["outcome"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["transcribe", "answer", "speech"])
async def test_past_the_processing_deadline_nothing_is_played(voice_codec, monkeypatch, slow):  # noqa: F811
    from avibe_device import server

    monkeypatch.setattr(server, "PROCESS_SECONDS", 0.2)
    conversation, scope, events, wake = conversation_with([SAID], scope=ScriptedScope(delays={slow: 2}))
    with pytest.raises(asyncio.TimeoutError):
        await drive(conversation, wake)
    assert not any(isinstance(s, dict) and s.get("type") == "tts" for s in scope.device.sent)
    turn = turns(events)[-1]
    assert turn["outcome"] == "deadline" and turn["phase"] == {"transcribe": "stt", "answer": "answer", "speech": "tts"}[slow]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failing", "phase"), [("transcribe", "stt"), ("answer", "answer"), ("speech", "tts")])
async def test_stt_model_and_tts_failures_are_told_apart(voice_codec, failing, phase):  # noqa: F811
    from avibe_device.host import HostFailure

    error = HostFailure("device_voice_unavailable", {"transcribe": "voice_upstream_unavailable",
                                                     "answer": "chat_failed", "speech": "voice_unavailable"}[failing])
    conversation, scope, events, wake = conversation_with([SAID], scope=ScriptedScope(fail={failing: error}))
    with pytest.raises(ValueError):
        await drive(conversation, wake)
    turn = turns(events)[-1]
    assert (turn["phase"], turn["outcome"], turn["code"], turn["host_reason"]) == (
        phase, "failed", "device_voice_unavailable", error.reason)
    only_numbers_and_enums(events)


@pytest.mark.asyncio
async def test_playback_has_its_own_limit(voice_codec, monkeypatch):  # noqa: F811
    from avibe_device import server

    monkeypatch.setattr(server, "PLAYBACK_SECONDS", 0.3)

    async def never_drains(device, value):
        pass
    conversation, scope, events, wake = conversation_with([SAID], on={("tts", "stop"): never_drains})
    with pytest.raises(asyncio.TimeoutError):
        await drive(conversation, wake)
    assert turns(events)[-1]["phase"] == "playback" and turns(events)[-1]["outcome"] == "timeout"


@pytest.mark.asyncio
async def test_a_device_that_stops_sending_frames_still_ends_the_round(voice_codec, monkeypatch):  # noqa: F811
    from avibe_device import server

    monkeypatch.setattr(server, "NO_SPEECH_SECONDS", 0.3)
    conversation, scope, events, wake = conversation_with([[]])
    await drive(conversation, wake)
    assert [action for action, _ in scope.calls] == ["open"]
    turn = turns(events)[-1]
    assert turn["reason"] == "wall_no_speech" and turn["frames"] == 0 and turn["outcome"] == "no_speech"


@pytest.mark.asyncio
async def test_a_turn_whose_stop_echo_never_comes_still_logs_its_energy(voice_codec):  # noqa: F811
    async def silent(device, value):
        pass
    conversation, scope, events, wake = conversation_with([SAID], on={("listen", "stop"): silent})
    with pytest.raises(asyncio.TimeoutError):
        await drive(conversation, wake)
    turn = turns(events)[-1]
    assert turn["phase"] == "stop" and turn["outcome"] == "timeout"
    assert turn["reason"] == "silence" and turn["frames"] > 0 and turn["rms_max"] > turn["floor"]


TAIL = pack(burst(0.18, 11653, 70) + noise(5.6, 4, 71))


@pytest.mark.asyncio
async def test_the_microphone_pop_after_a_long_reply_does_not_end_the_conversation(voice_codec):  # noqa: F811
    """Real-board repro (B2, D2): the pop at the next listen/start went to STT and failed the call.
    Now it is dropped as too short, or (if it passes as a word) STT's refusal makes it not heard."""
    from avibe_device.host import HostFailure

    refused = HostFailure("device_voice_unavailable", "voice_upstream_unavailable")
    scope = Transcripts(["你好", refused])
    conversation, scope, events, wake = conversation_with([SAID, TAIL, NOTHING], scope=scope)
    await drive(conversation, wake)
    assert [call[0] for call in scope.calls].count("answer") == 1  # Nothing answered the pop.
    outcomes = [turn["outcome"] for turn in turns(events)]
    assert outcomes[0] == "ok" and outcomes[-1] == "no_speech" and set(outcomes[1:-1]) <= {"not_heard"}
    assert end(events)["outcome"] == "ok"


@pytest.mark.asyncio
async def test_the_room_floor_carries_to_the_next_connection(voice_codec):  # noqa: F811
    room: list[int] = []
    quiet_board = pack(noise(5.6, 4, 72))
    conversation, scope, events, wake = conversation_with([quiet_board], room=room)
    await drive(conversation, wake)
    assert room and max(room) < 20
    soft_at_once = pack(speech(1.2, 300, 4, 73) + noise(1.0, 4, 74))
    conversation, scope, events, wake = conversation_with([soft_at_once, quiet_board], room=room)
    await drive(conversation, wake)
    first = turns(events)[0]
    assert first["outcome"] == "ok" and first["floor"] < 20
    assert first["onset_ms"] <= 2 * endpoint.FRAME_MS


class Transcripts(ScriptedScope):
    def __init__(self, texts, **kwargs):
        super().__init__(**kwargs)
        self.texts = list(texts)

    async def call(self, action, **arguments):
        if action == "transcribe":
            self.calls.append((action, None))
            value = self.texts.pop(0)
            if isinstance(value, Exception):
                raise value
            return {"text": value}
        return await super().call(action, **arguments)


BLIP = pack(noise(0.3, 4, 77) + speech(0.4, 900, 4, 78, syllables=2.5) + noise(1.0, 4, 79))


@pytest.mark.asyncio
async def test_an_empty_transcript_is_not_heard_and_listening_goes_on(voice_codec):  # noqa: F811
    conversation, scope, events, wake = conversation_with([SAID, SAID, NOTHING], scope=Transcripts(["。", "你好"]))
    await drive(conversation, wake)
    outcomes = [turn["outcome"] for turn in turns(events)]
    assert outcomes == ["not_heard", "ok", "no_speech"] and end(events)["outcome"] == "ok"


@pytest.mark.asyncio
async def test_stt_refusing_a_short_clip_is_not_heard_but_a_long_one_fails(voice_codec):  # noqa: F811
    from avibe_device.host import HostFailure

    refused = HostFailure("device_voice_unavailable", "voice_upstream_unavailable")
    conversation, scope, events, wake = conversation_with([BLIP, NOTHING], scope=Transcripts([refused]))
    await drive(conversation, wake)
    assert [turn["outcome"] for turn in turns(events)] == ["not_heard", "no_speech"]
    assert turns(events)[0]["voiced_ms"] < endpoint.SHORT_CLIP_FRAMES * endpoint.FRAME_MS
    conversation, scope, events, wake = conversation_with([SAID], scope=Transcripts([refused]))
    with pytest.raises(ValueError):
        await drive(conversation, wake)
    assert turns(events)[0]["outcome"] == "failed" and turns(events)[0]["host_reason"] == "voice_upstream_unavailable"
