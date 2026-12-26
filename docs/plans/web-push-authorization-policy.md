# Web Push notification authorization policy split

Issue: #1434 (related auth-policy issue: #1433).

## Last-resort workspace notices

The reserved Notifications Session has no initiating person prompt. For replayed
backend failures explicitly routed there by the independent or definition owner
path, use only the issuer's live instance Owner and a matching current scoped
Owner grant and linked device. Make one issuer request outside the delivery
lock and recheck local authority under it for each endpoint. Unbound installs
keep local delivery for every workspace failure, marked or not. Missing authority or a
missing subscription leaves the durable card alone, never a broader audience.
Ordinary Session routing and existing push preferences and timing stay intact.

Validate at the delayed sender: unread-row tests alone cannot catch silent
recipient loss, delivery to an unrelated or stale principal, or an account or
binding change between lookup and send. Cover those cases plus the unmarked
ladder, read, mute, local, and ordinary Session controls.

## Background

On iOS PWA, a Web Push test notification arrives while normal agent-result
notifications are silently missing. The test endpoint (`POST /api/web-push/test`)
resolves the current subscription and calls the provider directly. The normal
inbox delivery path instead re-validated the persisted prompt authorization
snapshot (`_web_push_authorization_contexts` message metadata) and discarded the
recipient when either:

- `session_needs_authorization_refresh(...)` was true — the 12-hour
  Organization-style interactive refresh cutoff introduced with commit
  `9177928` ("fix(auth): expire persisted push claims"); or
- `session_authorization_is_current(...)` could not accept the stored revision —
  which also treated a stale/missing device watermark (control-plane outage)
  as if it were confirmed revocation.

Normal reachability therefore depended on recent interactive Web use, and the
skip was only logged at debug level.

## Goal

- Normal delivery does not depend on the 12-hour interactive refresh cutoff.
  On a Personal instance, only the owner (both instance role and access source
  `owner`) keeps durable delivery without consulting the revision watermark.
- Everyone else on a Personal instance, including an owner role granted by
  another source, uses the same signed-revision check as every Organization
  recipient. An unavailable watermark is not a confirmed revocation.
- Test/status surface reports the same structured authorization state so a
  successful test send can be explained against the normal-only gates.

## Solution

- `vibe/remote_access.py`: new public `session_authorization_revision_state()`
  returns the tri-state classification `not_configured` / `unsigned` /
  `unavailable` / `current` / `mismatch`; `session_authorization_is_current()`
  delegates to it (same truth table as before).
- `core/web_push_notifications.py`:
  - Policy selection per persisted record: paired `instance_kind` selects the
    policy; unknown (legacy) kinds fall back to the record's claim shape
    (organization-group claims → Organization, else Personal).
  - After binding and role checks, only a Personal owner snapshot authorizes
    on its own. Ordinary delivery cannot verify a transfer offline, so a
    snapshot captured before a transfer still identifies the former owner.
  - For Personal guests and Organization recipients, `mismatch` → `revoked`,
    `unsigned` → `authorization_refresh_required`. An unavailable watermark
    (missing or over 60 seconds old) gets one bounded sync retry per normal
    inbox delivery, then `revision_unavailable` if still unavailable. Badge
    reconciliation, Live Activities and diagnostics check without syncing.
    Diagnostics retain the instance policy and include `revision_state` for
    Personal guests too.
  - The revision is instance-wide. A change stops delivery for all affected
    snapshots, even for guests who still have access. Subscriptions stay
    enabled; a new prompt with the current revision can notify again. Skipped
    replies are not queued for replay.
  - Structured dispositions (`sent`, `no_owner`,
    `authorization_refresh_required`, `revision_unavailable`, `revoked`,
    `no_subscription`, `provider_failure`, `suppressed_read`) recorded in a
    bounded ring persisted to `state_meta`
    (`web_push.recent_delivery_dispositions`) so entries written by the
    controller-process delivery worker are visible to the UI-process
    test/status surface, and surfaced through
    `recent_delivery_dispositions()` / `evaluate_delivery_authorization_for_context()`.
  - Authorization skips now log at warning/info instead of debug.
  - Review round 1 hardening (Codex findings): a revision-signed Organization
    snapshot with missing/unreadable config is `revision_unavailable`, never
    authorized (the snapshot proves the instance was revision-synced when it
    was minted); the single bounded watermark retry is shared across all
    merged owners of one delivery; local owners are labeled with the `local`
    policy instead of a bogus remote refresh disposition; the disposition
    ring is persisted to `state_meta` so UI-process diagnostics see
    controller-process deliveries.
  - Review round 2 hardening (Codex findings): a persisted snapshot minted by
    a different (pre-re-pairing) instance is rejected as `revoked` before
    either policy applies; the bounded watermark retry waits for an in-flight
    poller sync instead of discarding `authorization_revision_sync_in_progress`;
    the durable disposition write is serialized inside the writer lock;
    provider outcomes are recorded per owner in merged deliveries; scoped
    disposition reads redact other merged owners.
  - Review round 3 hardening (Codex findings): the disposition deque hydrates
    from the persisted ring so a delivery-process restart appends instead of
    truncating history; authorized owners without an enabled endpoint are
    labeled `no_subscription` in merged deliveries; read-suppressed attempts
    resolve and attribute their owners so the scoped surface can explain the
    suppression.
  - Review round 4 hardening (Codex findings): Organization records require a
    signed revision even when revision sync is not currently configured; a
    config read failure (distinct from a genuinely unpaired install) fails
    closed for all remote records with a `config_unavailable` disposition;
    the unread state is rechecked after the potentially blocking
    authorization resolution; the Web UI Web Push control consumes the
    `normal_delivery` evaluation and surfaces a localized warning when the
    test channel works but normal delivery is currently gated.
  - Review round 5 hardening (Codex finding): a paired installation with
    remote access disabled rejects every remote record (`revoked`, "remote
    access is disabled") — disabling the connector is a confirmed removal of
    remote reach, and the local install fallback still delivers.
- `vibe/ui_server.py`:
  - `_web_push_user_key()` no longer applies the 12-hour refresh cutoff;
    `parse_session_cookie` still enforces signature, expiry, and confirmed
    revision revocation.
  - `/api/web-push/status` and `/api/web-push/test` return a
    `normal_delivery` evaluation (policy, authorized, disposition, reason,
    revision state, recent per-owner deliveries) for the calling owner.

## Todo / follow-ups

- [x] Core policy split, dispositions, bounded retry.
- [x] Test/status diagnostics surface.
- [x] Regression tests: Personal owner delivery past 12 hours without a
      watermark, legacy kinds, guest and Organization revision checks,
      unsigned claims, unavailability (recovery and skip), re-admission,
      badge reconciliation, Live Activities and provider delivery.
- [ ] #1433 remains the owner of the interactive session-surface policy split;
      once its policy owners land, the push-path selection here should delegate
      to them instead of reading `instance_kind` directly.
