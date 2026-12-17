# Host device voice contract

Backend source: `avibe-backend` commit
`cc9186990c5e184eafc7485856735a6f613a91c3`,
`docs/device-voice-realtime.md`. The backend document owns the wire format.

## Cloud boundary

Connect to `/v1/voice/conversations` using the existing instance/device-secret
headers. Send `start` with instructions and require protocol
`avibe-device-voice-v1` in `ready`. Upload the completed 16 kHz PCM16 mono
recording in sample-aligned Base64 `audio` frames (at most 49,152 bytes each),
then `commit`, all with one fresh request UUID as `turn_id`.

Collect ordered 24 kHz PCM16 audio until `response`, whose transcript describes
that response. Only `ask_vibey` with one nonempty `question` is an accepted handoff.
Both direct speech and a confirmed handoff transition are released at `response`.
If the later `turn_done` input transcript explicitly requests Vibey and the model
did not consult it, append one transition and consultation after the direct audio.
Record this as a post-response handoff; already spoken direct audio is retained. Realtime never
receives Vibey's text. Input transcription and response completion are separate
barriers, and an incomplete turn never becomes a completed transcript record.

One bounded realtime attempt is allowed per turn; no within-turn reconnect/retry.
Its socket is discarded after an error. The next turn may lazily reconnect. After handoff, send no acknowledgement,
cancellation, or function result; wait for `turn_done` before the next audio/commit.
Keep the attempt below the existing processing deadline so fallback has time.
A model connection is per committed turn in the backend; the host/Cloud socket
may persist across turns. This implementation does not assume provider context
survives a turn.

## Private host/listener boundary

Extend the existing `device.voice` private NDJSON stream with `voice_turn`, carrying
`conversation_id`, `request_id`, and the complete Base64 input WAV. Keep the same
control-result terminal envelope, local admission and cancellation ownership.

- `first_text` and `sentence` preserve the sentence pipeline contract.
- `audio` carries one complete validated Base64 24 kHz mono PCM16 WAV plus a
  monotonic timestamp and a segment ID. A direct reply or handoff transition is
  one segment because the routing decision already requires response completion.
- Spoken segments have stable IDs within the turn. The listener consumes audio
  segments and synthesized sentence futures through the same ordered WAV player.
- A playback receipt reports which complete segments drained. Generated text is
  stored separately from confirmed playback. Interrupted audio has unknown
  acoustic coverage and must not be labeled a fully spoken transcript.
- An error before turn completion drops pending realtime segments and starts the
  existing recorded-audio transcription/answer/synthesis fallback once. Complete
  segments already sent are not replayed; audible prefixes cannot be recalled.
  Abort/disconnect cancels the work rather than starting fallback.

## Durable transcript

Version 2 adds route/handoff/fallback metadata, input transcription, original
Vibey text, generated segment transcripts, and playback confirmation. Old version 1
records remain readable; neither version can resume or authorize executable work.
The fixed frontend consultation does not enable tools on the Vibey provider path.
