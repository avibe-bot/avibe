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

Direct audio and confirmed handoff transitions are released at response completion.
If the later input transcript explicitly requests Vibey and no consultation occurred,
append a transition and consultation after the direct audio and record a post-response
handoff. This preserves first-sound latency when input transcription arrives late,
as approved on 2026-12-17 at 14:10. Only one consultation is permitted per turn.

## Boundaries

- Cloud locks model, voice, search disabled, manual turns and the single function.
  The host supplies instructions and complete recorded input audio, never provider
  credentials or model/tool configuration. The backend lane owns the final WS spec.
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

This branch temporarily includes the sentence pipeline dependency from PR #5735.
After that PR merges, rebase only realtime commits onto current master. Open one
separate English PR with the five approved behavior changes, exact-head CI and
Codex review. Keep #5735's independent review/CI loop alive until it is delivered.

- [ ] Align the backend WS contract and reusable segment event shapes.
- [ ] Implement host session lifecycle, routing, v2 records and cancellation.
- [ ] Extend the existing listener pipeline with realtime-first fallback.
- [ ] Add replay/contract/timing fixtures and update user documentation.
- [ ] Rebase onto merged dependencies, open PR, complete exact-head gates.
