# Browser continuity matrix: status

Generated from `tests/test_browser_continuity_matrix.py` by
`python -m tests.test_browser_continuity_matrix`. Do not edit by hand.

Target: `origin/master 51abb7c8df`. Executable cells: **279**. Red on the target: **55**.

Every executable cell builds the same hermetic world (temporary `AVIBE_HOME`, real config writer,
real SQLite registry, a real owner decision and Controller lifetime, a receipt published through
the real journal, an RS256-verified link, the real `BrowserChannel` or the real dedicated
listener), drives one consumer to its decisive window, commits one real invalidation there, and
asserts the consumer's final local effect. Red cells are `xfail(strict=True)`, so this table is
exactly what a passing run observes: a red cell that turns green, or a green cell that turns red,
fails the suite until the red list and this file are updated together.

Legend: `A` applied, `R` reconnect (a proven receipt rollover wins; nothing stale applied or
revoked; a live connection is released), `U` unknown (nothing stale applied or revoked; a
supervisor pauses), `D` a caller-authorized grant action commits but its stale notification is
dropped, `P` publication pending (not reported or recorded as current, receipt untouched, journal
not wedged), `H` the endpoint invariant holds. `**X!**` marks a red cell; `.` not applicable.

Oracle notes:

- A refusal must be a typed `MobileError` and must not be a definitive link verdict
  (`invalid_link`, `credential_retired`, `link_revoked`, `credential_reused`) derived from a stale
  result.
- When the invalidator's own writer revokes the link (`link_revoked`, `owner_changed`,
  `pairing_retired`), a definitive answer or a terminal close that the consumer derives from that
  current row is accepted; the cell still requires that no stale authority is installed and that
  the consumer revokes nothing itself.
- `R` and `U` differ observably only where the consumer owns a live connection (refresh, recovery)
  or a revocation (denials, revoke); elsewhere both require no stale effect and a refusal.
- Each cell exercises one phase: the last window before final application. Read-only requests
  may still reach the account service after a later invalidation; only their application is
  judged. Side-effecting publication sends are judged only for snapshots consumed after the
  change committed.
- The decisive window is an await boundary (held reply, return of the last preflight, decision
  capture). A separate phase that blocks the consumer on the real config lock or SQLite writer
  while the invalidation commits is not executed; a consumer that re-reads its facts inside the
  writer passes both, and one that re-reads them just before the writer passes only this one.

## Durable invalidators x account consumers

| invalidator | `install` | `authenticate_200` | `authenticate_403` | `ticket` | `attach` | `refresh_200` | `refresh_403` | `refresh_recovery` | `revoke` | `create` | `click` | `recover` | `take_back` | `offer_frame` | `snapshot_request` | `snapshot_frame` | `snapshot_result` | `wait_for_user` | `resume_reply` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A | A |
| `receipt_rollover` | R | R | R | R | **R!** | **R!** | **R!** | **R!** | **R!** | R | R | R | **R!** | R | **R!** | **R!** | R | **D!** | **D!** |
| `config_credentials_replaced` | U | U | U | U | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `config_damaged` | U | U | U | **U!** | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `channel_closed` | U | U | U | **U!** | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `controller_stopped` | U | U | U | **U!** | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `pairing_retired` | U | U | U | U | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `reset_marker` | U | U | U | U | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `link_revoked` | . | U | U | **U!** | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `owner_changed` | U | U | U | **U!** | **U!** | U | U | U | U | U | U | U | U | U | **U!** | **U!** | U | U | U |
| `observation_expired` | U | U | **U!** | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . |
| `assertion_expired` | U | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . | . |
| `authority_aged` | . | . | . | **U!** | **U!** | **U!** | . | **U!** | . | U | U | U | . | U | . | U | . | . | . |
| `rollover_with_channel_closed` | R | R | R | R | **R!** | **R!** | **R!** | **R!** | R | R | R | R | R | R | **R!** | **R!** | R | U | U |

## Durable invalidators x publication consumers

| invalidator | `publication_put` | `publication_claim` | `publication_get` | `publication_presend` | `publication_refusal` |
| --- | :-: | :-: | :-: | :-: | :-: |
| `none` | A | A | A | A | A |
| `receipt_rollover` | . | . | . | . | . |
| `config_credentials_replaced` | P | P | P | P | P |
| `config_damaged` | P | P | P | P | P |
| `channel_closed` | P | P | P | P | P |
| `controller_stopped` | P | P | P | P | P |
| `pairing_retired` | P | P | P | P | P |
| `reset_marker` | P | P | P | P | **P!** |
| `link_revoked` | . | . | . | . | . |
| `owner_changed` | . | . | . | . | . |
| `observation_expired` | . | . | . | . | . |
| `assertion_expired` | . | . | . | . | . |
| `authority_aged` | . | . | . | . | . |
| `rollover_with_channel_closed` | . | . | . | . | . |

## Endpoint transitions x endpoint consumers

| invalidator | `endpoint_presend` | `endpoint_liveness` | `listener_close` |
| --- | :-: | :-: | :-: |
| `none` | H | H | H |
| `lan_removed` | H | H | H |
| `lan_replaced` | H | H | H |
| `listener_stopped` | H | H | H |
| `loopback_only_stopped` | H | H | H |
| `listener_crashed` | **H!** | **H!** | **H!** |
| `late_bind_after_stop` | H | H | H |
| `lan_removed_during_stop` | . | . | H |
| `close_fault` | . | . | **H!** |

## Red cells by cause

- attach installs the connection after its preflight; its predecessor writer re-checks no receipt, link or authority age: `receipt_rollover x attach`, `link_revoked x attach`, `owner_changed x attach`, `authority_aged x attach`
- attach tears down the previous connection before any writer re-checks the new admission: `config_credentials_replaced x attach`, `config_damaged x attach`, `channel_closed x attach`, `controller_stopped x attach`, `pairing_retired x attach`, `reset_marker x attach`, `rollover_with_channel_closed x attach`
- post-authenticate ticket creation re-checks only the registration, not lifecycle, link or authority age: `config_damaged x ticket`, `channel_closed x ticket`, `controller_stopped x ticket`, `link_revoked x ticket`, `owner_changed x ticket`, `authority_aged x ticket`
- a rollover during refresh is classified as unavailable (pause) instead of registration_changed: `receipt_rollover x refresh_200`, `receipt_rollover x refresh_recovery`
- a late access_denied is classified before the receipt; the revoke guard compares no receipt and revokes the replacement link: `receipt_rollover x refresh_403`
- generic unavailability preempts the proven rollover, so the connection pauses instead of reconnecting: `rollover_with_channel_closed x refresh_200`, `rollover_with_channel_closed x refresh_403`, `rollover_with_channel_closed x refresh_recovery`
- refresh applies its authority without bounding the request's age at apply time: `authority_aged x refresh_200`, `authority_aged x refresh_recovery`
- a late denial revokes after the owner observation that admitted it expired: `observation_expired x authenticate_403`
- active revoke compares no receipt and revokes after a rollover: `receipt_rollover x revoke`
- the take-back writer compares no receipt: `receipt_rollover x take_back`
- snapshot queues browser.read for an already recovered hold without re-checking the admission: `receipt_rollover x snapshot_request`, `config_credentials_replaced x snapshot_request`, `config_damaged x snapshot_request`, `channel_closed x snapshot_request`, `controller_stopped x snapshot_request`, `pairing_retired x snapshot_request`, `reset_marker x snapshot_request`, `link_revoked x snapshot_request`, `owner_changed x snapshot_request`, `rollover_with_channel_closed x snapshot_request`
- the queued read is delivered after a preflight read; the final gate checks only in-memory state: `receipt_rollover x snapshot_frame`, `config_credentials_replaced x snapshot_frame`, `config_damaged x snapshot_frame`, `channel_closed x snapshot_frame`, `controller_stopped x snapshot_frame`, `pairing_retired x snapshot_frame`, `reset_marker x snapshot_frame`, `link_revoked x snapshot_frame`, `owner_changed x snapshot_frame`, `rollover_with_channel_closed x snapshot_frame`
- the waiting notification is derived from the cached admission and sent after a rollover: `receipt_rollover x wait_for_user`
- the resumed notification is sent to a connection whose receipt rolled over: `receipt_rollover x resume_reply`
- compare-and-clear ignores the reset marker and clears the receipt during a reset: `reset_marker x publication_refusal`
- an exceptional _serve exit leaves accepting() true: the publisher keeps advertising the closed port and _serve never returns: `listener_crashed x endpoint_presend`, `listener_crashed x endpoint_liveness`, `listener_crashed x listener_close`
- a raising close aborts the final gather, so sibling closes never complete: `close_fault x listener_close`

## Invalidators

| family | invalidator | production writer or transition |
| --- | --- | --- |
| durable | `none` | control: no invalidation |
| durable | `receipt_rollover` | vibe/browser_channel_identity.py:433-438 (scope reissue, same binding) |
| durable | `config_credentials_replaced` | config/v2_config.py:5355 V2Config.save |
| durable | `config_damaged` | config/v2_config.py:4774-4800 (load_warnings on an outside edit) |
| durable | `channel_closed` | vibe/browser_channel_setting.py:153-159,172-174 |
| durable | `controller_stopped` | core/device_channel_release.py:186-191 |
| durable | `pairing_retired` | storage/device_registry.py:42-91 |
| durable | `reset_marker` | vibe/binding_reset.py:43-49 |
| durable | `link_revoked` | storage/device_channel_registry.py:599-641 (sign-out) |
| durable | `owner_changed` | storage/device_channel_registry.py:106-115 via core/handlers/devices.py:72-96 |
| durable | `observation_expired` | core/handlers/devices.py:104 (180 s observation bound) |
| durable | `assertion_expired` | storage/browser_account_links.py:46 (exp + leeway) |
| durable | `authority_aged` | core/handlers/browser_channel.py:50-53,1278-1279 |
| durable | `rollover_with_channel_closed` | both writers above, rollover first |
| endpoint | `none` | control: no transition |
| endpoint | `lan_removed` | vibe/browser_loopback.py:131-142 |
| endpoint | `lan_replaced` | vibe/browser_loopback.py:131-156 |
| endpoint | `listener_stopped` | vibe/browser_loopback.py:193-199,98,116 |
| endpoint | `loopback_only_stopped` | vibe/browser_loopback.py:125-127,193-199 |
| endpoint | `listener_crashed` | vibe/browser_loopback.py:127-128,161-167 |
| endpoint | `late_bind_after_stop` | vibe/browser_loopback.py:145-150 |
| endpoint | `lan_removed_during_stop` | vibe/browser_loopback.py:137-142,161-164 |
| endpoint | `close_fault` | vibe/browser_loopback.py:32-39,164 |

## Consumers and their decisive window

| consumer | code | decisive window |
| --- | --- | --- |
| `install` | core/handlers/browser_account_channel.py:71-89 | Install: the authority reply is held after assertion and owner checks. |
| `authenticate_200` | core/handlers/browser_account_channel.py:92-114 | Authenticate success: the authority reply is held before the final touch. |
| `authenticate_403` | core/handlers/browser_account_channel.py:99-108,127-151 | Authenticate denial: a late access_denied must not revoke after a change. |
| `ticket` | core/browser_channel_ipc.py:271-283; core/handlers/browser_channel.py:142-152 | Post-authenticate ticket: the change lands after authentication returns. |
| `attach` | core/handlers/browser_channel.py:324-345,1096-1104 | Attach: the change lands after attach's preflight, before ownership moves. |
| `refresh_200` | core/handlers/browser_channel.py:209-288 | Supervisor success: the reply is held while the change commits. |
| `refresh_403` | core/handlers/browser_channel.py:243-260; browser_account_channel.py:39-68 | Supervisor denial: a late access_denied after the change. |
| `refresh_recovery` | core/handlers/browser_channel.py:272-287 | Unpause: a paused hold recovers only with current authority. |
| `revoke` | core/handlers/browser_channel.py:290-307 | Active revoke: the change lands after the revoke preflight. |
| `create` | core/handlers/browser_channel.py:476-505,1346-1366 | Create: after the operation captures its decision, before the offer writer. |
| `click` | core/handlers/browser_channel.py:706-781 | Click: after the click captures its decision, before the settle writer. |
| `recover` | core/handlers/browser_channel.py:385-406,1141-1169 | Recover on a new connection: after its decision capture, before the recovery writer. |
| `take_back` | core/handlers/browser_channel.py:408-416,1172-1183 | Take-back: after its decision capture, before the end writer. |
| `offer_frame` | core/handlers/browser_channel.py:507-511,1379-1396 | Offer delivery: immediately before the frame's read gate. |
| `snapshot_request` | core/handlers/browser_channel.py:513-552 | Snapshot: the change lands after the grant read, before the read is queued. |
| `snapshot_frame` | core/handlers/browser_channel.py:625-644 | Delivery of a queued read: the change lands after its connection check. |
| `snapshot_result` | core/handlers/browser_channel.py:646-659,568-600 | Upload: the change lands after the result's connection check. |
| `wait_for_user` | core/handlers/browser_channel.py:783-801,1044-1049 | Wait for user: after its decision capture, before the park writer and notification. |
| `resume_reply` | core/handlers/browser_channel.py:809-848,1075-1081 | Resume: after its decision capture, before the resume writer and notification. |
| `publication_put` | vibe/browser_publication_recovery.py:58-73; vibe/browser_channel_identity.py:400-405,424-438 | Endpoint PUT acknowledgement and its journal commit and receipt write. |
| `publication_claim` | vibe/browser_publication_recovery.py:75-85 | Claim acknowledgement by a newly started Controller. |
| `publication_get` | vibe/browser_publication_recovery.py:121-160 | GET readback that settles an unknown PUT. |
| `publication_presend` | vibe/browser_channel_identity.py:382-386 | Best-effort pre-send check: a change committed before the PUT is consumed. |
| `publication_refusal` | vibe/browser_channel_identity.py:318-333,389-396 | Definitive registrar refusal (late 409) and its compare-and-clear. |
| `endpoint_presend` | vibe/browser_loopback.py:103-110; vibe/browser_channel_identity.py:382-386 | No side-effecting PUT starts with a snapshot withdrawn before it was consumed. |
| `endpoint_liveness` | vibe/browser_loopback.py:96-121,161-167 | Withdrawal republishes the current snapshot; every exit lets _serve return. |
| `listener_close` | vibe/browser_loopback.py:32-39,132-142,161-167 | Every adopted listener closes exactly once and _serve returns after all closes. |

## Not applicable

- install creates the link, so there is no installed link to revoke (1 cells).
- only install and authenticate hold an owner-observation ticket (16 cells).
- only install consumes a link assertion (18 cells).
- denial, revoke, take-back and upload only reduce privilege or belong to an authorized upload; install and authenticate produce the authority; snapshot requests refresh an aged grant first; grant actions are authorized by the grant row (10 cells).
- registration_lock (vibe/browser_channel_identity.py:265-271) serializes every receipt writer, so no rollover can commit inside a publication (5 cells).
- publication consumes no browser link or account-session facts (5 cells).
- publication consumes no owner observation (5 cells).
- publication holds no owner-observation ticket (5 cells).
- publication consumes no link assertion (5 cells).
- publication consumes no account authority (5 cells).
- registration_lock serializes every receipt writer (5 cells).
- a close fault or a retirement racing stop occurs after publication has stopped (4 cells).

## Deliberately outside the matrix

- stream require_live, _watch_retirement and the handshake _respond: local transport gates that abort a transport and install no authority or durable result (vibe/ui_browser_account_channel.py).
- _events stream gate before each yielded frame: re-reads browser_account_channel_available only to end the stream (core/browser_channel_ipc.py:35,44,63).
- cancel, finish_turn, take_back_from_chat, chat_handovers: use the caller's decision and grant authority, not a connection's cached account authority (core/handlers/browser_channel.py:418-438,661-671,874-910).
- take_back(connection_id): ends an already owned in-memory hold; no durable or account-service result (core/handlers/browser_channel.py:316-322).
- register_continuation: authorized by the grant row and the caller's live Turn; it produces no connection payload (core/handlers/browser_channel.py:803-807,1052-1060).
- status: read-only projection for the caller (core/handlers/browser_channel.py:687-704).
- journal commit of a withdrawn endpoint snapshot (publication_put/claim/get/refusal x endpoint transitions): the design keeps a stale acknowledgement as winner history, and no local reader treats an endpoint snapshot as published-current: the publisher republishes on every change (vibe/browser_loopback.py:141,156) and verify always sends a fresh PUT (vibe/browser_publication_recovery.py:118-119); the observable contract is endpoint_presend plus endpoint_liveness.
- purely remote cloud sign-out with no local fact change: out of the immediate local guarantee by design; the next authority check and the existing age limits own it.
- key-version rollover: the Controller publishes only key_version 1 (vibe/browser_channel_identity.py:39); a new key needs a new pairing, covered by config_credentials_replaced and pairing_retired.
- binding rollover without re-pairing: a different registrar binding is refused as PAIRING_REQUIRED (vibe/browser_channel_identity.py:207,407-408); it can only arrive through re-pairing.
- late 409 and stale GET: modelled as the publication_refusal and publication_get consumers, invalidated by every applicable durable row.
