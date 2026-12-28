# Surface text pull implementation contract

Original red-test base: PR1a `59c24c2d4854a737ddbac4eec0237eb80767e2e4`.
Reviewed integration base: PR1a `c96cbdf1170e7fa692344017da90ff7a0bbb749a`.
PR1a merged as `b0d48a607b`; PR2 integrates onto master without a migration.
The frozen push model `a89a3391026e48ba5adb7f097ed01888c0a69d38` is reference only.

## Behavior and boundaries

The adapter is the only text recovery owner. Server responses follow explicit
input.text or request.status frames; no follower, poller, text retry timer,
baseline, retained observation slot or unsolicited output event exists. Pagination
references are bounded connection-local data, not observers.

Caller STT -> authenticated input -> ordinary atomic request/Delivery admission
-> SessionTurnManager -> committed Web result -> authorized page -> adapter
client-owned presentation or TTS. Later inputs steer like Web. Exact retries
reuse durable work; status is a pure read and lifecycle survives projection
failure. Recipient filtering precedes pagination limits. Unaddressed mixed-Turn
output is withheld conservatively; addressed output needs durable input mapping.
Display uses the current Bot name, falling back to its last valid ready name.

## Owner decision and security

On December 29, 2026 at 02:01 Asia/Shanghai, the Owner chose local bearer-only
adapter admission. Agents already run as the user, so additional adapter
executable checks offer little protection. The process boundary is management:
Agents cannot invite, rotate or revoke credentials. Adapter connections still
require a valid Surface bearer and the existing direct numeric-loopback/native
header fence; LAN, proxy, browser and account-tunnel ingress remain refused.
The single peer-policy seam permits that local path and retains real endpoints
for a future Owner-opt-in executable policy. It does not scan adapter processes.

Controller relay requires current control IPC authentication, recorded by the
middleware in trusted scope, plus independent Surface-bearer authentication.
Headers cannot assert trusted scope. The UI relay PID is not adapter identity.
Management continues to classify real kernel UDS identity or TCP endpoints before
body/mutation, using the shared #6810 classifier with both Controller/UI roots.
Private redemption is internal to that same admitted Owner call.

Credential protocol/policy, strict generation and installation identity are
independent of runtime capabilities. Old/malformed/incompatible credentials are
fixed 401; actual storage faults stay 503. Binding/epoch tombstones and existing
installation identity preserve rollback/reset fences without migration changes.
Revocation does not automatically retire accepted durable work; changing that
policy remains a security-owner decision.

## Delivery scope and evidence

The delivered interface is the raw text protocol in `docs/surface-text.md`.
There is no bundled Python playback client. Clients own STT/TTS, polling,
reconnect and provider cleanup. Durable output identifiers, revisions and scalar
offsets describe text, not audio delivery. Documentation includes Owner enrollment,
bearer authentication, open/input/status/heartbeat frames and same-ID recovery.
The scratch QUICKSTART-en.md mirrors that guide.

The prior client-bearing head is retained locally at
`refs/backup/surface-v1-text-poll-with-example-24d850`
(`24d850555353e3ab3d93bc50a1454770749d32bf`). Its implementation and client-only
scenarios are outside this PR. Mixed tests retain real server consumption using
raw frames. The removal changes no server code, shared Delivery/Turn behavior,
authorization, credential policy or wire fields.

The Controller handoff stays bounded to 128 in-progress attempts, deduplicated
per Delivery. Each wake enters the shared dispatcher directly, without a private
FIFO or retry timer. The reserved-work ordering test consumes Surface and Web
inputs at the backend. A slow Session lookup before shared admission may still
allow a later input to overtake it; Web shares this gap. That issue is tracked
separately from this scope and is not claimed fixed.

Registered provenance reaches only the model input header, with the once-per-
context explanation that Avibe cannot identify the person behind a connected
line. TCP management requires positively resolved caller identity; adapter
connections retain bearer-only admission.

Hermetic server/protocol/process/IPC/cold-import tests, relevant broad validation,
Ruff and diff checks precede independent exact-head review. The PR checklist
maps every requirement to code and named behavior tests, distinguishing inherited
transport limits and native Windows evidence gaps. New-head CI, Codex and human
acceptance are required after push; previous-head passes do not transfer.

Authoritative scope decisions, historical findings, red/green evidence and
verification gaps remain in `~/.avibe/scratch/voice-surface/ERRORS.md` and
`PR2-REVIEW-CLOSURE-en.md`. No merge, live provider, device or service action is
authorized by this implementation contract.
