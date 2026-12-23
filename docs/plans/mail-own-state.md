# Owner control and recovery of this Avibe's mail key

Mailbox is off by default. The exchange already owns registration and withdrawal, but a lost PUT reply with two local slots looks like key loss. Replacing the wrong key can also strand acknowledged ciphertext. The goal is to make a single owner decision recoverable, without moving authority or custody into the controller socket.

## Change contract

* The same Web owner boundary as mail checks owns the experimental switch and the new-key decision. No Session, administrator substitute or internal mutation verb. Local Off commits without the relay. The service returns only an in-memory observation and accepts a hint. Bound the Web inquiry to two seconds; do not run blocking work on the controller loop. Only a content-free owner event crosses to open windows.
* Bind a decision to a pairing, switch generation, exact file, relay state and cause. Reserve SQLite across admission and journal transitions, not over the helper or the network. Persist only non-secret evidence, not slots or attestations. A duplicate cannot extend consent. Cancel unstarted work on Off, forget decisions on reset, and never infer failure from a missing reply.
* Recheck before starting within ten minutes. Fence approvals, settle readable approved letters, stage at most one candidate in the existing private file, attest from disk and publish against the observed state. A named candidate wins even without a journal. Finish cleanup of obsolete holds repeatably, not pins, blocks, received mail or open questions. Leave an available key alone. Keep the existing format and custody boundary.
* Check for decisions even in backoff. New pairing, successful Vault authorization and a decision interrupt the pause, including the durable missing-relay hour. Expiry frees approvals even offline; do not reissue a spent observation. Any helper failure invalidates the active fast path, but is not by itself evidence of loss. The unreadability clock follows the current key, not the pair staged beside it. With a working key and a spare candidate, recheck the directory on a conflict, a new file or after one hour, not on each pull.

## Rollback and limits

`mail.replacement` is a recovery receipt, not a second source of keys. This release understands schema 1 (also the default when absent). It uses known fields and drops additional fields on the next write. An incompatible schema, unknown phase or cause, or malformed receipt supplies no decision. The switch remains available, the exchange reconciles the file with the directory, and a still-needed replacement requires fresh consent. A later release must change the schema if a new field changes authority or recovery semantics.

The [accepted owner boundary](mail-owner-checks.md) applies to the switch and to replacement too.

Install the pair the directory names, whether it is the first pair or sits beside an old key. Delete superseded holds only with an owner's receipt naming that exact pair or an owner-approved replacement already underway for that old key, file and pairing. If a registration reply is lost and an older database is restored without the decision, those letters can stay sealed and unread. An earlier pairing whose file is missing has no line or question. Already-approved letters stay sealed and ready; they count toward the 100 letters or 4 MiB per correspondent. Filter by current key before paging, so older holds do not block new deliveries.

Only a valid, nonempty file for this pairing restricts the open count and release to current and candidate key IDs. On approval, other pending letters get 14 days. An existing deadline is never extended. If the right file returns in time, a later letter from that correspondent can make them ready again; without one, an approved letter can expire unread. A missing, empty, foreign, damaged or unsafe file supplies no evidence of loss, so the card counts as before and approval makes matching letters ready without a new deadline.

A transient fault affecting only the old key throughout the entire proof (five consecutive helper calls in the observed case), while the new key works on both sides, is indistinguishable from loss and can cost an approved letter.

## Implementation and validation

1. Add the observation and decision journal, bounded file comparisons, and integrate registration, recovery and approval exclusion in the existing exchange lane.
2. Wire the owner routes, invalidations and hints. Keep rendering, activation and all copy separate.
3. Exercise interruption at all six stages with actual SQLite and private-file snapshots. Existing registration tests do not stop between acceptance, promotion and cleanup, nor cover approved holds and an old slot together. Vary stale windows, restores, re-pairing, lost replies and Off; check the actual relay retirements, delivery and holds after restart. Cover definitive refusal, custody and rate limits, time thresholds, single-use failure, scope, the Web deadline, owner isolation and a busy controller worker independently.
4. Keep the worker alive in generated incident histories. Verify owner observations before retries, including expiry during sleep, Keychain and missing-helper outages, and a refusal after foreign holds were discarded. Track multiple approved letters through intermittent failures. Measure sensitivity by running the same fixed seeds against individual in-memory faults and recording the failed assertions in the PR.
