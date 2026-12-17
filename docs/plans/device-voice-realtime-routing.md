# Device voice realtime routing

## Change contract

The host owns one Cloud-proxied realtime session per device conversation. Normal
conversation is answered by the configured Cloud realtime model in the target
Bot's name. The only internal consultation is `ask_vibey(question)`; it calls the
existing isolated text-only generation path with the target Bot's model. Vibey's
speech-projected text is synthesized verbatim by the existing whole-WAV endpoint,
never returned to the realtime model for paraphrasing or pronunciation.

Reuse the sentence pipeline's private NDJSON stream and ordered WAV consumer for
both realtime audio segments and synthesized sentences. Keep the firmware's single
half-duplex playback envelope. No streaming capture, interruption, model switching,
search, device access, live paid requests, deployment or installation is included.

A realtime failure falls back once to transcription, the isolated Bot answer and
whole-sentence synthesis within the existing processing/playback budgets. Previously
sent realtime segments are never replayed. The fallback can follow an audible
realtime prefix; it cannot erase audio already played. A failing fallback uses the
existing terminal connection-close behavior. Abort/disconnect never triggers fallback.

Realtime PCM is released in 600-ms audio segments before response completion,
using the same ordered player as complete synthesized Vibey sentences. A shorter
final PCM tail is flushed at `response`. This implements the 14:38 scope clarification.
If the later input transcript explicitly requests Vibey and no consultation occurred,
append a transition and consultation after the direct audio and record a post-response
handoff. This preserves first-sound latency when input transcription arrives late,
as approved on 2026-12-17 at 14:10. Only one consultation is permitted per turn.
The backend retains one upstream session for continuous context. Successful
consultations append original Vibey text using the acknowledged `handoff_context`
update after `turn_done`; this runs alongside playback and never generates speech.
A context-update error closes only that socket, preserving the obtained answer.
Consultation provider/refusal and synthesis failures retain the sentence pipeline's
terminal close behavior, including late tools; they do not re-run the failed answer.
Only the realtime exchange has the short 10-second attempt limit. A consultation
uses the listener's remaining 40-second processing budget. Expiry cancels its IPC
and closes playback without retranscribing or starting another answer.

## Boundaries

- Cloud locks model, voice, search disabled, manual turns and the single function.
  The host supplies instructions, complete recorded input audio and consultation
  context, never provider credentials or model/tool configuration. The backend lane owns the final WS spec.
- One playback consumer accepts ordered complete WAV segments. Realtime PCM is
  framed into validated WAV segments; consultation sentences retain complete-WAV
  synthesis before playback. Total audio and time remain bounded.
- Device-chat records move to version 2; version 1 records remain readable.
  Store input transcription, generated/spoken transcript provenance, routing,
  fallback status, original Vibey text and playback completion. Do not claim an
  interrupted segment's transcript proves acoustic delivery. Final input transcript
  must land before a successful turn record is finalized.
- Durable records are transcripts, never executable jobs or tool authorization.
  Realtime has one fixed internal consultation; Vibey continues to have no tools.
- No filesystem instructions, shared Bot history or credentials enter prompts.

## Protocol coordination

The host adapter is initially driven by synthetic normalized replay events: input
transcript, output transcript, PCM audio, consultation, response completion, and
terminal error. Wire names and framing will follow the backend's English WS contract.
Input transcription and response completion are independent barriers; EOF before
both complete is a failed turn. Unknown functions fail closed and trigger fallback.

Private IPC extends the existing `device.voice` NDJSON stream with bounded audio
segments alongside projected sentence events. It must use the same admission,
cancellation and ordered playback path as the existing sentence stream.

## Validation

Use isolated HOME, AVIBE_HOME, XDG and TMPDIR with synthetic data only. Replay fixtures
exercise direct speech, consultation with exact projected Vibey text, early/late
realtime failures, fallback failure, unknown functions, explicit naming, delayed
input transcription, cancellation, record compatibility and segment ordering. Run a
real local WS/Unix IPC/device-simulator contract path and synthetic elapsed timing.
No live provider request or physical first-sound claim is permitted.

## Delivery

The sentence pipeline dependency from PR #5735 merged as `a6e66dcfa`.
Only the five realtime commits were replayed onto that master. Open one separate
English PR with the five approved behavior changes, exact-head CI and Codex review.

- [x] Align the backend WS contract and reusable segment event shapes.
- [x] Implement host session lifecycle, routing, v2 records and cancellation.
- [x] Extend the existing listener pipeline with realtime-first fallback.
- [x] Add replay/contract/timing fixtures and update user documentation.
- [x] Rebase onto the merged sentence pipeline dependency.
- [ ] Open the independent PR and complete exact-head gates.

## Local validation evidence

After rebasing onto merged PR #5735, all 283 hermetic voice tests passed on
2026-12-17, including the final fallback record and playback provenance checks.
Fixtures run real local WebSockets, private Unix IPC, provider protocol parsing,
WAV conversion and Opus playback with synthetic data. No provider or device was
contacted. The projected-handoff case checks that original Vibey text is retained
as context while only its existing speech projection is played.

With synthetic model-tail delay 600 ms and whole-reply synthesis delay 400 ms,
serial answer plus TTS reached encoded audio in 1.086 s; the realtime replay
reached the first device frame in 0.054 s (1.032 s sooner). The replay's final
input transcript was deliberately blocked until that first frame. This comparison
excludes endpointing and serial ASR, and is neither a cloud benchmark nor physical
first-sound evidence. Production first sound still includes the 480 ms endpoint,
connection/upload cost and enough returned PCM for a 600-ms first segment.
`realtime_response_ms` reports the full response separately from `first_frame_ms`.
In the separate streaming fixture, first-segment playback began at 0.092 s while
the complete response arrived at 0.623 s, a 0.531 s head start. The fixture holds
the response until a first segment has actually been received by the device
simulator. Failures drop queued unsent segments, retain the already started
segment, and run fallback once. A partial prefix followed by farewell, empty ASR
or short-audio refusal still records playback truthfully.

The first review of `d894e2a726` identified one timeout-ownership defect: an
additional 15-second host timer also covered consultation. Removing that timer
keeps the realtime 10-second limit and the listener's remaining processing
budget. Two new end-to-end regressions passed: a 15.2-second model tail finishes
without another answer, while processing-budget expiry closes and joins the
request with zero fallback transcription. The remaining 148 realtime/host voice
checks also passed after this correction.
