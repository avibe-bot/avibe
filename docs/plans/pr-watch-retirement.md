# PR Watch delivery and retirement

A push or thread resolution often changes the snapshot without giving the writer anything to act on. A closed PR leaves a forever waiter polling after the last report.

- In combined actionable mode, quiet only the head and unresolved-to-resolved deltas. Keep observing both for exact-head CI, verdicts, thread state and cursor progress. A follower can request head events. Existing tests exercise the flags separately; cover their intersection, including concurrent findings, last-thread success, deletion and restart.
- Offer a marked terminal exit to forever command waiters only. Reuse the guarded cycle-result transaction for the final report and retirement. Extend HFR-269's outbox fault cases: a lost report must not retire the Watch. Test the earlier crash before the transaction via staged waiter replay with an unchanged delivery stamp.
- Keep once/job behavior, bare exits, old supervisors and existing cursor identities compatible. Verify healthy completion and reactivation; existing lifecycle tests only know ordinary and quiet successes. Older readers may display exit 65 as an error, without rearming the retired definition.
- A quiet push that attracts neither CI nor review must not leave the writer waiting indefinitely. Existing stall tests start with a running review. Verify the 45-minute notice across restart, acknowledgement, repeated SHA, and skipped or late pickup without changing CI gates.
- Before landing, review notification policy and reconcile the Skill and help with the protocol.
