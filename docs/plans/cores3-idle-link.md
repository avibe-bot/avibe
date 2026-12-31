# CoreS3 managed idle link — implementation and acceptance

Contract: CoreS3 idle draft 3.7 and HOST-ACCEPTANCE-en.md. The durable storage
and managed wake-recovery checkpoint is independently reviewed and pinned at
`800f808fe13bd53a1b8c57326345d59a0d01621c`. The idle candidate is a separate
local worktree. No firmware, installation, live service, route-v2, UI, database
migration, or second request/Delivery lifecycle. Push and PR await scope
approval; negotiation is exercised only in isolated managed fixtures.

## Connection authority

Signed admission returns the verified counter. Admission alone never revokes
an existing connection. The managed open finishes fallible reads before
acquiring the epoch under the existing Store flock, which also orders current
drain writers. The listener serializes acquisition against its wire sends.
The Controller acquires the Store epoch and publishes the conversation; the
listener adopts that epoch before sending useful controls. An older signed
counter cannot regain authority after a newer one actually acquired it.

A pending modern open registers its exact managed launch, binding, generation,
counter and epoch before optional timezone resolution or database work. Both
open and exact close carry the same five-second same-host monotonic admission
limit; the existing IPC admission deadline is also enforced. A close can set
that acquisition's cancellation fence without waiting for Store or SQLite,
including during staged owner-file replacement. A close that arrives before
open registration leaves an exact, bounded memory fence only until the
original admission expires. The cap is 128 per registry; on overflow refuse
new acquisitions for the short unmatched fence lifetime instead of evicting a
still-valid fence. Existing acquisitions and owners stay unaffected. A higher
failed candidate does not revoke an independent lower one. Before atomic
replacement the prior owner remains; after replacement only the exact new
candidate can be cleaned up, and the old epoch is never resurrected. Successful
open publication and drain retain the first checkpoint's reviewed ordering and
bounded writer admission semantics.

Legacy firmware retains capture-first behavior and its existing wire protocol.
A real retarget retires the active epoch and the admission-counter fence,
including A→B→A. Normal admissions and owner writes preserve proven target
continuity. Failure to establish a continuity witness does not block pairing or
capture; it withholds durable news and result playback.

## Live opportunity and notification

A Controller conversation becomes positively online only after its negotiated
hello was sent. The actual terminal writer snapshots that current online owner
and its cached daytime interval. After successful commit, retain a memory-only
opportunity only for that same still-current epoch. Neither a persisted terminal
timestamp nor a late notification callback proves this. The terminal path does
not resolve zone files, scan recovery, touch a second store or await I/O. A lost
signal leaves the durable result awaiting wake. An active conversation must
finish and acknowledge its matching `conversation/end` before notification.
A locally recognized farewell ends the active conversation quietly through
that same handshake, leaving the negotiated link and owner in place for
standby, eligible results, and the next wake. A missing or mismatched
acknowledgment still closes the link.

The single production projector partitions the ordered current output revisions
into covered and skipped (empty `spoken_text`) only. At initial idle selection,
direct result speech requires a recent same-device request and one complete
spoken part within the existing playback budget. In verified daytime it also
requires at most 12 characters for Chinese or mixed Chinese and English, or
55 for English. Count the actual projected sentence with Python `len`, including
spaces and punctuation. The 55-character limit also covers Latin-script text,
including fullwidth Latin letters at their original width. Any non-Latin
letter or number outside ASCII uses the conservative 12-character limit.
Quiet hours, including an unverified time zone, still use the existing
selection rule. Wake recovery and explicit reads retain the playback budget
of 120 characters and two complete sentences.
An eligible result that misses the direct speech criteria uses the localized
fixed notice with no output receipt keys. Missing or bad facts, incomplete
pages, ambiguous attribution, invalid content and failed results earn neither.
A notice drain consumes only its live opportunity. A full matching result drain
settles only its covered revisions. Wake recovery and badge revalidation use
the same bounded durable window. A reconnect can reconstruct news, never a
live opportunity. Web-only news has the same 24-hour expiry and scope
invalidation as speakable results.

`runtime.voice_hardware_timezone`, `runtime.voice_hardware_quiet_start` and
`runtime.voice_hardware_quiet_end` are optional persisted preferences. With no
zone override use the verifiable host local IANA zone; default quiet 22:00–08:00.
Invalid or changed unresolved settings are quiet. The terminal boundary uses
only the cached, validated policy. Idle workers refresh changed settings and
periodically verify the default host zone apart from badge selection. Each
wire authorization revalidates against current settings; the system-zone path
forces a fresh tzlocal observation before notify/start, tts/start, and the
first audio frame of a notification. Resolve the
zone before the final durable eligibility read. The current scope, revision,
owner and offer checks then follow, with no further zone wait before the send
is authorized. A named IANA zone is required, so a fallback ZoneInfo with no
verifiable host name is quiet.
A DST/policy/daytime interval change cannot revive a day opportunity.

For implicit speech, compute age from the attested original durable voice
admission event `at` to the current time: zero to 180 seconds, inclusive.
The successful Turn's `terminal_at` still proves completion and anchors 24h
retention; it cannot freeze the request's age. Do not substitute mutable
`submitted_at`, retry, carry or callback time for the original admission.
Missing, naive, invalid or reversed times do not qualify. During quiet hours
(including an unknown time zone), an older eligible result is badge-only.
During a qualifying daytime opportunity it can receive a fixed notice even
when its result is a single short sentence.
A reconnect between admission and completion is allowed for the same verified
device/binding; the new connection must already be online at the actual commit
and maintain that epoch through playback. A result committed while offline or
under a superseded epoch never gets a new proactive opportunity. No retroactive
notification at 08:00, after a lost tick or after restart.

An empty capture on a negotiated idle link skips every non-recent result
before constructing a result envelope, so an older queue head cannot hide
eligible recent work. That envelope must still be recent before tts/start
and before its first audio frame. A voiced `read it`, `读一下`, or the existing full
English or Chinese read command uses the same local recovery without this
filter. It does not submit a Delivery and still requires the current scoped,
complete result within its original 24-hour retention and playback limits.
An unnegotiated legacy wake retains its existing recovery policy.

The initial scan runs off-loop under `_bound`. It selects the offer before the
three existing authorizations of that same offer at notify/start, after ready
before tts/start, and after the device's matching `playback/started` before
the first binary frame. These checks continue to enforce the current owner,
output revision, request age and time window. If a daytime result ages out
during preparation before its first notify/start, its
unchanged daytime opportunity can prepare one fixed notice using the remaining
preparation and notify budget. There is no extra deep scan. After notify/start,
a result that ages out or a result-content chime that crosses from daytime into
quiet hours cancels on the existing matching terminal; it cannot start a second
chime. A fixed notice can continue across the quiet boundary while its request
is still recent. An older notice must remain in daytime at each check. An initial
chime in quiet hours is allowed while its request is still recent.
The existing receiver arbitrates wake
against notification preparation, without waiting for TTS on a winning wake.
A busy response without a wake gets one repeat after a one-second backoff,
with a fresh notify ID for the same prepared audio and request. A wake during
that wait wins. A second busy retires the live opportunity; it cannot settle
or remove the pending result. Only the new round's matching ready opens TTS.
After tts/start, a late started acknowledgement that removes eligibility
closes the connection with no binary frames, empty tts/stop, cancel, or receipt.
The badge remains recoverable on reconnect. Audio already started in time
finishes without truncation; the full matching drain remains about immutable
output identity and 24h eligibility, not the age at drain.

The five-second idle wait maintains liveness and observes the commit signal;
it does not scan the window on ordinary timeouts. Initial connection, commit,
after drain or a known invalidation, returning to idle, and the earliest
known expiry call for selection; unsignalled edits have a 60-second bounded
calibration. Expiry uses the same durable terminal deadline as eligibility.
An event holding a signal until a scan takes its snapshot preserves racing
commits when a wake interrupts waiting. No new observer or durable queue.
Heartbeat, liveness and the calibration do not dispatch work. Preserve
control → direct rule → durable handoff (#6906/#6946), the legacy 40-second
playback budget and all reviewed bounded receipt retries. The negotiated notify
phases use the contract's five-second ready/response, two-second cancel and
35-second playback limits.

## Binding and release boundaries

The current off writer deletes the durable window in its original SQLite
transaction. Pairing is committed by the separate Store writer: the new proven
revision makes old scope immediately ineligible at replacement, even if the
host exits before physical cleanup. No cross-file/SQLite transaction is added.

Retain the accepted downgrade counterexample in the eventual PR: if real
v3.2.14 turns voice off then on at the exact original stored timestamp, with no
other observable change, an otherwise eligible completed result may still be
played during its retention window. Speech can replay; work cannot. This is an
explicit limitation, retained as a real fixed-clock counterexample, not a
closed guarantee. Observable switch, binding and version changes invalidate
conservatively. No migration, trigger, compatibility policy change or downgrade
detector. Verified official restores reject post-cut candidates before swap;
pre-cut snapshots cannot establish the pending window. Offline replacement,
bypassed candidate checks and unverified old tools remain outside that proof.

## Integration baseline and evidence

The pre-rebase checkpoint `bee1cab9e4082ac3a2491614effc46d5533d6b7c` preserves
all edits and the original red close-before-open fixture. Rebased locally onto
`78ef8c2fd1cc004bea06285432ccd8f32d0a2216` (includes #6946's verified merge and
#6943's partner input order). All eight commits were `=` in `git range-diff`
from `248fa038378d8f9c280d7c28e9cee0a01c6f4271..bee1cab9e4` to the rebased
range `78ef8c2fd1..a791e898154`. The first checkpoint pin remains unchanged.
No #6943 ordering rule or shared fixture was replaced.

Before the fence fix, a real blocked display-name read held Store flock while
`close_epoch` found no published conversation. Releasing the read published
an owner whose listener had already closed. Exact registration/close now
makes that execution, staged-write cancellation and close-before-registration
fail without displacing the older owner. Tests also verify the independent
lower counter after a higher failed handshake, late old close after newer
publication, and real managed WSS/UDS response loss with the open worker kept
alive after its waiter disconnects. The actual exact close is admitted while
flock is held; its response is withheld, and the later successful connection
can wake and settle the original result exactly once. The prior receipt cannot
settle it. This was a second-stage self-check finding, not a first-checkpoint
review regression.

Real partner ordering test reserves earlier Web/partner input, awakens the
later signed CoreS3 request first, observes the actual P1 predecessor waiter,
then dispatches the earlier request. The production Vibey adapter accepts the
hardware steer into the same Turn after the first input. Actual foreground
message.send commits an earlier-addressed answer and shared unaddressed speech;
only an additional explicitly device-addressed result can grant a badge, play
at 23:00 and settle that exact output. The control without device attribution
has no badge/notification even though the Turn completed. Moving submitted_at
after acceptance does not change original admission age. The fixture supplies
AgentService's runtime gate for the actual adapter, not a simulated steer
receipt. The upstream order suite is a separate unchanged control.

## Validation matrix

- Managed WSS/UDS, legacy fallbacks, kernel-peer boundary, current Store and
  SQLite writer, old-epoch receipt, cancellation before/after publication,
  close-before-register and failed reply cleanup.
- Terminal success before/after commit and rollback, same-owner active end
  acknowledgement, offline/restart/lost tick/new epoch and delayed callback.
- Day one sentence vs multiple/budget-overflow notice; quiet recent same-device
  15/180 seconds, 180.001/1800 seconds, unknown timezone, invalid/naive/reversed
  timing, boundary at 22:00 after ready, DST, non-integral IANA offset. Notice
  drain never settles. Web-only news expires at 24 hours; off, unpair and ABA
  leave no replay eligibility. Mixed revisions and strict attribution, exact
  envelope IDs and complete drain, two-connection real writer contention and
  deadline/cancellation behavior retain the reviewed wake checkpoint.
- Current managed 128-entry hot read-only scan sample before the rebase:
  130.8 / 135.9 / 134.2 ms; flock 132.0 / 137.5 / 135.9 ms (excluding deliberately
  paused reader); 4230 SQL statements across three selections. WSS pong arrived
  while the worker held flock; queued wake reached listen/start 136.5 ms after
  release, one full drain left badge 127. No SQL mutations in scan. Earlier
  expired-only sample 71.8 ms/903 statements comprises status and terminal_at
  reads, not output pages/projector. A cancelled read worker or owner cleanup
  may still wait for actual flock release; tests retain epoch and publication
  correctness while the event loop stays responsive. No new cleanup scheme.
- Isolated managed stage timing example: commit→selection 16 ms, validated
  fake-TTS audio 21 ms, notify/start 27 ms, simulated board chime drain/ready
  230 ms, playback/started and first frame 241 ms. Local child diagnostics;
  chime is a 200-ms simulation and first frame is host send, not measured
  physical sound. Chinese notice drain leaves original result unconsumed.
- The opt-in real-duration link soak uses `CORES3_IDLE_SOAK_SECONDS=3600` with
  normal 25-second alive controls and real TLS/UDS; checks the same negotiated
  epoch can perform a silent wake and return to idle afterward. Do not claim
  physical-device reconnect or sound timing from this test.

Exact combined validation and independent review remain required for release.

## Follow-up to the independent review of 6674241e71

The independent review found four second-stage categories. Draft 3.5 resolves
request admission versus completion epoch without changing the persisted origin:
`test_quiet_recent_same_device_uses_epoch_that_spans_commit` runs both real
managed orders (23:00, 15 seconds after original admission). The earlier
`test_real_commit_callback_cannot_transfer_opportunity_to_new_epoch` also
remains in the combined gate. No admission epoch or new durable field is used.

The other changes refresh and validate the current clock policy off the
terminal writer, bound busy to one separately acknowledged repeat, and make
full badge selection signal/deadline driven with low-frequency calibration.
A live 128-entry fixture with actual five-second waits and 25-second heartbeat
observed 20 read SQL statements, five Controller flock acquisitions totaling
7.5 ms, and zero additional full scans before its intentionally shortened
30-second calibration. That calibration projected an unsignalled edit (128→127).
A separate real held-flock scan still allows WSS Pong and services queued
capture after release. Production calibration remains 60 seconds. The existing
bundled tzlocal 5.4.5 graph is unchanged; direct project and lock metadata and
the generated constraints fingerprint make the dependency explicit.

A pre-review WSS regression held the zone worker after ready while voice off
committed and cleared the window. The provisional follow-up sent `tts/start`
using the earlier durable read. The shared send validator now resolves the
zone first. `test_quiet_policy_worker_cannot_send_after_voice_off_commits`
requires cancellation or close with no TTS and no result settlement. This was
found during author validation of the provisional follow-up.

The prior real-duration soak passed: 3600.4 seconds on one signed managed
connection, 144 alive messages, maximum interval 25.008 seconds; a silent wake
returned to idle on that same epoch. It started before the final equivalent
valid-open argument simplification and is not an exact-6674241 run. Because
these follow-ups change the idle loop, the fixed follow-up head needs its own
real-duration isolated soak alongside independent review. Neither soak is
physical device or acoustic evidence.

## Review follow-up: arm speech, settle the original revision

The review follow-up before the draft 3.6 policy change fixes four separate
boundaries exposed by the simulated board and two consumers missed by the first
local gate. The original exact-head evidence remains attached to its own SHA.

- Configuration: the three quiet preferences go through both full serializers.
  The internal Settings merge base retains the saved values when an unrelated
  patch omits them. The public payload and Settings controls need no new fields.
- Projection: #6966 resolves known Contacts names from the existing scoped
  snapshot alongside the same host projector. The original committed text still
  determines the output revision. Unavailable names fall back to the local
  label already used by Surface; names are never copied to the window.
- Wire start and drain are separate checks. After TTS/encoding, a wake result
  must still be eligible at the current owner's actual tts/start. The managed
  listener uses the existing wire/takeover lock and `playback(started)` call.
  Notice still revalidates quiet policy after ready. A full drain rechecks the
  durable request, Turn, TTL and exact partition of current unreceived output
  revisions. It does not re-render the audio: a changed display name cannot
  refuse a receipt for the unchanged raw revision that actually played.
- A chime handoff can retain one validated wake while waiting for the matching
  current notify terminal. During the initial five-second wait, an exact
  `notify/abandoned` retires the offer. A queued detect resumes ordinary wake
  handling on the same connection; otherwise the host returns to idle without
  waiting for detect, sending cancel or retrying the offer. The firmware can
  also abandon without acknowledging a crossed cancel. Matching abandoned or
  cancelled is valid in the cancel wait; the ready timeout still requires
  abandoned. Duplicate and stale controls are rejected. No change to the busy
  retry, negotiated frames or any existing deadline.
- A verified pre-start whole envelope that produces too many encoded frames
  records one fingerprint of its prepared output partition and rendering in
  that existing request entry. Identical retry can skip to the next result,
  including across a legacy reconnect. A changed output or a new rendering is
  eligible again. The marker is separate from heard receipts; it retains the
  badge and Web result until the usual TTL/scope invalidation. Provider/codec
  failure and invalid speech never get that durable marker. If the rendering
  becomes stale during preparation, a report for the exact prepared envelope
  ends that attempt without marking or settling and leaves the idle link
  usable. A mismatched owner or envelope, or a failed writer, still fails the
  report. An already enabled Settings write keeps the old switch stamp; true
  off still clears the window in its original transaction.

The known old-writer and official restore boundaries above remain. The hour
soak on `7c64183` proved that head's idle timer, keepalive and silent wake on
one epoch. Because this follow-up changes notification and idle handoff, it
needs its own isolated exact-head soak as well as direct managed WSS transition
tests. Neither gate implies a physical board, service or provider run.
