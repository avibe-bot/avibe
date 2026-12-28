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
sentence deduplication -> caller TTS. Later inputs steer like Web. Exact retries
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

## Evidence and delivery

Authoritative behavior matrix, exact red/green commands, logs and full review
inventory: `~/.avibe/scratch/voice-surface/ERRORS.md`. The old push contract and
pre-decision chronological evidence are archived separately. Runnable contract:
`docs/surface-text.md`, `examples/surface_text.py`; the scratch QUICKSTART-en.md
is synchronized from the documentation.

Prior independent clean heads: pull `349a751e96`, security `7586378470`, and
PR1a semantic rebase `ba78916e6e`. The original clean head is preserved at
`refs/backup/surface-v1-text-poll-pre-rebase-75863784`. The historical findings-bearing heads and their dispositions remain recorded
for the breaker; the current human-review closure is described below.
The bearer decision first changes behavior tests on unchanged ba78916e before
production edits. Real socket tests use production policy, isolated enrollment
and fake STT/TTS/backend work; no live Twilio call or device is involved.

Final integration runs Surface/process/IPC/cold imports, relevant broad suites,
changed-Python Ruff and diff checks, followed by a fresh full-diff exact-head
Claude review. Only then push/open PR to master, request remote review, and
track CI/Codex/human review with a durable combined Watch. No merge, deployment,
installation, service restart or live/device operation is authorized.

## Scoped human-review closure

PM1353/orchestrator1358 authorized one round for cyh's seven requirements after
the third findings-bearing head ecde02c4. The complete inventory and decision
are in scratch PR2-REVIEW-CLOSURE-en.md. A further repeat stops the lane.

Registered Surface facts project only into the model input header; adapters
must authenticate speakers independently of caller ID. Controller handoff is
bounded to128 in-progress Delivery wake attempts, deduplicated per Delivery,
independent of the connection. Each enters the shared dispatcher immediately;
only existing Delivery admission owns order across Surface and Web. It calls the existing persisted
dispatch/admission owner once, never follows output or retries on a timer.
Status is read-only. Unknown TCP process identity fails closed only for Surface
management; adapter bearer policy and general local_caller defaults remain.

Client live speech begins on non-duplicate acceptance in this connection. Status-only is silent on reused IDs.
TTS failures pause one speaker and return visibly; callers explicitly retry once,
skip or abort. Exact sentence text+occurrence within an output preserves spoken
identities across revisions within this connection; revisions still invalidate queued stale work.
Windows has not been verified on a real machine. Polling-cost optimization is
outside this round. Tests-first evidence: closure-red.txt, 9failed/2passed on
unchanged ecde02c4; all review requirements retain their consuming regression.

PM1411/orchestrator1413 authorizes the three-item follow-up to human review on
49bf7a44: remove the Surface-specific FIFO, scope all adapter tasks and waits to
one connection, and explain registered input as a line whose speaker Avibe
cannot identify. Provider cancellation, timeout and exception use the explicit
retry/skip path; intentional close cancels/joins the scope and settles waits.
The shared Delivery/Turn core is unchanged. Red/green evidence and the complete
finding inventory remain in ERRORS.md; independent clean review precedes push.

PM1434/orchestrator1436 reduces the example after repeated executor cancellation
findings at b2c88b3. Playback progress is memory-only for each connection. Remove
spoken-ID files, seen-path/--seen and connection executors entirely. Status
reconnect and a first duplicate acceptance recover durable text silently; exact
retries of work already accepted live in the same connection retain eligibility.
TaskGroup alone cancels and joins connection tasks, including repeated caller
cancellation during provider cleanup. No server fields or Delivery/Turn changes.
Another lifecycle recurrence stops example remediation for PM to remove it from
the PR. Fresh independent clean review is required before push.
