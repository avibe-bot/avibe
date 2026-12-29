# CoreS3 managed idle link — implementation and verification plan

Scope: host of the existing signed CoreS3 WSS, following the managed durable
recovery checkpoint. Contract: CoreS3 idle draft 3.3 and host acceptance.
No device installation, firmware change, migration, UI, route-v2 or second
request/Delivery lifecycle. The local candidate waits for exact-head review
and scope approval before push or PR. No negotiated release before gates pass.

## Connection authority

Signed admission returns the verified counter. Admission alone never revokes
an existing connection. The managed open must finish every fallible read before
acquiring the epoch in the existing Store flock, which also orders current
receipt writers. The listener serializes that acquisition against its wire
sends. The Controller acquires the Store epoch and publishes the conversation;
the listener adopts the committed epoch before sending useful controls. An
older counter cannot regain ownership after a newer one has acquired it. Only
that candidate can be cleaned up after a failed reply or cancelled open; never
close an entire binding in response to a stale connection's cleanup. A legacy
wake retains capture-first behavior and the current wire protocol. A real
retarget retires the active epoch and the admission-counter fence, including
A→B→A. Normal admissions and owner writes preserve proven target continuity.
Failure to establish a continuity witness does not block ordinary pairing or
capture; it withholds durable news and result playback.

## Live opportunity and notification

A Controller conversation is positively online only after its negotiated
hello has been sent. At the actual terminal writer take a memory-only snapshot
of the current online owner and resolved daytime interval. After successful
commit, retain a transient opportunity only for that same epoch and interval.
Neither a persisted terminal timestamp nor an eventual notification callback
can establish this proof. The terminal path must not resolve zone files,
perform a recovery scan, touch a second store or await network I/O. Signal the
owning event loop after commit; this signal can be lost without losing the
pending result. The authority for phase and playback remains the current
connection. Use a per-request opportunity within a Turn, so notice drain
cannot repeatedly notify the same request or consume another request's news.

The projector classifies the exact ordered covered/skipped output revisions.
A complete one-sentence result within the existing speech budget can be
spoken after the chime; a complete multi-sentence or over-budget result earns
news and a localized fixed completion notice, with no output receipt keys.
Incomplete pages, missing attribution, invalid content and failed results do
not grant either. A notice receipt consumes only its live opportunity. Full
result drain settles the result revision; wake recovery and badge revalidation
continue to consume the existing durable window and original terminal age.
At reconnect a badge may be reconstructed, never a live opportunity. A late
or lost tick, host exit, old epoch, quiet window or unknown timezone does not
promote an old result to daytime playback. Read-only selection is off-loop;
revalidate a single offered request at notify/start and after ready rather
than rescanning all 128 on every control. Use the existing protocol and
single receiver to arbitrate wake vs notify preparation. A wake that wins
must not wait for TTS synthesis or open the microphone outside a conversation.

`runtime.voice_hardware_timezone`, `runtime.voice_hardware_quiet_start` and
`runtime.voice_hardware_quiet_end` are optional persisted preferences. The
local zone must have a verifiable IANA name. Default quiet 22:00–08:00.
Unknown zone, invalid clock preferences or a changed unresolved policy allow
badge only. Resolve zone files outside the loop and terminal writer, then
use the cached validated policy in both commit and send decisions. A policy
change or DST interval boundary may conservatively retire a live opportunity.

## Hard acceptance gates

- Actual managed WSS and authenticated UDS: legacy compatibility; newer
  signed counter wins after out-of-order handshake completion; invalid or
  cancelled handshake preserves old authority before acquisition; old close
  and receipt cannot affect newer owner. Unpair, off and A→B→A fence epochs.
- Real terminal transaction and commit signal: online/daytime, active
  conversation, offline/reconnect, old epoch, lost tick, restart and lost
  callback. No receipt settles before matching full drain. Night and unknown
  timezone are badge-only. Quiet boundary after ready cancels the offer.
- Real owner projection: single sentence speech, multi-sentence and over-budget
  localized notice; notice drain leaves the result and badge; wake recovers
  within-budget prose. Web-only news expires or is invalidated. Mixed output,
  bad facts, incomplete pages, duplicate/incorrect revision, partial receipt,
  wrong envelope/epoch and lost drain are exercised through current owners.
- Ordering: badge acknowledgment independent of other controls; alive does
  not acknowledge anything; matching conversation/end establishes idle;
  busy, abandoned, cancel and timeouts preserve awaiting wake. Legacy 40 s and
  ACK budgets are preserved; the negotiated notification envelope has its
  contract deadlines. No microphone start without detect.
- Actual 128-entry scan cost, Store lock duration, heartbeat and capture
  concurrency. The earlier 71.8 ms/903-statement hot-pool expired sample is
  only a local baseline: status lookups plus terminal_at, no output page or
  projection. No unmeasured cleanup mechanism. Report stage timing from the
  actual terminal commit to selection/TTS/chime/first speech frame.

Retain the accepted downgrade counterexample in the eventual PR: if v3.2.14
turns voice off then on at the exact original stored timestamp, with no other
observable change, a previously completed result may still be eligible within
24 hours. Speech can replay; work cannot. No migration, trigger, compatibility
policy edit or downgrade detector. Official post-cut restore refusal protects
the admitted scope; arbitrary offline substitution is outside that evidence.

## Independent preparation (before managed checkpoint re-review)

The first managed review follow-up is kept on its own exact committed worktree.
The isolated idle worktree has verified only non-overlapping components at
this point: actual signed Store counter ordering, retarget and re-pair fences,
unsupported witness links, strict complete/over-budget news projection over
real durable results, exact offered-revision revalidation and corrupt JSON
refusal, and the persisted clock preferences including invalid values,
fractional zone, cross-midnight and DST. Combined storage/Store/clock tests:
49 passed. These are component tests and do not establish managed idle
negotiation or production commit/notification correctness. Integrate the
shared owner and transport only after the first checkpoint's independent
review releases it.
