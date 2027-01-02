# Health sources on a personal Avibe

An instance can have several phone accounts. A link subject identifies the person;
the observed instance owner is independent and remains the only handover authority.
The prior shared publication could silently replace another person's grant and the
day reducer could pick a different phone for each day of one person's series.

## Contract

* Keep the owner's source and enrollment keys. Give each other account a separate
  publication and private enrollment scope in the same sealed store. Check the
  applied receipts for existing enrollments, including ended ones. Split an old
  publication without spending consent, reviving credentials or rewriting days.
  Never require Health migration for startup, update, pairing or other service.
* Scope replacement, replay, uploads, refresh and withdrawal by person. Filter
  **before** ranking. A member or owner can explicitly select another person;
  a viewer cannot read, but retains the right to stop or clear their own data.
  Local commands act for the owner. Every member and the owner connect their own, by command or on the
  iPhone; a viewer does not.
  The App clears a non-owner's data at `POST /api/devices/self/health-clear` alone:
  a version that still deletes everybody's days refuses it (403).
* Keep disconnect distinct from clear. Record a durable personal decision before
  private cleanup, scoped to the selected store. Follow a person's proven series
  through a rebind by the same owner. A damaged receipt cannot authorize a
  member's erase or veto another clear. Keep owed cancellation callbacks for
  the queue collector. Recovery cannot consume a new enrollment. Only
  full-store reset, unbind and transfer operate on everybody.
* Rollback: verify the released reader sees the owner's connection and days but
  no member days after partitioning. An older writer still has its old whole-store
  stop and clear semantics. No schema epoch change.

## Checks

Use real isolated consent, publication, upload and read paths. Compare two accounts'
rows across replacement, stop and clear, including an interrupted clear and retry.
Exercise previously shared state, cached reads, ambiguous names, viewer refusal,
self-only refresh and same/different/uncertain owner handover. Existing single-source
checks cannot detect cross-person displacement, a stale cache endorsing the wrong
producer, or a retry widening its deletion to a sibling or successor.

The ordered member-access decision and its seven-day retention rule stand in
`storage/device_health_access.py`.

Health is available only on personal Avibes, where changing owners requires a new
binding; before allowing an in-place transfer, add recovery for a transfer first
observed outside a Health sweep, since a later observation cannot settle it.
