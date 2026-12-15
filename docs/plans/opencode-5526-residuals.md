# OpenCode recovery follow-up to #5526

Base 7145a8f11. Reproduce the three remaining cases on this revision before
changing the adapter. Limit changes to the poll owner and focused tests.

- Before closing on the old answer after a lost steer acknowledgement, check
  the exact V2 inbox attempt and reread history after idle, off-lock. Discard
  stale epochs. Preserve negative closure for unwritten input and bounded
  failure for unavailable evidence. Never issue a second prompt.
- Verify 3.2.12 backend and fork handoff output with quoted markers in prior
  and current input. Only the producer's footer can delimit ambiguous history.
  Keep CRLF handling and exact body comparison.
- Contain terminal poll deletion failure per session. Retry only cleanup under
  the admission lock for the same owner. Verify the next poll progresses,
  one release and delivery per owner, and no successor deletion.

No change to native payloads, deployment, migration or message identity.
Use synthetic local fixtures and loopback only.

## Evidence

On 7145a8f11 the delayed publication cases returned the old answer on both
protocols, V2 returned it during a pending or unreadable inbox, and a locked
delete aborted the batch. Both original v3.2.12 producers failed with a quoted
terminator. After the fix the same checks pass, including an inbox draining
into a busy session. A quote of the complete generated query and terminator
remains ambiguous and fails closed. The cleanup retry is local to the running
controller. A process restart retains existing durable recovery semantics.
