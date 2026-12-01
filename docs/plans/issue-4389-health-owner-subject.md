# Health owner identity and diagnostics (#4389)

An owner changing their email must retain their Health connection and data. An
account acquiring the same email must not inherit that connection. Health now
uses the exact `access.owner.user_id` from the live paired Cloud permissions
response; email stays as provenance. Instance kind and sharing eligibility,
metrics, retention, consent expansion and upload contracts remain unchanged.

## Identity and migration

The private store advances to schema 2 and adds nullable `owner_subject` to
devices, pairings and requests. Released schema-1 binaries refuse the database
at their existing version check. There is no downgrade migration. Upgrade all
runtime writers together; an old binary must not be used with the upgraded store.

A legacy enrollment is promoted only by a trusted registry link for its exact
Health device and current pairing binding. The link must have the live owner
subject, an attributed device, a link timestamp and no pending cleanup. Related
requests inherit that device proof; pending initial requests and pairing codes
can instead use their exact registry code proof. Matching email is never proof.
All live records must be proven before any promotion or automatic retirement;
changes to all three tables share one transaction. Unknown, mismatched or
unlinked evidence pauses access and retains data. Recovery requires the user's
agreement to delete retained data, followed by instance-side revoke and connect;
no automatic data replacement is offered.

Network I/O holds no local locks. The observed active device, current config
pairing epoch and device binding are checked after the reply. Lock order is
config, registry, private store. The existing binding-reset operation explicitly
revokes private Health state when switching paired installations. Subjects are
interpreted within that paired issuer/instance boundary.

Migration selects active legacy devices, nonterminal legacy requests and
unexpired legacy pairing codes through private-schema indexes. Registry proof
is fetched by exact device or code key while retaining the same lock order;
there is no binding-wide history read. An active device's related requests and
pairings are promoted once using indexed provenance keys. Unrelated terminal
requests and revoked devices remain provenance only. Repeated owner checks do
not revisit this history. Retirement deletes only still-valid foreign pairing
codes; expired codes remain ordinary retention-cleanup work.

Once subject-bound, a verified different subject retains the existing automatic
revocation/purge behavior. A missing subject, cached answer or unavailable Cloud
never becomes an ownership change. Explicit revoke and device sign-out keep their
existing purpose; a deferred host sign-out may use its exact saved registry link
to verify a legacy enrollment against the live subject.

## Compatibility

| Instance | Cloud | Behavior |
| --- | --- | --- |
| Released | Released | Existing email gate and retirement behavior |
| Released | New | Additive user_id is accepted and ignored by the released Health gate; nullable email limitations remain |
| New | Released | Email compatibility only while no stored subject exists; no production email backfill |
| New | New | Subject identity; proven legacy migration; pause/preserve when continuity is unknown |

A missing field after any stored subject reports `cloud_owner_subject_unsupported`;
there is no downgrade to email. Explicit malformed/null subjects report
`owner_record_missing`. The general permissions parser remains additive; the
Health boundary validates the exact nonblank subject before using it.

## Consumers and diagnostics

All Health owner comparisons move together: request selection, pairing, bearer
authentication, consent manifests, notification targets, browser request cards,
binding tickets, Devices projection/revocation, read-audit projection and deferred
sign-out. General Devices notification/scheduling access rules stay unchanged.
Devices presentation verifies/migrates continuity without automatic retirement.
Local-host Health attribution and revoke use the proven subject too; notification
and schedule permissions retain their existing email rule. A deferred sign-out
keeps its scheduled retry when a subject-bound store receives an older Cloud
answer without a subject. Expired requests are settled before migration so an
unswept legacy request cannot require continuity proof after its lifetime.

Legacy enrollments made without a registry link cannot be promoted automatically,
including enrollments approved from an unattributed local browser. They remain
paused and preserved until the user agrees to instance-side revoke and connect.
No production enrollment inventory or backfill is part of this change.

`health status` performs a store-free live-owner preflight. If unavailable it
returns `read_allowed: false`, `sync_state: unknown`, and a localized diagnostic,
without device identity, metric freshness or values. After preflight, the ordinary
observed-device check runs before returning verified sync metadata. This incurs a
second live check on status to preserve the concurrent-enrollment fence without
opening the private database for basic unavailable diagnostics. It does not need
an earlier health read. Read, connect, refresh and upload remain fail-closed.

The stable machine code is `instance_eligibility_unavailable`. Four reason keys
separate Cloud availability, old Cloud, missing/malformed owner and unproven legacy
continuity. English/Chinese messages state pause/preserve behavior and a specific
next action. CLI errors and status diagnostics always render the English catalog
entry, independent of UI language; HTTP errors keep UI localization. CLI
`legacy_owner_unproven` diagnostics expose `next_action: "revoke_then_connect"`.
The Skill requires explicit agreement to clear retained data before running
`vibe mobile health revoke` followed by `vibe mobile health connect`. The new
connection backfills the last 30 days still available from HealthKit.

Known iOS limitation: its disconnect clears local credentials even when the
server DELETE fails. Unproven ownership still blocks that DELETE, so iPhone-only
disconnect does not replace the instance-side recovery. This change does not
relax device revocation authority or modify iOS cleanup behavior.

## Bounded proof for local reads (#4510)

On a personal instance, plain `health status` and `health read` may use the
paired service's most recent successful live check. Only the controller's
eligibility sweep can issue proof, normally once per minute. Concurrent
schedule misses may ask it to run once: the controller shares one in-flight
GET, including an unsuccessful one. Plain Health misses retain their live
fallback and do not trigger or join the schedule refresher. Age is measured from **before** the GET, on a suspend-inclusive
clock of the same boot: `0 <= age < 180 seconds`. This allows one missed sweep
plus jitter. An outage never extends that window. `read --refresh`, upload,
connect and all other live checks stay live; explicit revoke still works offline.

The private Health directory holds one owner-only, value-free record. The CLI
checks the issuing process's start token **and** ownership of the instance's
service lock: a restart, rollback, reboot or unverifiable generation is a miss.
Old versions ignore the record. As for the private schema, switch all runtime
writers together; a mix of independently installed verifiers is not supported.
The new service must sweep before the new reader can use proof again. This
uses existing local process identity and locks. Internal IPC transports only
the schedule refresh hint, not an attestation, identities or private data.

For schedule consumers, `prepare_schedule_proof()` runs outside locks **after**
local caller/link preflight. Its boolean result is not authorization. At actual
release, `validate_schedule_proof_locked(config, registry_conn, health_conn=...)`
returns the instance/binding/pairing epoch, observed Cloud owner subject and age,
or a miss. That subject does not identify the command caller, witness account or
target account. It uses the caller's transactions, reloads current config inside the
config fence and never queries Cloud. The caller holds config,
main registry and, when relying on a legacy Health enrollment, its private
writer transaction. Each caller checks its own exact target, current credential,
stored operation, policy and ACL, again at poll wake or push handoff. The proof
never authorizes a Health mutation or link issue, redemption or rotation.

With the channel release switch off, only the existing Health enrollment can
witness a proof. When the [instance pool](device-channel.md#pool-implementation-scope) is enabled, a schedule-only phone needs no Health consent:
the service reserves one usable link of this instance, binding and pairing,
freezes its account, device and management epoch, and rechecks that exact link
after the live GET and at release. No witness substitution on a read. Keep separate fields for the observed Cloud owner and the exact witness account/device/management epoch. A member witness does not become the owner. Before publishing a new proof, reconcile the independently observed owner with the prior transfer fence; never carry an old-pool witness through a transfer merely because it is also a member of the new instance. Only a new refresh can choose a different witness.
A witness sign-out is a proof miss, not a transfer or revocation of any other
target. Rotation can retain the management epoch but not the old bearer.
The same slot can carry a Health endorsement only after live reconciliation of
the producing enrollment and its channel grant ID, revision and link epoch.
A link-only GET does not open Health SQLite or create, renew or move that endorsement. The
180-second deadline bounds admission, not the lifetime of a disclosed title
or an effect already delivered to a phone.

**Channel proof readers and writers.**

- `reserve` reads the pool's last committed Cloud owner and pairing, takes an ordered observation ticket and selects the exact witness under the registry writer. Only a
  well-formed, fresh slot for the same service generation, instance scope,
  observed Cloud owner and exact witness account/device/epoch can carry its
  original verification time. `publish_base` commits the GET's ordered observation even if a veto prevents publication. A contrary answer fences the old pool. Publication then requires that observation, slot and witness to remain current; `endorse` compares the published base
  and checks the producing grant and private enrollment. Neither can undo a
  recorded veto. Contrary observations and device invalidations re-read the
  slot under the writer; their preliminary reads cannot authorize anything.
- For schedule release, call the accessor **before any other SELECT** in a
  fresh physical registry transaction under the config lock (`BEGIN` for a
  read, `BEGIN IMMEDIATE` for a write). It compares the same slot across the
  witness lookup that pins the snapshot, then checks age. At final admission,
  check both bounds on witness activity against the same wall-clock sample.
  Indeterminate activity or epoch is a proof miss, not revocation. A later veto affects
  later admissions. A failed lookup is a miss, not a new registry transaction.
- Health's initial slot read is only a hint. Both staging and final external
  admission compare the same attempt across the registry pin. The private
  transaction checks enrollment, grant and age, and still owns the final
  data-version check and success audit for a read; see the ordering below.
- `ready`, local preflight and the IPC reply are hints, not release points.
  A caller joining a live GET consumes that flight's explicit outcome, never
  a younger-looking slot left over from before the GET. A Health-led GET can
  serve schedule waiters. A link-led GET lacks a pre-dispatch Health candidate:
  all waiting Health callers share one subsequent Health sweep, even if the
  first GET failed. Later schedule joiners on that sweep share its outcome.
  A distinct caller may still use the original window only if no veto or transfer fence was recorded and the exact witness remains usable.

**Hard local fences.** Match the current paired instance, epoch and binding under
the config lock. A sealed or damaged reset, pending pairing, current rejection
or unreadable evidence is a miss. The rejection marker is written by
`binding_health._set` and also removed by `clear_after_publication`; a malformed
marker is not evidence of a clean pairing. `device_registry.retire_binding`
commits a registry tombstone *before* replacement config can be published. A
tombstone blocks even when the old config and private enrollment are unchanged.

The witness binds the exact enrollment, grant, immutable subject, history owner
and absence of unresolved live legacy candidates. It also binds the Health
association (binding, subject, logical device, link time) or its absence.
`device_functions.promote`, via `describe_in_transaction` or `attach_push`, can
move the association for one SID or an entire device. A full disconnect or
deferred owner check records a per-enrollment generation in the same registry
transaction; completion or expiry cannot revive an old proof. Code-only cleanup
and unrelated devices do not change that generation. None of these misses
purges history. The live verifier owns transfer retirement and legacy migration.

**When a plain read is admitted.** A malformed or stale hint cannot open the
private store. Check config and a read-only registry snapshot, then drop both
before private open, cleanup, calendar lookup, history collection or reduction.
Stage every device-derived input, including the relative window, in one private
snapshot. After releasing that transaction, validate the same proof attempt
across the first SELECT of a new registry snapshot under the config lock. This
SELECT is the external admission point. Release both external locks *before*
acquiring the final writer on the same private connection. With no intervening
self-write, its `data_version` must match the staged snapshot; recheck the
producing enrollment, grant, private eligibility and strict age. Only then
commit the read audit and return. Status uses the same checks without a read
audit. When only the private version changes (for example, a phone polls),
discard all staged inputs and retry from scratch with the same proof and
enrollment, up to three total attempts. Recheck external admission before
restaging and again before release. An authority or age failure, a staging
error, or three overtaken snapshots takes the live path once. No speculative
error detail or success audit escapes. Live history keeps its own retry limit.
A registry revoke committed before admission blocks the read; one after may
commit before the private audit or return. This is not atomic across databases,
and does not change the validation rule for schedule mutations or push.

**Best-effort early invalidation.** Every live permissions GET honors its own
answer. A contrary or malformed answer attempts an immediate, non-waiting
veto; inability to record it never changes the permissions result. A recorded
veto defeats older sweep reservations. Only a complete, fresh prior proof for
the same witness can carry its original time across a sweep. A reservation
without that evidence cannot authorize until successful live publication.
A crash, busy writer or failed file
replacement can lose a veto, not extend the original deadline. Sealing a reset
writes the real marker first, then tries this same optional veto. A completed
denial or withdrawal with no hard transition may leave the original window
(including a GET already in flight); no previous reset generation is retained.
On any miss,
the ordinary live path (including redacted status preflight, verified transfer
retirement and `legacy_owner_unproven` preservation) is unchanged.

The accepted exposure is time, not volume: an unobserved transfer or a lost
veto can leave metadata and retained Health values readable for less
than three minutes. Queries can cover earlier phones and span all retained
history. This grants no sync, refresh or remote access. Same-user arbitrary
shell code can already read/change private SQLite and can also forge this
metadata; neither the service lock nor the proof authenticates a human caller.

## Validation

`tests/test_mobile_health_owner_subject.py` covers email changes/null email,
same-email subject transfer, transaction rollback/reopening, all three owner
tables, linked/pending/absent/mismatched/cleanup proofs, schema downgrade refusal,
concurrent enrollment, stale connect scope, unavailable and confirmed status,
localized CLI/HTTP errors, notifications, ticket redemption, Devices and read
audits, and deferred sign-out. Its end-to-end synthetic case runs the real CLI,
browser approval, phone pair/upload and Devices projection with null Cloud email,
then changes email and transfers subject. No real Health data is used.

The compatibility matrix executes the frozen released owner gate from
`febd71b7c8` and the new gate. The unchanged released projection parser accepts the
additive subject with null email. The separate schema-fence test confirms an old
version cannot reopen an upgraded store; the matrix does not claim binary rollback.
Existing Health, Devices, permissions and binding-reset suites cover surrounding
behavior. Initial synthetic tests failed before implementation; targeted failures
also preceded the ticket, notification, deferred-cleanup and stale-connect fixes.
The query-cost regression compares 0 and 3,000 historical records, counts SQLite
VM instructions during the actual owner check, and asserts indexed SEARCH plans
without history scans or temporary sort trees. It also checks exact registry
proof lookup and zero registry lookups once migration has completed.
