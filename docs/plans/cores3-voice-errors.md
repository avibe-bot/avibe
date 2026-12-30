# Distinguish unavailable voice from exhausted voice quota

The managed listener currently treats a failed short recording as unheard and
asks the speaker to repeat it. Repeating cannot enable a missing voice service
or replenish its quota. Keep the existing retry for empty transcripts and
ordinary short-clip failures, but end the turn for these two explicit refusals.

The paired host owns classification on the final response, after the existing
one-time 422 retry without a selected voice. The backend contract at
`fb82c9fcb47800a8a4bd28dae669347074bed7a4` is `modelServiceVoiceErrorBody`
in `lib/model-service/runtime.ts`, used by both `/v1/audio/transcriptions`
and `/v1/audio/speech`. Require a small JSON object with exactly these fields:

| HTTP | Operation | `error` | `code` | Private IPC reason |
| --- | --- | --- | --- | --- |
| 503 | Transcribe | `asr_not_configured` | `model_service_not_configured` | `voice_not_configured` |
| 503 | Speech | `tts_not_configured` | `model_service_not_configured` | `voice_not_configured` |
| 429 | Either | `model_quota_exhausted` | `model_quota_exhausted` | `voice_quota_exhausted` |

Read at most 1 KiB with one second for the entire error body, inside the
existing request budget. A stalled, truncated or corrupt body keeps the
known HTTP status and generic failure. Caller cancellation still propagates.
The host localizes the existing IPC error message. The listener records only
fixed reasons in the private diagnostic log. After failed background synthesis
it releases the offer first, then records the failure. No Cloud response
text reaches the device or the log.
The existing board and Web UI have no turn-error display. This change adds
no device frames, settings, or new UI. It leaves admission, playback and
settlement with their existing owners.

Verify the same cases before and after the change using synthetic HTTP,
real managed WSS/UDS, short and normal captures, rejected voice selection,
failed background synthesis, and a subsequent explicit recovery. Check the
wire sequence and the durable result, not just the HTTP classification.
