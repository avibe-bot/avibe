# Host device voice contract

Backend source: `avibe-backend` commit
`1a391f04848aa51725a0268c2b9ab4add37c334e`,
`docs/device-voice-realtime.md`. The backend document owns the wire format.

## Cloud boundary

Connect to `/v1/voice/conversations` using the existing instance/device-secret
headers. Send `start` with instructions and require protocol
`avibe-device-voice-v1` in `ready`. Upload the completed 16 kHz PCM16 mono
recording in sample-aligned Base64 `audio` frames (at most 49,152 bytes each),
then `commit`, all with one fresh request UUID as `turn_id`.

Accumulate ordered 24 kHz PCM16 into 600-ms audio segments (28,800 bytes) and
release each segment immediately through the existing WAV playback channel.
`response` flushes any shorter final segment and supplies the complete spoken
transcript and routing decision. First playback does not wait for this frame.
Only `ask_vibey` with one nonempty `question` is an accepted handoff.
If the later `turn_done` input transcript explicitly requests Vibey and the model
did not consult it, append one transition and consultation after the direct audio.
Record this as a post-response handoff; already spoken direct audio is retained.
Vibey's original text is synthesized through the existing projection, never regenerated
by the realtime model. Input transcription and response completion are separate
barriers, and an incomplete turn never becomes a completed transcript record.

One bounded realtime attempt is allowed per turn; no within-turn reconnect/retry.
Its socket is discarded after an error. The next turn may lazily reconnect.
One upstream model session retains up to four recent question-answer pairs until
the Cloud socket closes.
After `turn_done` and successful consultation, asynchronously send `handoff_context`
with the original Vibey text (up to 8,192 UTF-8 bytes). A function-only handoff
has no audio and an empty transcript; synthesize the existing localized transition
before the Vibey sentences. Include optional `transition` (at most 512 UTF-8 bytes)
in the context update only when the host synthesized it, including supplemental
handoffs. Require the matching
`context_saved` before the next recording. Updating context does not generate speech.
If this update fails, discard the socket while finishing the already obtained answer;
the next turn reconnects. Send no provider-native acknowledgement, cancellation or
function result. Keep the realtime attempt below the existing processing deadline
so fallback has time.

## Private host/listener boundary

Extend the existing `device.voice` private NDJSON stream with `voice_turn`, carrying
`conversation_id`, `request_id`, and the complete Base64 input WAV. Keep the same
control-result terminal envelope, local admission and cancellation ownership.

- `first_text` and `sentence` preserve the sentence pipeline contract.
- `audio` carries one complete validated Base64 24 kHz mono PCM16 WAV plus a
  monotonic timestamp and a segment ID. Each realtime segment is 600 ms, except
  a shorter tail flushed at `response`. PCM boundaries have no word alignment;
  these events carry no segment-level transcript. `realtime_response` reports the
  full response arrival time independently of first-segment playback.
- Spoken segments have stable IDs within the turn. The listener consumes audio
  segments and synthesized sentence futures through the same ordered WAV player.
- A playback receipt reports which complete segments drained. Generated text is
  stored separately from confirmed playback. Interrupted audio has unknown
  acoustic coverage and must not be labeled a fully spoken transcript. Attribute
  the full realtime transcript only when every corresponding segment drained.
  A partial realtime prefix followed by fallback has `spoken_transcript=null` and
  `spoken_transcript_complete=false`; `confirmed_spoken_text` retains any known
  complete synthesized sentences without pretending to transcribe the prefix.
- An error before turn completion drops pending realtime segments and starts the
  existing recorded-audio transcription/answer/synthesis fallback once. Complete
  segments already sent are not replayed; audible prefixes cannot be recalled.
  Abort/disconnect cancels the work rather than starting fallback. Consultation
  provider/refusal and synthesis failures preserve the existing terminal sentence
  behavior. A context-only update failure preserves the obtained speech.

## Durable transcript

Version 2 adds route/handoff/fallback metadata, input transcription, original
Vibey text, generated segment transcripts, and playback confirmation. Old version 1
records remain readable; neither version can resume or authorize executable work.
The fixed frontend consultation does not enable tools on the Vibey provider path.
