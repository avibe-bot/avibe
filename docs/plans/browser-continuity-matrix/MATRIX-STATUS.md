# Browser continuity matrix: status

Generated from `tests/test_browser_continuity_matrix.py` by
`python -m tests.test_browser_continuity_matrix`. Do not edit by hand.

Target: `browser continuity commit boundary`. Executable cells: **486**. Red on the target: **0**.

Every executable cell builds the same hermetic world (temporary `AVIBE_HOME`, real config writer,
real SQLite registry, a real owner decision and Controller lifetime, a receipt published through
the real journal, an RS256-verified link, the real `BrowserChannel` or the real dedicated
listener), drives one consumer to its decisive window, commits one real invalidation there, and
asserts the consumer's final local effect against the durable state captured when the
invalidation committed.

A red cell is reported as xfail only when its invalidation committed and the oracle failed with
the cell's named symptom. A missed seam, a failed invalidator, a setup error, an unexpected
exception, a different symptom, or a red cell that passes all fail the suite, so this table is
exactly what a passing run observes.

Legend:

- `A` applied.
- `R` reconnect: a proven receipt rollover wins; nothing stale is applied or revoked, nothing
  durable changes after the invalidation, and a live connection is released.
- `U` unknown: nothing stale is applied or revoked and nothing durable changes after the
  invalidation; the caller may retry and a supervisor pauses.
- `D` dropped: the caller-authorized durable grant action commits, its notification to the stale
  connection is not delivered, and a proven rollover also releases the connection.
- `F` fresh: the effect may apply only after a fresh account check that follows the aging.
- `C` current: the account result is current and applies; its hold projection follows the grant
  row as it stands after the change.
- `P` pending: the publication result is not reported or recorded as current; the receipt and
  the journal (acknowledgement, intents, high-water mark, conflict) do not move on a stale result.
  For endpoint withdrawals, winner history may be kept, recovery reconciles the account's real
  winner without replaying the removed endpoint, and the journal is not wedged.
- `H` the endpoint invariant holds.
- `**X!**` marks a red cell; `.` not applicable.

Oracle notes:

- A refusal must be a typed `MobileError` and must not be a definitive link verdict
  (`invalid_link`, `credential_retired`, `link_revoked`, `credential_reused`) derived from a stale
  result.
- When the invalidator's own writer revokes the link (`link_revoked`, `owner_changed`,
  `pairing_retired`), a definitive answer derived from that current row is accepted, but only
  with provenance: the durable state after the consumer must equal the state captured when the
  invalidation committed, so a late success and a late denial end in the same state.
- The decisive window closes at the consumer's final check. Where an in-memory delivery is
  gated by a check followed only by synchronous application, a change after that check is a
  later event, so the change is committed as the delivery starts instead.
- Lock phases: in the config phase another thread commits while the consumer is about to take
  the real config lock, so only a check inside the writer observes the change. In the SQLite
  phase another thread commits only if it can take the config lock without waiting, which is
  possible exactly when the consumer pinned its config and released the lock before SQLite;
  otherwise the consumer is serialized first and its effect is expected to apply.
- Read-only requests may still reach the account service after a later invalidation; only
  their application is judged. Side-effecting publication sends are judged only for snapshots
  consumed after the change committed.

## Durable invalidators x account consumers

| invalidator | `install` | `authenticate_200` | `authenticate_403` | `ticket` | `attach` | `refresh_200` | `refresh_403` | `refresh_recovery` | `revoke` | `create` | `click` | `recover` | `take_back` | `offer_frame` | `snapshot_request` | `snapshot_frame` | `snapshot_upload` | `snapshot_return` | `wait_for_user` | `resume_reply` | `resume_reply_send` | `register_continuation` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A |
| `receipt_rollover` | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | D | D | D | A |
| `config_credentials_replaced` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `config_damaged` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `channel_closed` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `controller_stopped` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `controller_handover` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `pairing_retired` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `reset_marker` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `link_revoked` | . | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `owner_changed` | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | U | D | U |
| `observation_expired` | U | U | U | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . |
| `assertion_expired` | U | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . |
| `authority_aged` | . | U | U | U | U | U | U | U | . | U | U | U | . | U | F | U | . | F | D | D | D | A |
| `hold_ended` | . | . | . | . | . | . | . | C | . | . | . | . | . | . | . | . | . | . | U | . | . | U |
| `hold_transferred` | . | . | . | . | . | . | . | C | . | . | . | . | . | . | . | . | . | . | U | . | . | . |
| `rollover_with_channel_closed` | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | U | U | D | U |
| `rollover_with_config_damaged` | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | R | U | U | D | U |

## Durable invalidators x publication consumers

| invalidator | `publication_put` | `publication_claim` | `publication_get` | `publication_get_landed` | `publication_presend` | `publication_refusal` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A | A |
| `receipt_rollover` | . | . | . | . | . | . |
| `config_credentials_replaced` | P | P | P | P | P | P |
| `config_damaged` | P | P | P | P | P | P |
| `channel_closed` | P | P | P | P | P | P |
| `controller_stopped` | P | P | P | P | P | P |
| `controller_handover` | . | . | . | . | . | . |
| `pairing_retired` | P | P | P | P | P | P |
| `reset_marker` | P | P | P | P | P | P |
| `link_revoked` | . | . | . | . | . | . |
| `owner_changed` | . | . | . | . | . | . |
| `observation_expired` | . | . | . | . | . | . |
| `assertion_expired` | . | . | . | . | . | . |
| `authority_aged` | . | . | . | . | . | . |
| `hold_ended` | . | . | . | . | . | . |
| `hold_transferred` | . | . | . | . | . | . |
| `rollover_with_channel_closed` | . | . | . | . | . | . |
| `rollover_with_config_damaged` | . | . | . | . | . | . |

## Config-lock phase (representative)

| invalidator | `install` | `authenticate_200` | `authenticate_403` | `revoke` | `create` | `click` | `take_back` | `wait_for_user` | `resume_reply` | `register_continuation` | `publication_put` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A | A | A | A | A | A | A |
| `receipt_rollover` | R | R | R | R | R | R | R | D | D | A | . |
| `config_credentials_replaced` | U | U | U | U | U | U | U | U | U | U | P |
| `channel_closed` | U | U | U | U | U | U | U | U | U | U | P |
| `link_revoked` | . | U | U | U | U | U | U | U | U | U | . |

## SQLite-writer phase (representative)

| invalidator | `install` | `authenticate_200` | `create` | `click` | `wait_for_user` | `resume_reply` | `publication_put` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A | A | A |
| `config_credentials_replaced` | U | U | U | U | U | U | P |
| `config_damaged` | U | U | U | U | U | U | P |
| `link_revoked` | . | U | U | U | U | U | . |

## Endpoint transitions x publication results

| invalidator | `ack_reply` | `ack_writer` | `first_put` | `claim_presend` | `claim_reply` | `readback_landed` | `readback_unsent` | `frozen_high` | `frozen_conflict` | `refusal_409` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| `lan_removed` | P | P | P | P | P | P | P | P | P | P |
| `listener_stopped` | P | P | P | P | P | P | P | P | P | P |
| `https_only_stopped` | . | . | P | P | P | . | . | P | P | . |

## Endpoint transitions x listener consumers

| invalidator | `endpoint_presend` | `endpoint_liveness` | `listener_close` |
| --- | :-: | :-: | :-: |
| `none` | H | H | H |
| `lan_removed` | H | H | H |
| `lan_replaced` | H | H | H |
| `listener_stopped` | H | H | H |
| `loopback_only_stopped` | H | H | H |
| `https_only_stopped` | H | H | . |
| `listener_crashed` | H | H | H |
| `late_bind_after_stop` | H | H | H |
| `loopback_bind_after_stop` | H | H | H |
| `lan_removed_during_stop` | . | . | H |
| `lan_replaced_during_stop` | . | . | H |
| `close_fault` | . | . | H |

## Red cells by cause


## Invalidators

| family | invalidator | production writer or transition |
| --- | --- | --- |
| durable | `none` | control: no invalidation |
| durable | `receipt_rollover` | vibe/browser_channel_identity.py:433-438 (scope reissue, same binding) |
| durable | `config_credentials_replaced` | config/v2_config.py:5355 V2Config.save |
| durable | `config_damaged` | config/v2_config.py:4774-4800 (load_warnings on an outside edit) |
| durable | `channel_closed` | vibe/browser_channel_setting.py:153-159,172-174 |
| durable | `controller_stopped` | core/device_channel_release.py:186-191 |
| durable | `controller_handover` | core/device_channel_release.py:168-191 (stop, then a successor) |
| durable | `pairing_retired` | storage/device_registry.py:42-91 |
| durable | `reset_marker` | vibe/binding_reset.py:43-49 |
| durable | `link_revoked` | storage/device_channel_registry.py:599-641 (sign-out) |
| durable | `owner_changed` | storage/device_channel_registry.py:106-115 via core/handlers/devices.py:72-96 |
| durable | `observation_expired` | core/handlers/devices.py:104 (180 s observation bound) |
| durable | `assertion_expired` | storage/browser_account_links.py:46 (exp + leeway) |
| durable | `authority_aged` | core/handlers/browser_channel.py:50-53,1278-1279 |
| durable | `hold_ended` | core/handlers/browser_channel.py:1023-1030 (grant writer) |
| durable | `hold_transferred` | storage/browser_handover_grants.py:68-72 via core/handlers/browser_channel.py:1075-1081 |
| durable | `rollover_with_channel_closed` | both writers above, rollover first |
| durable | `rollover_with_config_damaged` | both writers above, rollover first |
| endpoint (publication) | `lan_removed` | vibe/browser_loopback.py:131-142 (withdraws a published LAN endpoint) |
| endpoint (publication) | `listener_stopped` | vibe/browser_loopback.py:193-199 (stop with a LAN endpoint published) |
| endpoint (publication) | `https_only_stopped` | vibe/browser_loopback.py:79,193-199 (identity-only publication) |
| endpoint (listener) | `none` | control: no transition |
| endpoint (listener) | `lan_removed` | vibe/browser_loopback.py:131-142 |
| endpoint (listener) | `lan_replaced` | vibe/browser_loopback.py:131-156 |
| endpoint (listener) | `listener_stopped` | vibe/browser_loopback.py:193-199,98,116 |
| endpoint (listener) | `loopback_only_stopped` | vibe/browser_loopback.py:125-127,193-199 |
| endpoint (listener) | `https_only_stopped` | vibe/browser_loopback.py:79,125-126,193-199 (no local listener) |
| endpoint (listener) | `listener_crashed` | vibe/browser_loopback.py:127-128,161-167 |
| endpoint (listener) | `late_bind_after_stop` | vibe/browser_loopback.py:145-150 |
| endpoint (listener) | `loopback_bind_after_stop` | vibe/browser_loopback.py:89-92 (initial loopback bind) |
| endpoint (listener) | `lan_removed_during_stop` | vibe/browser_loopback.py:133-142 (stop as the listener leaves the active maps, before the snapshot replacement and close) |
| endpoint (listener) | `lan_replaced_during_stop` | vibe/browser_loopback.py:133-142,145-156 (replaced network: stop as the listener leaves the active maps, before the snapshot replacement and close) |
| endpoint (listener) | `close_fault` | vibe/browser_loopback.py:32-39,164 |

## Consumers and their decisive window

| consumer | code | decisive window |
| --- | --- | --- |
| `install` | core/handlers/browser_account_channel.py:71-89 | Install: the authority reply is held after assertion and owner checks. |
| `authenticate_200` | core/handlers/browser_account_channel.py:92-114 | Authenticate success: the authority reply is held before the final touch. |
| `authenticate_403` | core/handlers/browser_account_channel.py:99-108,127-151 | Authenticate denial: a late access_denied must not revoke after a change. |
| `ticket` | core/browser_channel_ipc.py:271-283; core/handlers/browser_channel.py:142-152 | Post-authenticate ticket: the change lands after authentication returns. |
| `attach` | core/handlers/browser_channel.py:324-345,1096-1104 | Attach: the change lands after attach's preflight, before its predecessor writer. |
| `refresh_200` | core/handlers/browser_channel.py:209-288 | Supervisor success: the reply is held while the change commits. |
| `refresh_403` | core/handlers/browser_channel.py:243-260; browser_account_channel.py:39-68 | Supervisor denial: a late access_denied after the change. |
| `refresh_recovery` | core/handlers/browser_channel.py:272-287 | Unpause: a paused, parked hold recovers only with current authority and its current row. |
| `revoke` | core/handlers/browser_channel.py:290-307 | Active revoke: the change lands after the revoke preflight, before its writer. |
| `create` | core/handlers/browser_channel.py:476-505,1346-1366 | Create: after the operation captures its decision, before the offer writer. |
| `click` | core/handlers/browser_channel.py:706-781 | Click: after the click captures its decision, before the settle writer. |
| `recover` | core/handlers/browser_channel.py:385-406,1141-1169 | Recover on a new connection: after its decision capture, before the recovery writer. |
| `take_back` | core/handlers/browser_channel.py:408-416,1172-1183 | Take-back: after its decision capture, before the end writer. |
| `offer_frame` | core/handlers/browser_channel.py:507-511,1379-1396 | Offer delivery: immediately before the frame's read gate. |
| `snapshot_request` | core/handlers/browser_channel.py:513-552 | Snapshot: the change lands after the grant read, before the read is queued. |
| `snapshot_frame` | core/handlers/browser_channel.py:625-644 | Delivery of a queued read: the change lands as delivery starts, before its gate. |
| `snapshot_upload` | core/handlers/browser_channel.py:646-659 | Upload acceptance: the change lands as the upload arrives, before its gate. |
| `snapshot_return` | core/handlers/browser_channel.py:568-600 | Return to the agent: the change lands after the upload, before the return's gates. |
| `wait_for_user` | core/handlers/browser_channel.py:783-801,1044-1049 | Wait for user: after its decision capture, before the park writer and notification. |
| `resume_reply` | core/handlers/browser_channel.py:809-848,1075-1081 | Resume: after its decision capture, before the resume writer and notification. |
| `resume_reply_send` | core/handlers/browser_channel.py:822-844 (an awaited projection after the committed transfer, 823-824; none means serialized) | Resume: during the awaited end projection between the resume writer and its notification. |
| `register_continuation` | core/handlers/browser_channel.py:803-807,1052-1060 | Continuation: after its decision capture, before the successor writer. |
| `publication_put` | vibe/browser_publication_recovery.py:58-73; vibe/browser_channel_identity.py:400-405,424-438 | Endpoint PUT acknowledgement and its journal commit and receipt write. |
| `publication_claim` | vibe/browser_publication_recovery.py:75-85 | Claim acknowledgement by a newly started Controller. |
| `publication_get` | vibe/browser_publication_recovery.py:121-170 | GET readback that settles a PUT lost before it landed. |
| `publication_get_landed` | vibe/browser_publication_recovery.py:121-160 | GET readback that settles a PUT which landed but whose reply was lost. |
| `publication_presend` | vibe/browser_channel_identity.py:382-386 | Best-effort pre-send check: a change committed before the PUT is consumed. |
| `publication_refusal` | vibe/browser_channel_identity.py:318-333,389-396 | Definitive registrar refusal (late 409) and its compare-and-clear. |
| `ack_reply` | vibe/browser_publication_recovery.py:58-73 (PUT reply) | Endpoint PUT: the account reply is held while the snapshot is withdrawn. |
| `ack_writer` | vibe/browser_channel_identity.py:400-405 (journal commit writer) | Endpoint PUT: the snapshot is withdrawn as the journal commit opens its SQLite writer. |
| `first_put` | vibe/browser_publication_recovery.py:121-141 (GET-null, first PUT) | First publication with no registration: the GET-null reply is held while the snapshot is withdrawn, before the first PUT. |
| `claim_presend` | vibe/browser_publication_recovery.py:121-124,171-172 (GET before a new Controller's claim) | Claim by a new Controller: the GET reply is held while the snapshot is withdrawn, before the claim POST. |
| `claim_reply` | vibe/browser_publication_recovery.py:75-85 (claim POST reply) | Claim by a new Controller: the POST reply is held while the snapshot is withdrawn. |
| `readback_landed` | vibe/browser_publication_recovery.py:121-160 (GET after a landed, lost reply) | A landed PUT whose reply was lost: the settling GET reply is held. |
| `readback_unsent` | vibe/browser_publication_recovery.py:121-170 (GET after a PUT that never landed) | A PUT lost before landing: the settling GET reply is held. |
| `frozen_high` | vibe/browser_publication_recovery.py:121-124,160-172 (frozen intent fenced by a high-water claim) | A frozen predecessor intent: the decisive GET reply is held while the snapshot is withdrawn, before the high-water bump and its claim. |
| `frozen_conflict` | vibe/browser_publication_recovery.py:121-124,160-161 (observation matching neither the acknowledgement nor the frozen intent) | A frozen predecessor intent: the decisive GET observes a foreign registration that lands after the snapshot is withdrawn. |
| `refusal_409` | vibe/browser_channel_identity.py:318-333,389-396 (late 409 CLEAR) | A definitive 409 for the PUT arrives after the snapshot was withdrawn. |
| `endpoint_presend` | vibe/browser_loopback.py:103-110; vibe/browser_channel_identity.py:382-386 | No side-effecting PUT or POST starts with a snapshot withdrawn before it was consumed. |
| `endpoint_liveness` | vibe/browser_loopback.py:96-121,161-167 | Withdrawal republishes the current snapshot; every exit lets _serve return. |
| `listener_close` | vibe/browser_loopback.py:32-39,132-142,161-167 | Every adopted listener closes exactly once; a retired one cuts its streams and admits nothing. |

## Not applicable

- install creates the link, so there is no installed link to revoke (3 cells).
- only install and authenticate hold an owner-observation ticket (19 cells).
- only install consumes a link assertion (21 cells).
- install produces the authority; revoke and take-back only reduce privilege; an upload keeps its age exemption until its return (4 cells).
- a grant change is judged where a consumer applies a result to a grant revision it read earlier (paused recovery, park, continuation); every other consumer reads and writes its grant in one writer, or checks it immediately before a synchronous delivery (39 cells).
- registration_lock (vibe/browser_channel_identity.py:265-271) serializes every receipt writer and Controller start, so none can commit inside a publication (25 cells).
- publication consumes no browser link or account-session facts (8 cells).
- publication consumes no owner observation (6 cells).
- publication holds no owner-observation ticket (6 cells).
- publication consumes no link assertion (6 cells).
- publication consumes no account authority (6 cells).
- publication consumes no hold (12 cells).
- the cached identity-only acknowledgement sends nothing; first_put, claim_presend, claim_reply and the frozen-intent columns reach the account (5 cells).
- an HTTPS-only Controller binds no local listener (1 cells).
- a close fault or a retirement racing stop occurs after publication has stopped (6 cells).

## Deliberately outside the matrix

- stream require_live, _watch_retirement and the handshake _respond: local transport gates that abort a transport and install no authority or durable result (vibe/ui_browser_account_channel.py).
- _events stream gate before each yielded frame: re-reads browser_account_channel_available only to end the stream (core/browser_channel_ipc.py:35,44,63).
- cancel, finish_turn, take_back_from_chat, chat_handovers: use the caller's decision and grant authority, not a connection's cached account authority (core/handlers/browser_channel.py:418-438,661-671,874-910).
- take_back(connection_id): ends an already owned in-memory hold; no durable or account-service result (core/handlers/browser_channel.py:316-322).
- status: read-only projection for the caller (core/handlers/browser_channel.py:687-704).
- wait_for_user notification after the park writer: sent synchronously from the writer's own payload with no intervening await (core/handlers/browser_channel.py:787-793), so a change after the park writer is a later event; wait_for_user covers a change before that writer.
- purely remote cloud sign-out with no local fact change: out of the immediate local guarantee by design; the next authority check and the existing age limits own it.
- key-version rollover: the Controller publishes only key_version 1 (vibe/browser_channel_identity.py:39); a new key needs a new pairing, covered by config_credentials_replaced and pairing_retired.
- binding rollover without re-pairing: a different registrar binding is refused as PAIRING_REQUIRED (vibe/browser_channel_identity.py:207,407-408); it can only arrive through re-pairing.
- in-place replacement of a link's credential or account-session evidence: no production writer does it for an account link: install always creates a new device and epoch (storage/browser_account_links.py:54-58) and nothing updates browser_account_links; the old link stays usable until a revocation, which link_revoked and owner_changed cover; the consumers' own same-epoch session comparisons (core/handlers/browser_account_channel.py:110-112) therefore guard a state no writer produces.
