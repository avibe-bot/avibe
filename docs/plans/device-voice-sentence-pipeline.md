# Device voice sentence pipeline

## Change contract

Reduce time from the end of a spoken utterance to the first downlink audio frame
on the existing isolated Vibey device-chat path. The host streams complete,
speech-projected sentences over its private Unix IPC. The plugin synthesizes
sentences through the existing whole-WAV Cloud endpoint while the model continues,
and plays each validated sentence in one existing playback envelope. Neither the
firmware protocol nor the Cloud model/protocol changes.

Only a complete sentence whose entire WAV has passed validation may start playback.
Any later model, synthesis, or transport failure closes the connection through the
existing error path. Already spoken sentences cannot be recalled. A failed sentence
is never partially synthesized or sent; an error may interrupt preceding playback.
Late tool declarations are refused and never executed. No fallback/retry replays audio.
The owner approved these streaming failure semantics and the necessary host-core IPC
changes on 2026-12-17.

Early projection is restricted to plain prose with unambiguous sentence endings.
Structured Markdown, addresses, code and incomplete prose retain final projection.
The existing two-sentence/120-character limit, isolated context, cancellation,
process deadline, playback deadline and half-duplex capture gate remain enforced.

Diagnostics contain numeric elapsed milliseconds only, measured from the host's
acknowledged capture stop: first text delta, first projected sentence, first Cloud
audio bytes, first complete validated audio, first sent Opus frame, and completed
answer. First frame is a transport measure, not proof of physical audible output.
Timing events never contain text, audio, credentials or upstream error bodies.

The endpoint quiet threshold changes independently from 12 to 8 frames (720 to
480 ms). Its commit is separately revertible. Pairing, wake and follow-up timers
are outside this change.

## Private IPC

`device.voice` with `action: "chat_stream"` takes the same conversation, request
and text fields as `chat`. It uses the same local-caller admission and lifetime.
The existing `/internal/control` response is newline-delimited JSON for this action:

- `{"event":"first_text","at_ns":123}`: first visible model text; no text content.
- `{"event":"sentence","at_ns":124,"text":"Complete sentence!"}`: one projected
  sentence; at most two events and at most 120 characters in total.
- `{"event":"result","result":{...}}`: the existing validated control-result
  envelope; success carries the matching request id, failure the existing code/reason.

`at_ns` is the same machine's monotonic clock. The plugin stores only elapsed
millisecond offsets, never the sentence events themselves. Speech replies add
`first_audio_at_ns`, the first received Cloud response bytes, to their complete
WAV payload. This value is available only if the speech request succeeds.

A bounded queue joins the streaming producer to its response. EOF without a result,
a malformed event, a changed final projection or a late refusal terminates the turn.
Disconnect cancels and joins all model, HTTP writer and synthesis tasks. Sentence
WAVs are consumed in order by `_play_sentences`, independently of text generation;
`_play` owns pacing and the single existing firmware start/stop/drain envelope.

## Validation

- Projection owns the contract that only complete safe sentences are emitted once,
  including arbitrary provider chunk boundaries; existing final-only tests do not
  cover partial Markdown or later changes to an emitted prefix.
- Real provider streaming, Unix IPC, Cloud WAV and Opus tests prove first playback
  precedes model completion and a later sentence's synthesis. Synthetic upstream
  delays compare the old serial critical path with first-frame arrival.
- Fault tests prove failure/timeout/disconnect cancels all owned work and no failed
  sentence or stale follow-up crosses the wire. Existing tests cover serial calls,
  not concurrent model/synthesis/playback ownership.
- Numeric-only diagnostics and both complete-WAV response shapes are checked without
  contacting either live TTS model. All HOME/AVIBE_HOME/XDG/TMPDIR paths are isolated.
- Real microphone pause handling, acoustic first sound and both deployed TTS models
  remain manual acceptance gates; no installation or device access is authorized.

## Work

- [x] Add content-free first-response timing and bounded sentence IPC.
- [x] Pipeline complete sentence synthesis and playback with cancellation tests.
- [x] Change quiet threshold in its own commit and verify pause boundary.
- [ ] Focused tests, lint, exact-head CI and Codex review; hand back without merging.
