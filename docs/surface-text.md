# Local Surface text adapter

An Owner registers a local adapter once. The adapter then connects over direct
loopback with its Surface bearer; no adapter process or executable check is
required. The examples below describe this local contract. Validation uses
isolated test state; no live Twilio call or device operation has been performed.

An adapter (for example a Twilio application using its own STT and TTS) runs on
the Avibe host. It submits final transcripts and reads committed sentences:

```text
caller audio -> adapter STT -> input.text
adapter request.status -> committed text page -> adapter TTS -> caller audio
```

The Bot uses ordinary admission and SessionTurnManager. Later STT finals steer
the working Turn just like Web. Final replies remain visible in Web. This path
has no audio frames, interruption, playback cursor, public/LAN listener, public
redeem, account tunnel, provider changes or firmware integration.

## Local example

Use the repository Python environment (the existing `websockets` dependency is
sufficient). Keep the credential and spoken-ID files private. `--init` creates a
mode-0600 file and prints only the digest; the Owner keeps the local CLI authority.

```bash
python examples/surface_text.py --init --credential surface-credential.json
# Owner terminal:
vibe surface invite --kind phone --name 'Local phone' --bot main --credential-digest PASTE_DIGEST
python examples/surface_text.py --request-id call-001 --text 'When is the meeting?'
# Recovery is a pure read and prints durable receipts without invoking TTS:
python examples/surface_text.py --request-id call-001
```

The default endpoint is `ws://127.0.0.1:5123/api/surfaces/v1/conversations`.
Override `--uri` for the configured local port. Only numeric loopback addresses
are accepted by the example. Preserve request IDs across retries. The routing
handle is protocol data; show the current display name from `surface.ready`.

Embedding supports multiple submissions while receiving and speaking on one
socket. Supply asynchronous STT/TTS callbacks; the example never captures audio.

```python
import json
from pathlib import Path
from examples.surface_text import TextClient

async def conversation(stt_finals, tts_say):
    credential = json.loads(Path('surface-credential.json').read_text())
    client = TextClient('ws://127.0.0.1:5123/api/surfaces/v1/conversations',
                        credential['bearer'], seen_path=Path('surface-spoken.json'))
    async with client.open(tts_say):
        request_ids = []
        async for request_id, text in stt_finals:
            await client.submit(request_id, text)
            request_ids.append(request_id)
        for request_id in request_ids:
            result = await client.wait(request_id)
            if not result['outputs_complete']:
                print('Output recovery needed:', result.get('outputs_error'))
```

## Explicit-frame protocol

After the existing authenticated `surface.open` handshake, send either:

```json
{"type":"input.text","request_id":"call-001","text":"Final STT transcript."}
{"type":"request.status","request_id":"call-001"}
```

IDs match `[A-Za-z0-9_.:-]{1,128}`. Text is nonblank, at most 2,000 characters,
with no control characters except tab/newline/carriage return; frames are at most
4,096 UTF-8 bytes. The example encodes Unicode directly and rejects an
oversized frame locally before allocating pending work, preserving other requests
on the socket. Text is trimmed before admission and idempotency comparison.
An exact retry under the same Surface returns the same durable request with
`duplicate:true`; conflicting content is permanent. Failed dispatch can re-wake
that same reserved Delivery. Status never submits work or acquires a writer.

Every explicit frame with a syntactically valid ID receives one correlated
`input.accepted`, `request.status`, or `request.error`, except authorization
failure closes the connection. The server sends no unsolicited text/turn events
and owns no follower, poller, baseline, retry timer or request slot.

Receipts contain `delivery_id`, `state`, `dispatch_pending`, `completed`,
`outcome`, `reason`, and, when accepted, `turn_id` and truthful
`stream_request_id`. `original_delivery_id` and `carried` describe ordinary
Delivery carry. Retired work reports `dispatch_unconfirmed` or `not_delivered`.
An unconfirmed wake may add `dispatch_error` and `retryable:true`; retry the
same input frame while it remains reserved.

Output is optional and cannot hide lifecycle. Receipts contain `outputs` and
`outputs_complete`, optionally `outputs_cursor`, `outputs_error` and `retryable`.
Each output row contains:

```json
{"output_id":"durable-message-id","request_id":"call-001","turn_id":"durable-turn-id",
 "revision":"content-revision","text":"Hello 🎧. Ready.",
 "sentences":[{"sentence_index":0,"start":0,"end":8,"text":"Hello 🎧."},
              {"sentence_index":1,"start":9,"end":15,"text":"Ready."}]}
```

Offsets are Unicode scalar offsets into the exact projected text, not UTF-8 or
UTF-16 offsets. Markdown prose is projected without code, HTML, addresses,
internal Agent mentions or Session IDs. Bot mentions use the current display
name, falling back only to the last valid display name from surface.ready. Revisions
identify the exact projected text, including renames and empty withdrawals.

Only committed, visible agent result rows from this Turn qualify. The first
Surface request owns unaddressed output; same-Surface steers share that stream.
When another Surface/Web/IM/Harness input joins the Turn, unaddressed output is
withheld. Explicit answers require durable answer mapping to this Surface's
input. Web publication is independent of this conservative filtering.

Pages filter recipients before LIMIT: at most 16 rows and a soft 30,000-character
budget, always advancing at least one authorized row. A single large row remains
whole; output transport therefore has no fixed byte ceiling. There is no
aggregate output ceiling. Opaque cursors are connection-local, bounded to 128
references, and reveal no foreign recipient identity or count. Read the next
page immediately with the same ID and `outputs_cursor`. A new poll starts at
page zero to see revisions. Invalid/expired cursors preserve lifecycle with a
permanent `invalid_output_cursor`; explicitly restart without the cursor.
Lifecycle/carry/completion changes during reads restart internally, or return a
cursorless incomplete page; `output_context_changed` is never public.

## Client recovery and speech

The adapter alone owns recovery. It polls every 225 ms while active and fetches
remaining pages immediately; polling adds at most one interval before the next
read (transport, projection and TTS latency are additional). Sends, receives and
TTS are independent. It speaks unseen `(output_id, revision, sentence_index)`
only for requests submitted live on this connection. Status-only reconnects
expose durable text through receipts/`observe`, without automatic replay. Same
Surface steers reuse a live initial stream; reconnect does not automatically
adopt an earlier request as live speech.

Permanent request 4xx fails `wait()`. Retryable busy/service failures use the
exact frame and ID with delays 0.25, 0.5, 1, 2, 4, 5, 5… seconds; success resets
the sequence. Authentication closes and fails pending waits. There is no
credential retry loop. Terminal lifecycle plus failed projection resolves
`wait()` with `completed:true`, `outputs_complete:false`, `outputs_error`.
Later explicit status recovery can fetch remaining durable text. `observe`
receives every page; `wait()` returns the terminal page/receipt and drains TTS.

The local spoken-ID file records an initiation before calling TTS, so a crash
can lose speech rather than replay it. Revised queued sentences are discarded;
already-started speech is not interrupted. This is not an audio delivery or
playback acknowledgment protocol.

## Connection and management authority

On December 29, 2026, the Owner chose bearer-only local adapter connections.
Agents already run as the user, so an additional adapter executable check offers
little protection. The process boundary is management: Agents cannot issue,
rotate or revoke their own Surface credentials. Possessing a valid bearer grants
access to that Surface's bound Bot; keep the credential private.

The UI accepts only direct numeric-loopback peers with local Host and native
headers. Browser Origin/cookies/subprotocols, forwarded/proxy headers, LAN and
account-tunnel ingress are refused before relay. The adapter sends only its
Surface bearer. UI-to-Controller relay additionally uses the current private
control IPC bearer; Controller middleware records that verified authority in
server scope, then the route authenticates the Surface bearer separately.
Client identity headers cannot replace either credential. The Controller never
uses the UI relay's process identity as the adapter's identity.

Controller management classifies the real calling process before reading the
request body. POSIX uses kernel UDS peer UID/PID/executable identity from the
Controller transport; Windows uses the actual loopback TCP endpoints. Both use
one process ancestry classifier, including both Controller and UI runtime PID
roots even when those processes are independent. Agent callers, absent identity and failed
identity resolution receive fixed `surface_unauthorized` (403). Headers and body
fields cannot supply this authority. The existing #6810 classifier is a process
fence, not an operating-system sandbox.

Owner terminal invite/rotate completes private redemption inside that same
admitted Controller call. No redeem HTTP route remains. Failure before redemption commits
leaves the previous credential unchanged; unused invitations expire normally.
Revocation still uses the ordinary serialized registry fence.

Credentials are stamped with `credential_policy: owner_process_v1` and the
credential generation and existing installation identity in the persisted manifest. Pre-policy credentials
are invalid. Protocol/policy mismatch, malformed manifests and an old writer's
rotation without a matching policy generation return fixed
`surface_unauthorized` (401). Actual storage failures remain fixed
`surface_registry_unavailable` (503). Runtime capabilities are independent of
credential policy: capability additions/removals do not invalidate compatible
credentials, and `surface.ready` advertises the current runtime manifest.

Reset/upgrade tests cover PR1a local epoch retirement, no-policy issuance and
old reset writers that only record binding retirement. Restoring an old paired
configuration cannot revive credentials: both binding and epoch tombstones are
checked. Standalone credentials also pin the existing installation identity,
which old reset versions delete; authentication never recreates it. New Owner
enrollment under current policy is required.

A single peer-policy seam receives the real loopback client/server endpoints.
Its default permits the existing local bearer path without scanning processes.
It remains the extension point for a future Owner-opt-in executable policy;
no executable allowlist or Agent classification is applied to adapter connections.

Credential revocation fences access but does not automatically retire already
accepted durable work; changing that policy requires the security owner.

Validation: `python -m pytest tests/scenarios/surface_v1 -q`. The tests use
isolated homes, SQLite, real local listeners/admission/Turn management and fake
STT/TTS/backend work. No live Twilio call or device has been tested or authorized.
