# Streaming speech: host and device contract (#7247)

The backend owns synthesis, cloud authorization and billing. This plan covers
the managed host and listener; the board protocol stays unchanged.

## Cloud to host

Keep `POST /v1/audio/speech`, paired credentials, voice selection and the
existing usage header. The managed host opts in with `X-Avibe-Speech-Stream: 1`;
`Accept` still selects the audio format. This lane consumes PCM; web read-aloud
uses the backend's corresponding MP3 stream and is separate. Existing WAV/MP3
clients and fixed-prompt validation retain their contracts. An opted-in host
accepts valid legacy WAV from the same POST; it does not retry after an
unrecognized stream, disconnect or abort.

The v1 stream responds with `Content-Type: text/event-stream; profile=avibe-speech-v1`:

| SSE event | JSON data | Host validation |
| --- | --- | --- |
| `audio` | `{"seq":0,"pcm_b64":"..."}` | Strict base64; contiguous integer sequence from 0; nonempty, even-length PCM S16LE at 24 kHz mono. Each event contains samples only, without a WAV header. |
| `done` | `{"total_samples":7200}` | Exactly one terminal, after audio. Verify the source sample count and await clean HTTP EOF with no subsequent data event or partial event. |
| `abort` | `{"code":"revoked"}` or `{"code":"upstream_error"}` | A failed terminal. Stop forwarding and discard queued audio. Map to fixed host reasons; retain no upstream error text. An unexpected EOF also fails. |

The HTTP parser bounds events before decoding and ignores network chunk
boundaries. The server emits at most 2,880 decoded bytes per block, including
the first. The host accepts up to 9,600 decoded bytes per block. The CoreS3
playback budget is 30 seconds (720,000 source samples across the playback);
this is not a general web API limit.

The existing host client exposes an opt-in, awaited
`cloud_audio(..., on_pcm=consumer)` callback. Pass only validated PCM bytes to
the consumer. Await it to apply backpressure. Return the verified
`{"total_samples": N}` only after `done` and clean EOF (or the usual audio
result for a valid WAV). The callback can receive an earlier validated prefix
before a fixed-reason failure. No cloud credentials, raw events or upstream
bodies cross the host boundary. Cloud completion describes synthesis; it does
not acknowledge device playback or alter the backend's whole-utterance charge.

## Host to listener

The managed host advertises `speech_stream` on open. The listener names the
conversation, request and segment; the host takes text from the selected
single-part wake envelope and authorizes that synthesis once. Kernel peer,
signed binding, owner and epoch checks remain in force. Recheck the envelope and selected rendering before dispatch, on each PCM
block and at successful completion. Closing the consumer cancels the same
cloud read.

The host emits ordered `speech_pcm` NDJSON records with `seq`, `pcm_b64` and a
monotonic `at_ns`. The listener independently validates sample alignment, record
size, sequence and aggregate duration for that playback. The existing terminal
`result` envelope carries `total_samples` on success or a fixed failure on
error. This stream accepts success only after the one terminal and clean EOF.
Cap line size and aggregate IPC bytes. Stage up to 720,000 decoded samples
(1.44 MB) with a single read cursor. The IPC reader stays independent of board
pacing so a terminal failure can invalidate PCM already staged for playback,
even while the device is waiting to acknowledge `tts/start`.

## Listener to CoreS3

Trial single-part managed wake first. Multiple parts, passive idle notifications,
old IPC hosts and the legacy isolated conversation keep their complete-audio
paths. Keep the board's 16 kHz mono Opus wire format and 60 ms pacing.
`Codec.output_stream(chunks)` consumes validated PCM
from IPC, preserving 24→16 kHz resampler state and a partial 960-sample frame
between chunks. A cleanly exhausted input iterator means verified completion:
only then pad a final short frame. Propagate source failure without flushing
its incomplete tail. Buffer at least 600 ms before start (or a shorter
verified complete clip), based on the preview's 591 ms maximum gap. Abort
after a 600 ms stall once the buffered frames run out; never burst to catch up.

Keep existing ownership, notification rechecks and playback IDs. Check for a
source failure and authorize the current owner, epoch and rendering under the
listener's wire lock before each PCM frame and before `tts/stop`. The recent
window gates first-frame admission; crossing it mid-play does not interrupt a
still-current result. Before `tts/start`, a speech refusal clears the selected
envelope and lets a negotiated idle link end the conversation normally. This
consumes the refused result's live notification chance on that link, even if
its completion callback is late. The result stays pending for a later wake.
After `tts/start`, use the existing connection-close failure path: a partial
sentence cannot produce a successful `tts/stop`, matching drain, delivery
settlement or cache write. An overage measured from validated PCM marks only the exact current
rendering as too long without recording it as heard. The host remembers that
fact before attempting a binding-scoped write. It can stop playback and move
on while the writer is busy. Later scans retry failed writes. The in-process
record is removed when the write lands, the result expires, or the oldest
record is displaced at the capacity limit. A restart before persistence can
allow another request. A bad `done` count alone cannot mark an overage. The
host does not replay the same HTTP request. Only valid completion plus matching
drain can settle the exact revision. A future in-place abort requires a
negotiated protocol and matching acknowledgement.

## Acceptance order

1. Run local contracts against a loopback server and the real Opus
   encoder. Verify early prefix delivery, bounded read-ahead, failure with
   staged audio, first-frame authorization, measured overage and unchanged WAV.
2. At integration, confirm the actual backend profile and limits. Capture
   arrival times through the real provider over the production route; preview
   with a substitute provider did not establish those timings.
3. Exercise signed WSS, Unix IPC, Opus and stored revisions together. Include
   revocation during playback, a slow reader, a truncated tail and a lost
   drain. A device timing claim still requires a board observation.
