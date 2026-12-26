# Scheduled SQLite slimming alongside live Turns

**Goal.** Let cold Sessions make progress on AC without holding up admissions,
Stop, or shutdown. Keep the manual/offline paths and retention policy unchanged.

**Contract.** On the existing joined worker, sample desktop and Turn activity
for pacing (4 rows while busy; 16 when idle). Battery power requires idle.
Revalidate Session ownership, fork, restore and carry state under a no-wait
writer before changing context or trace rows. A Vault `proxied` row records a
completed egress; `requester` is attribution, not Turn ownership. Intern only
its historical access snapshot. Charge original payload bytes and checkpoint
progress with each batch, not in a later transaction that can lose the writer.
Retry a partial sweep in a minute; poll hourly after 1 GiB per UTC day.

**Verification.** Exercise competing connections at the scan/reservation gap
(Turn, fork, restore/return, carry), in-memory activity, pacing, real writer
contention, UTC rollover, and controller cancellation/power gates in the focused
slimming and controller retention tests. Check SQLite result handling and lint.
