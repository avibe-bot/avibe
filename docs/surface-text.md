# Local Surface text protocol

An Owner registers a local adapter once. The adapter then connects over direct
loopback with its Surface bearer; no adapter process or executable check is
required. The examples below describe this local contract. Validation uses
isolated test state; no live Twilio call or device operation has been performed.

An adapter (for example a Twilio application using its own STT and TTS) runs on
the Avibe host. Whoever can speak into this adapter submits words **as the
Owner**, with the same authority as the Owner's Web composer. The adapter must
independently authenticate that person before submitting any transcript. For a
phone line, caller ID or a phone-number allowlist may prefilter calls but is not
sufficient authentication; use an independent verification step. A Surface
bearer authenticates the adapter, not the person speaking to it.

It submits final transcripts and reads committed sentences:

```text
caller audio -> adapter STT -> input.text
adapter request.status -> committed text page -> adapter TTS -> caller audio
```

The Bot uses ordinary admission and SessionTurnManager. Later STT finals steer
the working Turn just like Web. The model input header identifies the registered
kind and display name, such as `through the phone "Local phone"`, from trusted
admission facts. A once-per-context explanation says
`[through: a line your user connected; Avibe cannot tell who speaks into it]`,
so the Bot can consider the speaker's uncertain identity before an irreversible action. The transcript and
Web text remain intact; Web dictation keeps its existing header.
Final replies remain visible in Web. This path
has no audio frames, interruption, playback cursor, public/LAN listener, public
redeem, account tunnel, provider changes or firmware integration.

## Owner enrollment and connection

Use a native WebSocket client on the Avibe host. Generate a random 32-byte
base64url bearer without padding, store it privately, and register only its
lowercase SHA-256 digest. For example, run this one-time preparation in a private
working directory; it refuses to overwrite the named file and prints no bearer:

```bash
python - <<'PY_CREDENTIAL'
import hashlib, json, os, secrets
bearer = secrets.token_urlsafe(32)
fd = os.open("surface-credential.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as stream:
    json.dump({"bearer": bearer}, stream)
print(hashlib.sha256(bearer.encode("utf-8")).hexdigest())
PY_CREDENTIAL
# Run in the Owner's own terminal, using the printed digest:
vibe surface invite --kind phone --name 'Local phone' --bot main --credential-digest PASTE_DIGEST
```

The Owner command returns the registered `surface_id`; retain it for management.
The bearer stays with the adapter. To rotate, prepare a different credential in
a different private file, register its digest, then use that new bearer:

```bash
vibe surface rotate SURFACE_ID --credential-digest NEW_DIGEST
vibe surface revoke SURFACE_ID
```

Connect to `ws://127.0.0.1:5123/api/surfaces/v1/conversations`, adjusting the port
to the instance configuration. Use the exact path, no query string, and a numeric
loopback address. Supply `Authorization: Bearer <value from the private file>`;
disable proxies and omit Origin, cookies, subprotocols and forwarded headers.
Do not put the bearer in a URL, log, model prompt or shared transcript. A native
client library supplies the ordinary WebSocket upgrade headers.

Send this text frame within five seconds of the successful upgrade:

```json
{"type":"surface.open","protocol":"avibe-surface-v1","target":{"bot":"main","conversation":{"kind":"main"}}}
```

Wait for `surface.ready`. It contains `surface_id`, `connection_id`, the routing
`target`, `context_policy`, `limits`, and the current `manifest`. Display the current
name from `target.display_name`, rather than the routing handle. Check
that the manifest advertises `input.text`, `request.status` and
`committed_sentences` before sending text. The target must match the registered
Bot; only its main conversation is supported.

While connected, send a heartbeat during idle periods (for example every 15
seconds); each receives the same frame back. Frames reset the 45-second idle
deadline, and heartbeats must be at least 250 ms apart:

```json
{"type":"heartbeat"}
```

There is one active connection per Surface and at most 32 for this instance.
A stalled old connection can cause `surface_already_connected` (409) on reconnect
until its deadline expires. End normally with this frame or the WebSocket close
handshake:

```json
{"type":"close"}
```

## Explicit-frame protocol

After the authenticated open handshake, send final transcript text and request
its durable state. These are separate frames, each with one correlated reply:

```json
{"type":"input.text","request_id":"call-001","text":"Final STT transcript."}
{"type":"request.status","request_id":"call-001"}
```

IDs match `[A-Za-z0-9_.:-]{1,128}`. Text is nonblank, at most 2,000 characters,
with no control characters except tab/newline/carriage return; frames are at most
4,096 UTF-8 bytes. Measure the UTF-8 encoded frame before sending it; a frame above the byte
limit closes the connection. JSON Unicode escaping can increase its byte size. Text is trimmed before admission and idempotency comparison.
An exact retry under the same Surface returns the same durable request with
`duplicate:true`; conflicting content is permanent. Failed dispatch can re-wake
that same reserved Delivery. Status never submits work or acquires a writer.

Every explicit frame with a syntactically valid ID receives one correlated
`input.accepted`, `request.status`, or `request.error`, except authorization
failure closes the connection. The server sends no unsolicited text/turn events
and owns no text follower, poller, baseline, retry timer or observation slot.
After durable reservation, a bounded Controller dispatcher hands each Delivery
to the existing admission/Turn owner without blocking socket reads. It retains
at most 128 in-progress Delivery wakes and deduplicates exact retries.
Every wake enters the same dispatcher used by Web immediately; shared
Delivery admission owns ordering, with no Surface-specific queue. A slow Session
lookup before that shared admission can still allow later inputs to reach the
Bot first; Web has the same gap for concurrent sends. This path does not promise
strict ordering before shared admission completes.
Each wake gets one attempt; no timer
retries it. A full handoff returns the reserved lifecycle plus a retryable
unconfirmed-dispatch receipt. Status never schedules a wake. Socket disconnect
releases transport resources while accepted work continues; Controller shutdown
ends local attempts without deleting their durable reservations.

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

## Same-ID recovery and client responsibilities

Persist the request ID and exact submitted text before sending. A new ID means
new work. If a send or its receipt is lost, reconnect with the same bearer,
repeat `surface.open`, wait for `surface.ready`, then query the same ID:

```json
{"type":"request.status","request_id":"call-001"}
```

This reads durable text and lifecycle without submitting work. A permanent
`request_not_found` means no reservation is visible under that Surface. To submit
or retry an uncertain reservation, send the identical original input frame:

```json
{"type":"input.text","request_id":"call-001","text":"Final STT transcript."}
```

An existing reservation returns `input.accepted` with `duplicate:true` and the
same `delivery_id`. This includes a reservation created on this connection whose
first receipt was lost or failed. A duplicate receipt cannot identify which
connection originally submitted it and says nothing about audio playback.
Changing the text under that ID produces permanent `request_conflict`.
When `dispatch_pending` remains true, an exact input retry may re-wake the same
reserved Delivery; a status read never does.

Poll `request.status` while work is active. Fetch any `outputs_cursor` pages with
that same request ID; copy the opaque value from the preceding receipt:

```json
{"type":"request.status","request_id":"call-001","outputs_cursor":"COPY_CURSOR_FROM_RECEIPT"}
```

Once the page sequence finishes, start the next poll without a cursor to see
revisions. Cursors do not survive reconnect. `completed:true` ends the lifecycle,
but inspect `outputs_complete` separately. If projection failed, keep the durable
receipt and recover text with a later explicit status read. A retryable
`request.error` is a failed frame, not evidence that the input did not commit.
Back off boundedly (for example 0.25, 0.5, 1, 2, 4, then 5 seconds) and keep the
same ID and payload. Permanent errors require caller action. Authorization
failure closes the socket; check the reason and correct the credential or
connection setup instead of retrying it indefinitely.

Avibe exposes this text protocol without a bundled playback client.
Client implementations own polling, receipt correlation, heartbeat scheduling,
reconnect, provider deadlines and TTS. Recovering text does not authorize or
acknowledge replay. `output_id`, `revision`, sentence index and Unicode offsets
identify text, but cannot determine what an earlier connection actually played.
Choose an explicit playback/replay policy; do not infer it from `duplicate` or
`completed`. Clients must manage TTS cancellation and any partial playback,
including exceptions during provider cleanup, without leaving shutdown waiting
for a retry decision. STT and TTS providers are outside this wire contract.

## Refusals, disconnects and frame errors

Distinguish an HTTP refusal before upgrade, a close after upgrade, and a
correlated `request.error` on an open socket. Where the server and client support
WebSocket denial responses, an HTTP refusal includes JSON `{"code":"..."}`.
Some transports expose only an upgrade failure; some client libraries omit the
body or close reason. An abnormal disconnect can also have no close frame.
Do not assume these details are always available, or treat a missing reason as
proof that a request was not committed.

| Boundary | Status or code and reason | Client action |
| --- | --- | --- |
| Before upgrade | HTTP 401, `surface_unauthorized` | Check the bearer and credential compatibility policy. An old, revoked or reset credential needs current Owner enrollment; do not loop on the same invalid credential. |
| Before upgrade | HTTP 403, `surface_unauthorized` | Correct the endpoint, direct-loopback transport and native headers first. Changing keys does not remove ingress restrictions. For Owner management, the calling process must also be admitted. |
| Before upgrade | HTTP 409, `surface_already_connected` | Let the previous connection close or expire, then retry with bounded backoff. A second socket cannot take over the existing slot. |
| Before upgrade | HTTP 429, `connection_limit` or `surface_busy`; HTTP 503, `surface_registry_unavailable` or `surface_transport_unavailable` | Retry with bounded backoff and an application deadline or attempt limit. Preserve the original request IDs. |
| After upgrade | WS 1008, `surface_unauthorized` | Check current credential authority before reconnecting; rotation, revoke, reset or binding changes can invalidate an open connection. |
| After upgrade | WS 1008, `open_timeout`, `heartbeat_timeout`, `heartbeat_rate_limit` or `connection_timeout` | Correct open/heartbeat timing or transport stalls before reconnecting. Send open within 5 seconds; heartbeats must be at least 250 ms apart. Recover uncertain work by the same ID. |
| After upgrade | WS 1008, `invalid_frame`, `invalid_payload`, `target_mismatch` or `unsupported_protocol` | Correct the frame, JSON, registered Bot target or protocol before reconnecting. Malformed JSON and duplicate keys close the socket. |
| After upgrade | WS 1009, `frame_too_large` | Reduce the UTF-8 frame to the 4,096-byte budget before sending. If text changes, use a new ID only after reconciling whether the original request exists. |
| After upgrade | WS 1013, `surface_registry_unavailable` | Retry connection with bounded backoff, reopen and query the same request ID. |
| After upgrade | WS 1011, `surface_transport_unavailable`, or an abnormal disconnect without a usable reason | Treat the transport as interrupted, not the work as failed. Reconnect with bounded backoff, reopen and query status using the same ID. |
| Open socket | `request.error` with `request_id`, `code` and `retryable:true` | Retry the same explicit frame with bounded backoff. An input reservation may already exist; never allocate another ID merely because its receipt failed. |
| Open socket | `request.error` with `retryable:false` | Correct the indicated request problem. For `request_conflict`, query the original ID instead of overwriting its text; for `request_not_found`, submit only if work is intended. |

The close reasons above cover common recovery decisions; WS 1008 alone is not
enough to classify the failure. Incomplete projection is different again:
`input.accepted` or `request.status` can retain lifecycle while carrying
`outputs_error` and `outputs_complete:false`. Inspect that receipt instead of
discarding it as a failed connection. For `invalid_output_cursor`, restart the
status read without the cursor; a new connection cannot use an old cursor.

## Connection and management authority

On December 29, 2026, the Owner chose bearer-only local adapter connections.
Agents already run as the user, so an additional adapter executable check offers
little protection. The process boundary is management: Agents cannot issue,
rotate or revoke their own Surface credentials. Possessing a valid bearer grants
access to that Surface's bound Bot; keep the credential private.

The Surface route accepts only direct numeric-loopback peers with local Host
and native headers. This fence runs after uvicorn has parsed headers. The shared
UI listener may bind LAN/wildcard for other features, and its inherited header
read has no explicit deadline; Avibe does not bound that pre-ASGI exposure.
Browser Origin/cookies/subprotocols, forwarded/proxy headers, LAN and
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

## Validation and limits

Run `python -m pytest tests/scenarios/surface_v1 -q`. Hermetic tests use isolated
homes, SQLite, real local listeners, raw WebSocket frames, admission/Turn
management and fake backend responses. They cover protocol recovery, shared
Surface/Web ordering after admission, provenance, authorization and resource
handoff. They do not implement or validate an STT/TTS application.

Windows management has contract coverage with simulated TCP endpoints, but no
native Windows execution has verified it. Slow-header/idle-timeout/connection-limit
expiry and stale-slot reconnect tests remain gaps in inherited transport coverage.
Server SQLite/projection work uses `asyncio.to_thread`; a cancelled connection
does not join its running executor work. Index-bounded statements and atomic
idempotent reservation reduce the risk, but SQLite busy timeout only bounds lock
waiting, not total wall-clock time. A backend wake has no deadline and can hold
one of the 128 handoff slots. Real backend latency, Controller restart/reservation
recovery, live providers and devices remain unverified. Before shared admission
finishes, a slow Session lookup can allow later input to reach the Bot first;
clients must not assume strict send order at that boundary.
