# CoreS3 voice in the bound partner Session

Status: local implementation and isolated validation; no runtime or firmware deployment.

Baseline: `d86e4013a127d0519273d72def3ef09c07acb35f`, fetched from
`origin/master` after Surface PR #6854 landed. The implementation branch is
`feat/cores3-session-slow-layer`, independent of the retired Surface branch.

The authoritative product contract is
`~/.avibe/scratch/voice-surface/CORES3-SESSION-CONTRACT-en.md`, including the
decisions relayed in PM /1306 and /1322, Max /1331, and implementation
instructions /1539 and /1541. This plan records source findings and a proposed
internal contract; it does not replace those decisions.

## Outcome and limits

A paired CoreS3's final transcript reaches its bound partner's actual main
Session. The partner can use its normal tools and memory. Disconnecting the
audio connection ends audio waiting, while admitted work finishes and leaves
the same durable reply in Web. A current capture receives one short playback
envelope. Fresh input takes precedence over an older pending answer. Only the
validated receipt for a fully drained envelope advances playback.

Use the released firmware protocol, existing target eligibility and native
approval mechanisms. No device, installed package, running instance, firmware,
cloud service or deployment changes are needed to build and test this slice.
Installation of a reviewed build is a later, separately authorized action.
Idle announcements and firmware changes belong to the device lane.

The voice policy is `can_act`: no new per-action voice confirmation. A specific
spoken answer can satisfy a partner's conversational ask-first convention.
Vault, passkey, protected-operation and browser approvals retain their actual
execution gates. Pairing identifies the device, not the person speaking.

The approved first slice exposes only `can_act` (PM1550 / orchestrator1551).
The current empty-tool isolated conversation does not enforce restrictions in a
shared Session. Keep an explicit origin/policy interface, but expose no
`chat_only` or action-category controls until a separate execution-boundary
implementation proves them through shell, MCP and delegates.

## Actual chain at the baseline

| Boundary and owner | Current source | Current behavior and required change |
| --- | --- | --- |
| Owner settings / UI runtime | `vibe/ui_server.py:_voicebox_change`, `_reconcile_voicebox_listeners_on_startup`; `vibe/voicebox_settings.py:VoiceboxSettings.start` | Manual start and restore both call `settings.start()`. The UI calls the plugin directly in a worker. Restore reads the enabled and desired-running state; legacy confirmed pairing can seed desired-running. Both paths must use the same Controller-managed launch before either can enable Session execution. |
| Optional plugin packaging | `pyproject.toml` forced inclusion; `packaging/avibe-device/pyproject.toml` | The host wheel includes `avibe_device`. The separate distribution is version `0.1.0`; management negotiation is `v2_service.API_VERSION == 2`. Package version alone does not prove the new Session capability. |
| Listener launch / ownership | `packaging/avibe-device/avibe_device/v2_service.py:start`; `lifecycle.py:claim`, `register`; `v2_server.py:serve_v2`, `listener` | Fixed child argv; detached process; lease records PID, process creation time and nonce. Readiness compares the files and process identity. No Controller registration currently binds that launched process to Session authority. A lease file alone must remain insufficient. |
| Paired WSS binding | `v2.py:Store.admit`, `active`, `set_bot`, `BindingGate`; `v2_server.py:create_v2_app` | Existing signed device admission and monotonic counter checking produce binding ID, generation and Bot. The listener caches these in its connection gate. Retarget currently changes the Bot without a target revision. Keep the cryptographic implementation and firmware headers unchanged. |
| Host IPC client | `avibe_device/host.py:Host.call`; `vibe/internal_client.py:device_voice_stream` | Uses real Unix HTTP and the general Controller credential. It carries `device.voice` fields and bounded NDJSON events. Current caller fields are not authenticated listener identity. |
| Kernel peer / Controller | `core/internal_server.py:_unix_http_protocol`, `_control_request`; `core/control_ipc.py:unix_peer_identity` | The protocol already has the actual UDS socket and strict PID/UID/executable lookup. Export an internal scope fact for the listener gate; never deserialize this fact from headers or JSON. Also compare the recorded process start identity and active managed launch. |
| Current target and generation | `core/handlers/device_chat.py:DeviceChat.target`; `core/bots.py:voice_target_refusal` | Current target eligibility is enabled Vibey Bot with a model. Current `open` defaults to `main` when no Bot is supplied. The new path must resolve the current authenticated binding and must have no default target. |
| Current device execution | `core/handlers/device_voice.py:handle_device_voice`; `device_chat.py:DeviceChat` | Builds a separate conversation, empty tools, private transcript JSON, no normal Delivery. Closing it cancels its task. This path cannot supply the requested capability by changing prompt text. |
| Normal admission / execution | `core/input_admission.py:InputEnvelope`, `admit_input`; `storage/surface_text.py:reserve`; `core/delivery_wakes.py:DeliveryWakes`; `core/internal_server.py:_dispatch_persisted_payload` | Existing Surface request reservation is atomic with normal Delivery admission. Shared dispatch owns ordering and work. Reuse these owners rather than add a device FIFO or an audio-owned Agent task. |
| Durable provenance | `storage/surface_text.py:FACT`; `core/handlers/message_handler.py:prepare_input_metadata`; `core/agent_input.py:THROUGH_HOW` | Surface origin is read from the immutable admission event, then rendered with the voice and connected-line explanation. Hardware origin must be equally trusted and survive retry/carry/steer; no supplied metadata may elevate it. |
| Attributable output | `storage/surface_text.py:lifecycle`, `output_page`; `core/handlers/surface_text.py:spoken_text`, `sentences` | Existing reads follow carry and select committed replies by Turn and recipient. Mixed-source unaddressed output is withheld. Extract/reuse the storage logic at its owner instead of inventing a second result feed. |
| Playback / receipts | `avibe_device/server.py:Conversation._turns`, `_answer_and_play`, `_play`, `ack` | Capture precedes processing; one envelope; exact session/request/playback correlation and drain evidence. Current no-speech ends the connection. Extend only host-side selection to serve pending results on that capture, without a second Bot submit. |

## Internal host/plugin contract (decision 1556)

No firmware fields change. The host and bundled plugin change together; mixed
versions are compatibility cases, not alternate trust mechanisms.

| Interface | Producer / consumer | Exact fields and semantics |
| --- | --- | --- |
| `v2_service.SESSION_BINDING_VERSION = 1` | Plugin / Controller | Independent of unchanged management `API_VERSION = 2`; management remains available without this capability. |
| `v2_service.launch(root, bind, port, source)` | Controller / plugin | Fixed program and argv, returns the actual `Popen` child. Never returns another lease winner as its own child. Managed startup additionally inherits a temporary lifecycle FD and deadline; no preparation before permission and no device admission before commit. Controller records PID and stable process start token, then verifies ready lease identity. |
| `device.voice.listener`, `action="ensure"`, `model` | Owner UI / Controller | Only these selectors; no PID, root, program, Bot, intent or registration fields. Requires the exact same-UID kernel peer to match this instance's token-backed UI runtime PID record and current process start token. Reads existing enabled/desired intent; idempotent for a healthy managed child. Does not take over another live listener. |
| `handle_control_request(..., peer=...)` | Unix server / handler | Server-owned kernel UDS peer identity, never decoded from payload/header/caller_env. PID, same UID and stable process start token must match Controller's registered live child and active instance lease. |
| `ManagedLaunch` | Controller only | `model`, `root`, `pid`, `start_token`, `lease_nonce`, `launch_id`; process-local registration from its own child, no registration RPC or bootstrap secret. |
| `Binding` | Authenticated listener / Controller | `binding_id`, `generation`; Controller compares with current confirmed Store binding and resolves current Bot. No default Bot and no persistent target revision. |
| `device.voice status` | Controller / plugin Host | New host advertises `device_voice_session_v1` for a verified managed peer; ordinary callers cannot obtain Session authority. New host unverified listener fails unavailable. Old host's `device_voice_chat_v2` selects only its released isolated behavior. |
| `device.voice open` | Negotiated plugin / Controller | Existing `device_id` plus `binding_id`, `generation` only after Session policy negotiation. Response keeps existing conversation shape and explicit `execution_policy`. Old host is never sent new strict fields. |
| Session conversation | Controller only | Captures launch/binding/generation/current Bot and pinned Bot Agent identity. Every submit, projection and receipt revalidates these facts. `origin="voice_hardware"`, `policy="can_act"`; policy supplies no separate approval bypass. |
| Durable request | Controller / shared admission | `(binding_id, request_id)` with exact payload conflict checking, current target and trusted hardware admission fact. Dispatch via shared Delivery owner, separately from cancellable wait. |
| Playback eligibility | Controller only | Same live `launch_id`, binding ID, generation and current target. `wakeword_id` is never a target selector. Future target tables must be covered by this epoch. |
| Session `transcribe` | Plugin / Controller | Adds optional boolean `short_clip` to `audio`, `conversation_id`, `request_id`. Only a verified listener uses it. The host records scoped `not_heard` for punctuation-only input or a short capture with the fixed `voice_upstream_unavailable` error, never an upstream body. Legacy mode retains its original fields. |
| Session `playback` | Plugin / Controller | `conversation_id`, `request_id`, complete ordered `segment_ids`, optional `phase` (default `drained`). After whole-envelope validation, `started` freezes the prepared envelope before any firmware `tts/start`. It is not a heard receipt. Only `prepared→started→drained` is accepted; duplicate, late and mismatched transitions change nothing. |
| Session `playback_unavailable` | Plugin / Controller | Same correlation fields plus `reason` in `audio_too_long` / `invalid_speech`. Only a prepared envelope can be retired, through the same playback owner. No caller-supplied output IDs. The host excludes its own selected output revisions without marking them drained or deleting Web. A package with an optional notice instead keeps the answer eligible for ordinary recovery under a new capture ID; recovery never appends a notice. |

These names are the implementation contract for this lane. The storage adapter
is selected below without changing the released firmware or general Delivery
semantics. The plugin continues existing sentence/result event shapes.
Session-mode history is ordinary Web history under its existing access
control, not a hardware reader or a separate private transcript (decision
1601). Only a released host's legacy mode retains isolated `history`.
There is no isolated fallback on new-host denial.

### Lifecycle and settings ownership

Controller owns restore at its startup point. Remove the UI startup restore.
Manual Start under the existing Owner gate holds one instance
`voicebox-change.lock`, verifies prerequisites and persists desired intent,
then releases the lock before sending `ensure`. Ensure accepts only the
token-backed UI root process, not its children, an Agent, argv, caller fields
or a general bearer. Runtime-record lock acquisition is bounded; one in-flight
identity check and one in-flight launch prevent worker accumulation. Old
numeric-only UI records fail closed. This uses existing instance files and
does not protect against a same-user process rewriting those runtime files.
An IPC timeout reports an unconfirmed outcome and refreshes status, retaining
intent and avoiding automatic retries. A confirmed failed startup reports
not running, even when intent stays true;
there is no hidden restart loop. Stop/off/uninstall/target/reset use that same
cross-process lock and report stopped only after actual stop. UI never waits
for Controller IPC while holding the lock.

Legacy missing desired intent migrates from a confirmed pairing only during
local Controller startup, only when enabled and absent. IPC ensure cannot
trigger migration. Startup restore, under the same lock and eligible durable
intent, may cooperatively stop an identified old lease holder using the
existing verified lease/control nonce. It waits for lease release before
spawning. Unknown identity, failed cooperative stop or retained lease fails
closed. No arbitrary-PID kill or adoption; normal ensure never takes over.

Ordinary IPC serves before optional hardware restore. The first enabled/desired
read borrows the service's admitted shared engine before any change lock or
plugin work. A blocked checkout occupies only one feature-owned daemon slot;
checkout return is immediately fenced by cancellation and the startup deadline.
Disabled, unavailable and busy reads do not enter plugin lifecycle work.
Subsequent intent snapshots check out outside the instance change lock and try
that lock without waiting: contention returns the connection before retrying.
The connection is returned before plugin inspection, cooperative stop or spawn.
This respects UI writers' change-lock-to-database ordering. The final snapshot
observes an Off written between preflight and launch. Confirmed legacy migration
uses the existing admitted writer; there is no independent SQLite open, temporary
engine, physical-WAL proof or inventory exception.

The Controller owns one feature-local `DaemonPool` worker and reserves its
single slot before scheduling; the slot remains occupied until the worker
actually exits. Shutdown synchronously revokes authority and fences new and
active attempts, performs ordinary IPC/socket cleanup, then allows a short
hardware cleanup grace. Neither the default executor nor interpreter thread
shutdown joins this worker.

Managed Store/instance-lock waits, cooperative stop and readiness share a
monotonic deadline and cancellation fence. The temporary inherited FD is a
lifecycle dependency, not authentication or a registration RPC. The child
cannot touch Codec/Store/listener preparation before the parent has its actual
Popen and grants preparation. Until commit, parent loss, cancellation, invalid
messages or expiry end the child; device requests remain closed. Only verified
stable identity, active lease and actual readiness permit COMMIT on the same
FD. The child validates COMMIT before its deadline and writes an acceptance ACK
before detaching. The parent waits without holding the registry lock, then
revalidates its own live child and lease before registering under the cancellation
fence. A sent COMMIT with no confirmed result is `listener_unconfirmed` (504),
with the existing status refresh and no retry. A registered result survives a
late worker return. Cancellation wins atomically against registration; for an
ACK-detached but still unregistered child, the same attempt sends one non-waiting
termination signal outside the lock and its worker owns reap. Already registered
or reused children are excluded from this cleanup. Healthy committed detached children
retain the existing restart semantics. A delayed Popen may physically create
its child after cancellation, but that child cannot start preparation, and the
attempt still cleans only its own child. Managed diagnostic logging never waits
on a contested log lock. An already-entered OS or atomic filesystem operation
cannot be recalled; the guarantees fence subsequent stages and live authority,
not hard realtime completion of arbitrary kernel I/O.

Decision 1825 retains one explicit cleanup limit in the existing codec
verification path. An emergency exit of an uncommitted listener can interrupt
its `subprocess.run` and temporary-directory cleanup. A fixed local read-only
verification subprocess already started without the lifecycle FD may continue,
and its isolated temporary files may remain. Its parent's original 20-second
timeout no longer provides a bound after that parent exits. This is not a claim
that the entire codec subprocess tree is joined. Normal cleanup remains the
preferred path; the Controller does not wait for the verifier before retiring
ordinary IPC. Shared codec verification and signature requirements are unchanged.

The intent read does not change settings or run migrations. Normal SQLite
connection and WAL bookkeeping belongs to the existing storage owner; a healthy
empty WAL after startup or TRUNCATE is not an unavailable database. The previous
independent sidecar-probe contract (decision 1818) is superseded by decision 1917.
Confirmed legacy intent migration remains a separate authorized bounded write.
Windows retains its existing in-process cleanup lock for off/uninstall while
managed listener launch remains unsupported there.

Readiness is the conjunction of the actual child, matching stable process start
token and verified lease. New-format records never fall back to wall-clock
creation time when a token is missing or unreadable. Only explicit cooperative
upgrade of an old-format holder may use the original exact creation-time check;
it does not make that holder a managed peer. A shim which forks away from Popen's PID fails closed.
A surviving unregistered legacy listener is not readiness. A normal Controller
restart restores the listener before the next natural wake; no Settings visit
is required. Listener crashes do not acquire a new automatic restart loop.

### Epoch and version compatibility

| Combination / event | Required behavior |
| --- | --- |
| New host + new plugin | Managed launch plus actual UDS peer enables Session mode; missing proof, stale binding or unavailable target refuses. |
| New host + old plugin | Management readable; missing Session capability refuses managed Session start. No adoption or isolated fallback. |
| Old host + new plugin | Negotiate status before open. Old policy keeps released isolated behavior and old field set, including a surviving detached listener after downgrade. |
| Upgrade with old detached listener | Only Controller startup can cooperatively retire the verified old holder and acquire a new lease, preserving pairing. |
| Same launch, WSS reconnect | Whole pending envelope may replay; only matching drained settles it. |
| Controller restart, upgrade/downgrade, stop/start, retarget | New launch epoch. Old output stays Web-only: no speech, notice or badge. First natural wake can submit new work. |
| Released writer A→B→A, then upgrade | Same final file shape proves no continuity; new launch prevents old playback. No revision, mtime or sidecar inference. |

The binding file schema is unchanged. Retarget requires stopping the listener;
within one live launch, binding ID/generation fence unpair and re-pair. Compare
current target and pinned Agent identity as well. Cross-launch withholding is
an explicit first-slice trade-off: ordinary restart loses automatic catch-up
speech, not work or Web history. Later idle must prove target continuity across
host restart separately, instead of inheriting this transitional limitation.

### Processing budget and receipt contract

Use monotonic deadlines from the `listen/stop` echo:

- STT plus durable submission ends by +24 seconds.
- Quick answer wait ends at `min(submitted_at + 4 seconds, capture_stop + 28 seconds - 0.2 seconds)`.
  The 200 ms margin is reserved for IPC and envelope delivery. Reads and optional
  notices share this deadline; a slow read yields the current partner's transition.
- A steer receives a short acknowledgment immediately; it does not wait for tools.
- TTS/encoding retains at least 12 seconds before +40 seconds. No playable
  envelope by then closes audio; accepted Session work continues.
  The host's `started` confirmation must also fit before +40.
- Existing playback round is at most 40 seconds, audio at most 30 seconds,
  and a connection admits at most 128 capture requests.
- Pure no-speech with no eligible old result ends silently. An unintelligible
  capture gets at most one short envelope per conversation under the same
  request, and waits for matching drained before another listen.
- A single host termination decision is the future idle conversation/end hook.

## Admission and playback ownership

The binding check and request reservation share one commit boundary.
`DeviceSessions._bound` checks out and warms a FULL SQLite connection before
taking the plugin Store lock. Inside that lock, `BEGIN IMMEDIATE` waits at most
10 ms. Only SQLite writer contention retries, after releasing both resources,
with a fresh binding check and a bounded admission deadline; other errors
propagate. The connection's prior busy timeout is restored or the connection
is discarded, without changing the global writer policy. `surface_text.reserve_in` reuses the Surface request
table and normal admission without enrolling a bearer link or inheriting its
idle expiry. The lock order is Store then SQLite; managed peer verification
does not acquire the instance management lock. Unpair cannot pass between
the binding check and reservation.

The storage owner keys durable request identity; SessionTurnManager alone owns
ordering. The shared slow Session-lookup ordering gap recorded during #6854
remains a disclosed limitation, not an invitation to change shared Delivery or
Turn semantics here.

The Controller owns one pending envelope selection for a capture. It maps the
current wire request to original request/output revisions and sentence ranges.
The listener owns codec/TTS and existing wire validation. `started` records no
playback completion. Only matching validated `drained` settles the selected
envelope; a lost or stale receipt retains it in full. New capture input is
submitted before considering any earlier result. No-speech recovery is a read
and playback selection, never an empty or synthetic user submission.

Keep whole sentences and preserve essential numbers, negatives and outcomes.
Use current Bot display name for a long-work transition. Respect current
sentence limits and the 30-second audio budget. If a result cannot be safely
represented, withhold it and leave its full text in Web. No automatic idle
speech, playback worker outside listener lifetime, or private Session FIFO.

## Behavior evidence and implementation order

The first new acceptance test must protect this observable contract:

> A normally paired hardware request crosses a managed listener and real UDS,
> reaches the bound partner Session through shared Delivery, executes an
> ordinary test-owned tool through the real Vibey adapter, and commits one Web
> reply after the voice waiter is cancelled.

The credible regression is the released isolated `DeviceChat` path, which
cannot execute that tool or create that shared reply. Existing device tests
intentionally assert the old empty-tool behavior; existing Surface tests do
not exercise hardware listener authority. A mock that performs admission or
executes the tool itself would not prove this contract.

Use test-owned HOME/XDG/Avibe roots and SQLite, a child listener recorded by
the test/managed launcher, actual Unix sockets, existing pairing fixtures,
scripted model/STT/TTS providers and a harmless test-owned tool. No live
account/provider/firmware is involved. Assert path redirection before the
first representative write; join every process/task started by the test.

Subsequent checks protect these independent boundaries:

- Managed manual start and restore select the same authority path. An ordinary
  local IPC client has no listener identity, and unavailable peer evidence
  refuses. These are defensive admission checks, not exploit probes.
- Current binding is necessary at every effect boundary. Missing binding,
  retired generation and retarget round trip cannot fall back or release old
  playback. Accepted work still completes in its original Web Session.
- Exact request retry is idempotent and a different payload conflicts.
  Shared admission owns start/steer order and bounded saturation.
- A fresh question owns the current envelope even with an older completed
  result pending. No-speech and explicit recovery select old attributable
  output without submitting it again. Lost drain replays the whole envelope.
- Mixed-source unaddressed results stay private. Hardware provenance reaches
  the model on initial input, steer and recovery without changing Web text.
- Native approvals remain approvals. Voice assent has only the same
  conversational meaning as the same typed reply.
- Real cancellation, timeout, error and close paths release waiters and audio
  tasks. No claimed global thread join beyond the code actually responsible.
- Old/new host/plugin combinations and released pairing fixtures load and
  negotiate exactly as above.

Before implementation review, run focused host/plugin/Surface tests, related
broad tests, cold imports, changed-Python Ruff and diff checks. Independent
review must trace the actual lifecycle and source-of-truth owners. Review the
current PM cyh checklist item by item with file:line and behavior-test evidence;
inherited exposure and missing platform evidence remain explicit gaps.

No native Windows support is claimed for this Unix listener path. The optional
plugin already imports POSIX `fcntl`; simulated TCP peers are not native
Windows validation. Real backend latency, physical audio quality, firmware,
live providers and installation are not established by hermetic tests.

## Current evidence

Source mapping was read at the baseline. The existing pairing/settings/chat,
Vibey commit and Surface shared-Delivery checks passed: 105 passed, 6 skipped
(`/tmp/cores3-slow-baseline.txt`).

The real managed-child/paired-WSS/Unix-IPC acceptance test now passes. It runs
the shared Delivery and Vibey tool loop, disconnects while a harmless tool is
blocked, then verifies the same committed message ID and text through the Web
messages API. Replacing only the handler with the baseline source fails at
tool entry: the old provider gets no tools and produces no shared Delivery or
Web result. This is a historical-handler regression, not a whole-checkout red
run. Routing and Model Hub resolution use explicit doubles; full Controller
initialization and physical devices are not claimed.

Local evidence before review: 534 host/Surface/control/settings tests passed;
300 codec/listener/legacy tests passed, followed by 31 passing lifecycle cases
after updating their stale fixture from non-streaming chat to the released
streaming protocol. The owner set has 31 passing cases and the final budget
set has 16. Actual
old/new/old handler switching on one detached listener and released-writer
A→B→A with a new managed launch passed with the E2E (3 tests).
The final codec/process/budget set passed 38 tests, including an additional
real Session reply-to-WSS-drain test. The real tool E2E also verifies the
immutable hardware origin/policy and the provider-visible source explanation.
Tests use scripted external providers. Codec discovery on this machine needs
an explicit fixture source pointing at an already installed Opus library;
the production fixture copies it into test-owned state. Plain discovery skips
codec-dependent tests here, so those skips are not audio evidence.

The receipts regressions first failed on rename between selection and drain,
over-120-character two-sentence output, and a full replay window refusing new
admission. Two later red cases showed lazy second-sentence encoding crossing
the processing deadline and an oversized second sentence discovered after
playback started. Session envelopes are now wholly encoded and sized before
the separate playback clock. Their production fixes now pass. Every receipt key follows
committed raw content, independently of display-name rendering.

### Recovery details (decisions 1596 and 1601)

Normalize final-STT whitespace, trailing sentence punctuation and English case.
Only the complete strings `read the previous result` and `读一下之前的结果`
select explicit recovery. They share the empty-capture eligibility owner and
never submit another Session input. No eligible result produces one localized
short envelope for an explicit command; a silent capture ends silently.
Ordinary questions containing those words still submit normally.

The pending window holds 128 requests per launch/binding. Overflow evicts the
oldest item outside the current envelope to Web-only, without notice or badge.
It is not a durable-admission quota. Exact retries do not revive evicted items;
the current envelope remains protected until its receipt. Optional earlier-
result notices use spare sentence/character capacity and at most 100 ms of
remaining quick-answer budget; they never settle the earlier result.

The plugin passes its existing control-request admission deadline as the
absolute capture-stop +24 bound; the host checks it inside the binding/reserve
transaction, including before commit. The host derives its graceful quick-reply
deadline from the same field. The plugin separately bounds its answer wait at +28 and synthesis
plus encoding at +40. Cancellation joins the active Host IPC context. Server
SQLite/projection executor reads can finish after a cancelled waiter; this is
not a claim of globally joined executor threads.

Audio exceeding the whole-envelope 30-second bound and local deterministic
`invalid_speech` can remove the selected output revision from playback
eligibility. Other provider failures, encoding errors, timeouts, disconnects
and missing receipts retain replay eligibility. Edited output is considered
again. If a `started` confirmation is lost or the device never starts, a new
WSS conversation can replay the unsettled answer. Terminal copy distinguishes
actual attributable Web output, failed/canceled/retired work and absent output;
`completed` alone never implies a result exists.

### First-review closure

The first independently reviewed implementation head, `d01444c2eb`, had two
P2 and seven P3 findings. Decisions 1615, 1623 and 1633 authorize the bounded
closure below. The changed owners remain Controller lifecycle, DeviceSessions
playback/admission, and the existing UI runtime identity; shared Delivery/Turn,
firmware and idle behavior are unchanged.

| Finding | Consuming regression evidence |
| --- | --- |
| F1 optional restore blocked IPC | `test_ipc_serves_while_restore_waits_and_shutdown_joins_worker`, `test_actual_ipc_restore_owns_codec_readiness_and_failure_cleanup`, `test_contested_diagnostic_log_cannot_hide_the_owned_child` |
| F2 unplayable output blocked later recovery | `test_unavailable_output_revision_is_skipped_without_settlement_or_web_loss`, `test_unavailable_requires_prepared_exact_envelope`, `test_playback_preparation_is_not_a_receipt_and_cannot_be_repeated`, `test_audio_budget_with_optional_notice_keeps_the_answer_for_plain_recovery` |
| F3 graceful response deadline | `test_absolute_quick_reply_deadline_bounds_slow_reads_after_admission`, `test_admission_expiring_inside_reservation_rolls_back_without_handoff`, `test_no_wire_start_before_host_marker_ack_or_after_processing_deadline` |
| F4 terminal copy | `test_terminal_copy_depends_on_attributed_output_and_actual_outcome` |
| F5 uncertain Start outcome | Parameterized ensure-result HTTP tests in `test_voicebox_settings.py` and the SettingsVoiceboxPage timeout/status-refresh component test |
| F6 exact UI caller and bounded identity checking | `test_owner_start_from_the_recorded_ui_crosses_a_real_socket`, `test_other_local_callers_are_refused_over_a_real_socket`, `test_a_held_record_lock_is_bounded_and_never_identity`, `test_a_cancelled_caller_keeps_the_slot_until_its_check_thread_exits` |
| F7 Store lock behind SQLite writer contention | `test_sqlite_contention_keeps_wss_responsive_and_unpair_prevents_late_admission` uses a real child, WSS PONG, pairing watch and SQLite writer; `test_sqlite_writer_contention_releases_pairing_lock_and_rechecks_unpair` covers the owner |
| F8 Windows cleanup lock regression | `test_unsupported_platform_has_a_typed_boundary_before_posix_calls` simulates the platform branch and process-local cleanup exclusion; native Windows remains a gap |
| F9 fixed error reason and host-owned retry decision | `test_short_upstream_failure_is_host_owned_and_retains_fixed_reason`, `test_not_heard_listens_again_only_after_the_matching_drained_receipt` |

The F6 socket test uses a child invoking the production UI registration and
IPC functions, not a complete `run_ui_server` boot. F7's historical comparison
substitutes only the saved pre-fix DeviceSessions owner; its failure is a real
WSS PONG timeout under writer contention, not a missing API. Provider and
codec fault tests name their doubles. A fixed error allowlist never includes
upstream response text, and ordinary provider failure is not permanent
playback ineligibility.

### Second-review subtraction

Independent review of `a0c0d69973` closed F1–F9 and found one new P3 class:
production state/API reached only by tests. Decision 1671 removes the unused
`Pending.omit_notice` flag and synchronous `ManagedListeners.ensure` wrapper,
including its exclusive release branch. `ensure_async` is the sole managed
launch entry; its cancellation, child cleanup and `aclose` ownership are
unchanged.

The listener, lifecycle and real WSS fixtures now use that production entry.
`test_close_joins_registration_race_and_retires_only_new_child` retains the
actual Popen registration/close race through `ensure_async`.
`test_audio_budget_with_optional_notice_keeps_the_answer_for_plain_recovery`
now rejects the combined package, reconnects and uses new empty capture IDs.
It drains the older result before recovering the fresh answer alone, checks
that a stale drain cannot settle it, and verifies unchanged durable request
and Delivery counts and Web rows. This consumer test passed before the subtraction:
the change removes unreachable machinery rather than changing playback
behavior. `Envelope.has_notice` still prevents attributing a combined
package's audio overflow to the answer alone.

Local validation of this subtraction ran the six changed device test files
with the existing isolated real-codec fixture: 86 passed and one existing
deadline test failed before its intended slow-read stage because its real
SQLite admission exceeded the test's 100 ms allowance. That unchanged test
passed on its single focused rerun. This is timing sensitivity in the test
setup, not evidence of a clean first integrated run. Changed-Python Ruff and
diff whitespace checks passed.

The pre-review upstream inventory was fetched at `origin/master=cb9d30111d`,
ten commits after the original base. `git merge-tree --write-tree` against
`a0c0d69973` succeeded without conflicts. Shared paths are the four English/
Chinese catalogs, `vibe/runtime.py` and `vibe/ui_server.py`; upstream changes
concern mail/memory copy and routes, and a service PID reservation from another
home. They do not modify the UI PID-token helper or voicebox consumers.
This inventory does not claim that a rebased or merged head was tested.

### Third-review test timing closure

Independent review of `91627416e2` closed N1 and found one new test-only P3,
T1: the short-answer test's 100 ms allowance covered real admission I/O before
the simulated clock offset took effect. Its earlier `deadline_expired`
failure therefore did not reach the slow-read behavior under test. The
reviewer's integrated run passed 631 cases with no skips, but that did not
resolve the observed timing sensitivity.

Decision 1699 limits the fix to that test and this evidence. Admission now
has a two-second real budget. Only after successful admission, the module's
wall clock is fixed at `admission_deadline + 3.6`; the four-second extension
minus the 200 ms reply margin leaves a 200 ms read window independently of
admission duration. Monotonic time and the event loop are unchanged. A
three-second outer watchdog accommodates admission and the short read while
still failing an incorrect full four-second wait. The test asserts that the
blocked read entered and was cancelled, and that exactly the transition
sentence was emitted. No production budget or implementation changes.

Validation: the focused test passed five consecutive runs in fresh processes;
the complete 48-case receipts file passed twice in fresh processes. Ruff and
diff whitespace checks passed. Earlier failure evidence remains recorded
above; these bounded repetitions are not a claim about all machine loads.

### cyh review of the fourth findings-bearing head

GitHub comment `8170074704` reviewed `2ebfea6f9d` and required six closures.
Items 1 and 4 repeat the earlier optional-lifecycle and terminal-truth classes.
The orchestrator independently checked the complete inventory, stopped editing
under the circuit breaker, and authorized one bounded closure in decisions
1769, 1778 and 1790. This is not a new Surface/Delivery architecture, firmware
change, idle policy or installation.

| Requirement | Owning decision |
| --- | --- |
| 1: optional restore and shutdown | At this historical head, independent read-only preflight (superseded below by decision 1917); one feature-owned daemon worker; bounded teardown after synchronous authority revocation; managed-only temporary FD startup/commit dependency with a real process-exit test. |
| 2: clock-stable listener identity | Reuse `runtime.process_start_token` in lease/readiness and Controller Popen identity. Keep old fields for released readers; old-format cooperative upgrade is explicit and conservative. |
| 3–4: completed steers and terminal truth | One outcome decision serves immediate speech, optional notices and recovery. Failed, canceled or retired work cannot advertise or speak a success result. Successful attributable complete output may speak even when addressed to a later capture; ongoing work alone gets a transition/steer acknowledgment. |
| 5: quoted sentence endings | Host projection and plugin event validation share a pure complete-sentence predicate. Closing quotes retained by the splitter are accepted without changing the spoken text or sentence/character/audio limits. |
| 6: ordinary doctor | Reuse read-only target diagnostics without calling managed status or exposing Session IDs/listener capabilities. Ordinary callers retain their existing refusal on execution and ensure. |

The terminal regression matrix initially failed 14 cases for the intended
outcome/steer errors, with 7 controls passing. The expanded receipt owner tests
use real binding, Delivery, Turn and output rows; their listener identity and
Agent execution remain explicit fixtures. A separate three-case optional-notice
comparison loaded the reviewed DeviceSessions implementation into the test
process: failed/canceled old outputs failed, and the active-steer control passed.
It did not modify the checkout or claim a full historical checkout run.
The current receipt and quote consumption files pass 91 cases. An intermediate
test fixture incorrectly tried to create two active Turns in one Session and
failed the existing uniqueness constraint before its assertion; it now uses
real steer acceptance into the one active Turn. This setup failure is not
claimed as regression evidence.

The old PR head's CI shard 10 also exposed an unmigrated status caller in
`test_voice_cold_custody_runs_off_loop`: a bare ordinary caller was refused before
its expected `asr_available` field, yielding `KeyError`. This was reproduced
locally. Decision 1818 permits only that fixture to enter the actual managed
handler with a real DeviceSessions owner and an explicit peer-verification
double. The original cold unseal/off-loop assertion remains; ordinary callers
remain refused, and the test is not redirected to the legacy handler.

The same old head's CI shard 5 exposed a separate platform-test fixture issue:
globally replacing `os.name` made a cold Linux import construct `WindowsPath`.
Decision 1825 limits the correction to the listener module's platform signal,
without changing product support or warming imports to hide the failure.
The aggregate fast gate reports these two shard failures; it is not a third
root cause. The simulated platform check remains distinct from native Windows
evidence, which is still absent.

Lifecycle regression evidence includes a saturated real pool with hardware
disabled, a complete IPC host process exiting with a permanently blocked
optional worker, an actual delayed Popen whose late child cannot enter Codec
or Store, precommit claim/WSS refusal, and a committed detached child surviving
Controller close. The ready-child cancellation test first exposed leftover
readiness files; cancellation now wakes ordinary cleanup before a 250 ms
child-local emergency-exit fallback. A real-process test pauses the monitor
between reading COMMIT and publishing it, guarding the COMMIT-followed-by-EOF
race. Both cleanup and commit-race tests failed before their respective fixes.
The final lifecycle/listener/identity/pairing/Session compatibility group passed
112 tests without skips; the platform-boundary test separately passed in a
cold pytest process.

The benign nested verifier test proves the narrower emergency-exit guarantee:
the uncommitted listener exits first, the already spawned subprocess has no
startup FD and briefly continues, then exits on its own. No Store/lease or
listening port appears. This demonstrates the cleanup limit, not a production
verifier timeout or whole-subtree guarantee.

Final local integration of 16 device/settings/custody files passed 534 tests
with no skips. The real-listener cases used the existing PyAV libopus through
the test fixture's process-local source override and normal isolated installer;
production dependency discovery and signature verification were unchanged.
The full internal-server file separately passed 176 cases during this closure.
All changed and new Python files passed Ruff, and the diff whitespace check
passed. UI code was unchanged this round; its prior build/typecheck and
22 component-test results are historical evidence, not rerun results.
These local checks do not erase the two failures on the old remote head or
constitute a new-head CI pass.

The pre-review upstream refresh reached `f874508d63`, 17 commits after the
original base. Shared paths remain the four catalogs, `vibe/runtime.py` and
`vibe/ui_server.py`; their upstream hunks concern mail/memory/backend-error
copy, mail routes and other-home service PID reservation. Upstream also changes
ordinary Vibey overflow/refusal recovery in `#6879`. Although those files do
not overlap this branch, they are part of normal Session execution and are
included in the independent review inventory for terminal-output interaction.
No rebased or merged checkout has been built or tested.

Four nonconditional observations from the same review are recorded without
implementation in this round: Settings can show an unregistered legacy/manual
listener as running; the partner display name is currently English; pending
unrepresentable results can exhaust the optional-notice scan budget; and the
caller-verification error's suggested page reload does not replace the UI
server identity. These remain separate follow-up inventory, not merge-blocking
requirements added to this closure.


### cyh review of the fifth findings-bearing head

Comment `8172089232` on `35fd2114f98d61f137c39b55313971f60bd0e21d`
confirmed all six preceding requirements, but found two blocking regressions:
healthy empty WAL files were refused, and successful COMMIT writes were confused
with confirmed starts. The prior independent clean verdict and its nonblocking
COMMIT-race classification are superseded. The orchestrator classified these as
the recovery/retirement and startup-result-truth families and authorized only
the two closures, the corresponding physical-open inventory and risk copy in
decision 1917. Decision 1925 permits the same attempt to signal only its own
ACK-detached, unregistered child on cancellation, without waiting or adding
another executor, timer, handshake stage or cleanup owner.

| Attempt observation | Reported result | Cleanup ownership |
| --- | --- | --- |
| No COMMIT sent; startup fails or expires | Existing typed failure | This attempt retires only its own uncommitted child. |
| COMMIT sent; acceptance or final verification is not confirmed | `listener_unconfirmed` / 504, status refresh, no retry | This attempt revokes the FD and retires its own unregistered child; cancellation signals it without waiting, and the worker reaps it. |
| ACK received, live identity/lease verified, registration wins cancellation fence | Confirmed `ManagedLaunch`, including when worker return is delayed | Controller shutdown revokes peer authority but preserves the registered detached child. |
| Healthy registered child reused | Confirmed existing `ManagedLaunch` | The new attempt owns no child to terminate. |
| Caller cancellation or Controller close wins | Cancellation, bounded grace | No late registration; the actual worker retains its slot until it exits. |

The first six consuming regressions at the old head produced five semantic
failures and one normal-start pass: parent return after commit reported failure;
late COMMIT and lost ACK both falsely reported success; and real TRUNCATE made
both Settings and startup intent unreadable. The old-head CI inventory failure
also identified exactly the two independent physical opens removed here.
No whitelist was added. The initial corrected regression plus unchanged
physical-open inventory run passed eight cases.

The intent tests now exercise live and empty WAL, reopening the normal shared
pool, pool saturation, a worker blocked with a checked-out connection, whole
process exit, UI lock/pool ordering, connection return before plugin calls, and
Off between preflight and launch. The acceptance tests use real inherited FDs,
real Popen children and held leases; the small handshake child substitutes for
Codec/network serving, whose existing real-listener tests remain. They cover
normal acceptance, late parent return, expired COMMIT, lost ACK and repeated
cancellation while post-ACK lease verification is blocked. A separate real UDS
UI exchange preserves the typed `listener_unconfirmed` refusal.

The next human review explicitly retains restart under load and voice-off
shutdown compared with master as pending acceptance work. Local isolated
process tests do not replace that request. Native Windows, physical CoreS3,
live providers, full UI boot and the existing codec-verifier cleanup limit
remain unverified or limited as recorded above.

Nonblocking observations stay outside this closure: high descriptors with
`select.select`, the admitted writer's factory-lock error classification,
straight single-quote sentence endings, and the prior four optional notes.
Anyone within speaking range of the paired device can submit requests to the
partner with the Owner's authority; pairing identifies the device, not the
speaker. Existing system approval requirements still apply.

Final local validation for this closure: 12 relevant listener, lifecycle,
identity, control, settings, physical-open inventory, real Session E2E,
compatibility, contention, pairing and custody files passed 260 cases with zero
skips (182.36 seconds). The initial integration had 259 passes and one stale
status-inventory assertion that allowed only `listener_failed` among 5xx
refusals; it now also allows the existing `listener_unconfirmed` 504. That
intermediate failure is not a flaky-test claim or an old-head CI rerun.

The five real-FD start-result cases and three process-exit cases passed again
in two fresh processes (8/8 each). The simulated unsupported-platform boundary
passed alone in a cold process (1/1); this is not native Windows evidence.
Changed Python files pass Ruff and the diff whitespace check passes. Real codec
cases use the existing test-only PyAV libopus source override and normal isolated
installer. UI and provider/device behavior were not rerun or broadened.

### Integration after the realtime diagnostic change

The orchestrator confirmed that `#6903` landed as
`c74a76a632abc51c5557f04a1b113438bd0e0267` and authorized rebasing this
branch onto it. The pre-rebase closure remains available at
`c6e15dcb183a3885a05a203ac707b1396ace0c3d`. The range comparison preserves
the shared-engine and START/COMMIT/ACK patch unchanged. The sole textual
conflict was `_transcribe`: it now retains both the upstream `stt_failure`
diagnostic and the existing rule that only the non-Session path locally turns
a refused short clip into `not_heard`.

The managed handler forwards the existing typed `failure_detail` for failed
transcription. No realtime fallback, managed permission or speech policy is
added. A real paired WSS listener and kernel-verified UDS peer exercise the
normal `cloud_audio` HTTP client against a local synthetic 502 provider. The
long-clip case failed before these two forwarding lines because the detail
was absent. The short-clip control passed before and after: the host owns its
`not_heard` result, the matching playback receipt permits listening again, and
neither case admits a Session tool request. The long-clip case checks the
child's persisted diagnostic and elapsed STT time; neither response nor log
contains the upstream body. This is real local transport and codec evidence,
not a physical-device or live-provider test.

The first three-file compatibility run had 64 passes and 34 failures, all in
`test_device_realtime.py`. That module imports the legacy `serving` helper,
but pytest does not inherit the defining module's fixture marker. Its requests
therefore reached the new managed boundary and were refused before the tested
realtime path. The orchestrator independently reproduced the fixture correction
and approved decision 2103: import the existing `legacy_host` fixture and apply
its marker to that module only. Managed tests continue to use the actual
managed handler and peer verification.

The corrected compatibility, realtime and slow-budget group passes all 98
cases without skips. The isolated Opus fixture uses the same existing-library
override as earlier runs. The integration's Python lint and whitespace checks
pass. A UI build attempt passed import validation but could not compile because
this worktree lacks its local Vite/TypeScript dependencies and resolved an old
global `tsc`; no successful candidate UI build is claimed by that attempt.
The complete candidate still requires independent exact-head review and fresh
GitHub checks before delivery.

### Short-clip diagnostic parity closure

Independent review of `e5c1025776843cd866ce031bf3a2984f7c3ca939` confirmed
the two lifecycle closures and their shared-consumer compatibility, but found
one new nonblocking P3: the managed host converted an upstream short-clip
failure to a successful `not_heard` response without its diagnostic detail.
This is the sixth findings-bearing head; "no blocking findings" was not
recorded as "zero findings." The orchestrator independently reproduced the
missing 502 detail and approved only this diagnostic closure in decision 2145.

The host now carries the existing typed `VoiceUpstreamFailure.detail` on that
recovered response. The plugin uses the same fixed diagnostic predicate as
`HostFailure`, extracted without changing its allowed values, before adding
`stt_failure` to the turn log. The host still owns short-clip recovery; phases,
budgets, receipt matching and permissions do not change.

The existing real managed WSS/UDS/local-HTTP consumer test now covers short
502, successful 200 with an empty transcript, and long 502. Before the fix,
only the short-502 diagnostic assertion failed; the two controls passed.
Successful empty transcription has no failure diagnostic, and upstream
response text is absent from both IPC payloads and the listener's log.
The independent 845-case run and three repeated 67-case lifecycle runs belong
to the preceding e5c1 head, not this follow-up.

After the diagnostic fix, compatibility, realtime, slow-budget and the existing
legacy short-clip refusal regression pass 100 cases without skips. Changed
Python files pass Ruff, and the whitespace check passes. The UI build is being
prepared with the worktree's lockfile and an isolated HOME/npm configuration
and cache; its outcome must be recorded separately before any push.


### Integration with landed local device controls (#6906)

The reviewed `21376ad75668ccdb4f008c124643999ff0afd14c` was preserved on
`backup/cores3-before-6906-2137` and was never pushed. Its isolated locked UI
build passed. Push-time master first added #6885 (desktop interruption on
Turn closure), then #6906 at `cfcb000d07313492034ba2a946bfd41bd65e3cd0`.
The orchestrator withdrew the earlier push authorization and required this
rebase and one managed-control seam (decision 2175). The prior six
findings-bearing heads remain recorded; upstream integration is not another
finding against 2137.

The rebase keeps the upstream connection-local controls helper, its deadline
and dispatch guards, RuntimeError-based ScopeEnded, immediate scope revocation
on receiver rejection, and legacy control history. The three initial conflict
files were server.py, test_device_scope.py and test_device_voice.py. Scope's
current upstream control-read cancellation test is retained; the legacy
voice test keeps its new capability cases and the existing legacy-host fixture.
The managed short-clip diagnostic allowlist and non-Session recovery guard
are preserved. All listener lifecycle code remains unchanged from 2137.

Managed open now advertises device_control. The current WSS must also
negotiate both mcp and integer avibe_voice_mcp version 1. Managed transcription
always carries and verifies conversation_id/request_id, including on capable
boards. After that transcription and before Session admission, the existing
controls helper runs within the admission budget. A miss follows the existing
chat_stream path. A hit calls the managed device_control action, which verifies
the managed peer and binding again and creates only an in-memory Envelope
with no source request or output revisions. The current capture's started
and matching drained receipts own that envelope. The legacy DeviceChat is
never invoked for managed confirmation. No partner Delivery, Model Hub call,
Web message or managed persistent history is created. Raw device results and
SSIDs stay out of host IPC and logs; mute, unsupported tools, timeout and
older-firmware semantics remain the #6906 contract.

The new primary consumer test uses actual paired WSS, managed child, kernel
UDS peer, host handler, codec, playback and receipt owner. Providers and the
firmware MCP response are doubles. On the rebased code before this seam, the
volume case failed because it received partner TTS instead of MCP; the normal
request and old-firmware controls passed. The seven cases cover volume, mute,
battery, timeout, unsupported tool, an unmatched request and old firmware.
A separate receipt-owner test seeds an earlier partner result in real storage
and verifies that invalid local receipts are refused and a matching receipt
cannot settle the earlier result. Its listener peer remains an explicit double.

The first combination had seven new control cases passing and five failures
in existing budget tests: three hand-built Conversation fixtures omitted the
new upstream controls member. Only their disabled-helper initialization was
added; no production fallback or permission change was introduced for tests.
The final integrated validation and independent exact-head review are recorded
with the delivery evidence. No push, installation, firmware change or physical
acceptance is authorized by this integration step.

Final author validation for this integration: 13 consumer/lifecycle/inventory
files passed 456 cases with zero skips. This includes both legacy and managed
voice, current controls, short-clip diagnostics, scope cancellation, sentence
projection, admission/playback timing, receipt attribution, startup acceptance,
bounded restore and physical-open inventory. All 38 changed Python files pass
Ruff and the diff check is clean. The isolated UI build passed imports,
TypeScript and Vite using the already locked local dependencies; package.json
and package-lock.json were verified byte-identical to the successful 2137
isolated install. These checks do not replace new-head independent review or
GitHub CI, or the outstanding physical restart/voice-off acceptance.
