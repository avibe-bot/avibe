# Streaming speech: host and device contract (#7247)

Status: local design and red tests. The backend owns synthesis, authorization
and billing. Confirm the wire profile against its integration endpoint before
connecting the host. Open the host PR after 3.3.0 ships.

## Cloud to host

Keep `POST /v1/audio/speech`, paired credentials, voice selection and the
existing usage header. The managed host opts in explicitly. The web read-aloud
client can use the same wire profile; its adoption is separate from this phase.
Existing WAV/MP3 clients and fixed-prompt validation keep their existing
contracts. An opted-in request sends one POST: an unsupported profile,
disconnect or abort cannot trigger a fallback synthesis that may charge twice.

The proposed v1 profile uses `Accept: text/event-stream; profile=avibe-speech-v1`
and the matching response `Content-Type`. Confirm the selector, names and byte
limits with the backend; the following examples are the local test contract:

| SSE event | JSON data | Host validation |
| --- | --- | --- |
| `audio` | `{"seq":0,"pcm_b64":"..."}` | Strict base64; contiguous integer sequence from 0; nonempty, even-length PCM S16LE at 24 kHz mono. Each event contains samples only, without a WAV header. |
| `done` | `{"total_samples":7200}` | Exactly one terminal, after audio. Verify the source sample count and await clean HTTP EOF with no subsequent data event or partial event. |
| `abort` | `{"code":"revoked"}` or `{"code":"upstream_error"}` | A failed terminal. Stop forwarding and discard queued audio. Map to fixed host reasons; retain no upstream error text. An unexpected EOF also fails. |

The HTTP parser limits encoded event size before decoding and never uses TCP or
HTTP chunk boundaries as sample boundaries. Start with a target of 2,880 decoded
bytes for the first block and propose 9,600 decoded bytes as the per-block cap.
Smaller blocks are valid. The CoreS3 playback budget is 30 seconds (720,000
source samples across the playback); it is not a general web API limit.

Test the existing host client with an opt-in, awaited
`cloud_audio(..., on_pcm=consumer)` callback. Pass only validated PCM bytes to
the consumer. Await it to apply backpressure. Return the verified
`{"total_samples": N}` only after `done` and clean EOF; otherwise raise the
existing fixed-reason failure. The callback can receive an earlier validated
prefix before later failure. No cloud credentials, raw events or upstream
bodies cross the host boundary. Cloud completion describes synthesis; it does
not acknowledge device playback or alter the backend's whole-utterance charge.

## Host to listener

Add an opt-in speech stream to the existing private Unix IPC. Keep the kernel
peer, signed binding, owner and epoch checks. Capture the admission identity
before dispatch and recheck it before forwarding each bounded batch and before
success. Cancel the cloud read if the consumer closes or loses authority.

The host emits ordered `speech_pcm` NDJSON records with `seq`, `pcm_b64` and a
monotonic `at_ns`. The listener independently validates sample alignment, record
size, sequence and aggregate duration for that playback. The existing terminal
`result` envelope carries `total_samples` on success or a fixed failure on
error. This stream accepts success only after the one terminal and clean EOF.
Cap line size, aggregate bytes and buffered audio independently. Await downstream
delivery so a slow listener does not accumulate an unbounded queue.

## Listener to CoreS3

Trial managed wake first. Keep the board's 16 kHz mono Opus wire format and
60 ms pacing. A proposed `Codec.output_stream(chunks)` consumes validated PCM
from IPC, preserving 24→16 kHz resampler state and a partial 960-sample frame
between chunks. A cleanly exhausted input iterator means verified completion:
only then pad a final short frame. Propagate source failure without flushing
its incomplete tail. Buffer at least 600 ms before start (or a shorter
verified complete clip), based on the preview's 591 ms maximum gap. Bound
buffering and abort on sustained underrun; never burst frames to catch up.

Keep existing ownership, notification rechecks and playback IDs. Before
playback, release or cancel the offer using the current control sequence. After
playback begins, use the existing connection-close failure path: a partial
sentence cannot produce a successful `tts/stop`, matching drain, delivery
settlement or cache write. Preserve pending work; do not auto-replay on
reconnect. Only valid completion plus matching drain can settle the exact
revision. The first phase needs no firmware change. A future in-place abort
requires a negotiated protocol and matching acknowledgement.

## Acceptance order

1. Run the local red contracts against a loopback server and the real Opus
   encoder. Verify early prefix delivery, backpressure, terminal gating,
   split-independent frames and unchanged legacy audio.
2. Before integration, confirm the actual backend profile and limits. Capture
   arrival times through the real provider over the production route; preview
   with a substitute provider did not establish those timings.
3. Exercise signed WSS, Unix IPC, Opus and stored revisions together. Include
   revocation during playback, a slow reader, a truncated tail and a lost
   drain. A device timing claim still requires a board observation.
