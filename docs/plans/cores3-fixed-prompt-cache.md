# Fixed CoreS3 prompts

A repeated handoff or completion notice should skip synthesis without playing a
previous voice after a change. The host owns the cache. There is no preload,
Store or database change, new board message, or extra network probe.

## Contract

The managed Session owner marks only `sessionHandoff`, `sessionHandoffGeneric`,
`sessionNotHeard`, `sessionCompletedNotice` and `sessionCompletedNoticeGeneric`.
The only substitution is the bound partner's display name. Other replies,
including local rules, controls and results that happen to say the same words,
use ordinary synthesis. The owner sends a fresh `prompt_ref` with the sentence
or notice. A completion notice resolves the current localized name under the
binding, even if the language changed since handoff. The listener echoes it
with `speech(text)` over private IPC. Absent references retain the old path.
A reference is valid only for the current prepared single-part envelope,
verified peer, binding and exact text. A new
notice replacing a result has its own reference even when the request ID is
reused. Recheck the local rendering and voice before using prepared audio.
A rename withdraws a prepared named prompt but does not invalidate an unnamed
retry cue or generic notice. Voice, language and pairing remain part of every
prompt's identity and are checked at the existing playback gates. The same
receipt rules apply, with no new first-frame grant for firmware or envelopes
that did not have one.

The host stores a bounded set of private files under
`state/device-prompt-cache/v1`. A key covers the pairing, instance, backend,
prompt, language, rendered name (only when spoken), exact text and requested
voice. The server's opaque validator binds the effective voice and
configuration. No credentials or user input go to disk. Verify the key,
record integrity and WAV before sending a validator. Treat broken records or
unavailable storage as misses. The key uses the resolved pairing identity and
the sealed credential generation, when present. Re-pairing with a new
credential on the same instance makes prior entries ineligible and withholds
any fixed audio prepared under the previous pairing. Neither the credential
nor the pairing fingerprint is stored as a separate field. Old files age out
under the same limits. The directory is owner-only (0700), with 0600 records.
Serialize updates under the directory lock and atomically replace a single file containing the
validator, WAV and a key-bound checksum. Reject links, cap storage at 32 files
and 8 MiB including temporary writes, and evict the oldest writes first. The
only ignored foreign entry is Finder's regular, single-link, user-owned
`.DS_Store`; it is never read, counted or removed. Disk work runs off the event
loop with a short wait limit.

Backend #664 (merged as `97d9087d87f06d8a0eae145f8d5cecef8b039608`): send the usual
paired POST to `/v1/audio/speech`, optionally with `X-Avibe-Speech-Config`.
Only a bodyless 204 with exactly one matching `v1:` plus 64 lowercase hex
characters authorizes reuse of that request's local WAV. The backend checks
current authority, configuration and quota at request time. A 200 WAV with a
single valid validator replaces the record. A 200 without one plays normally
without caching. Only a managed fixed prompt on the default WAV path can use
this cache. Read-aloud keeps `X-Avibe-Speech-Use: read-aloud` and, when
requested, `Accept: audio/mpeg`. A dynamic reply or any request with a speech
use or MP3 preference neither sends a validator nor stores WAV, even when a
service falls back to WAV. A 422 voice retry omits both voice and validator,
keeps the original use and format headers, and never fills the cache. Failures
never authorize cached audio. Keep the original request budget and error
handling, including typed quota and configuration failures and short-clip
recovery. Configuration freshness is measured at the
cloud check, not guaranteed across subsequent remote configuration changes.

## Verification

Exercise the paired TLS listener, kernel UDS and a local HTTP stand-in. Compare
cold and warm requests, change the effective cloud voice and local identity,
reject malformed or unauthorized hits, and verify that only matched drains
settle results. Exercise old clients, damaged storage, concurrent writers and
cancellation. Report simulated timing separately from production latency.

Keep the instance, board binding and voice unchanged when replacing a plaintext
pairing credential. The next POST must omit the old validator, and a clip
already prepared before the change must be withheld before `tts/start`.
Separately, return a matching 204 with no bytes but invalid body framing to
exercise the host's own framing checks.

Run `pytest -q -s tests/test_device_prompt_cache.py` with the isolated managed
listener fixture and a local Opus library. The timing case measures from the
start of simulated capture to receipt acceptance, including the fixed capture
and playback overhead. Its synthetic provider waits 250 ms on synthesis only;
this is a comparison of the two paths, not a production latency estimate.
