# Explicit reset after a model row stops decoding

A partner can get stuck before it answers: call recovery reads the transcript, and even a manual reset used the same reader twice. A new reset row alone would not suffice: a cold checkpoint rebuild also decodes the discarded prefix.

Only the existing explicit partner reset may cross unreadable input/answer payloads. Do not rewrite an old row, guess tool results, accept a different lineage, or turn a read/lock failure into an empty history. Keep the admission fence, session writer, quota and Stop cleanup, topic dividers and existing silent v1 drop. A damaged answer needs evidence outside its body of completed work. An uncertain tool owner or pending input blocks the exceptional path. Verify the same end and ownership at publication.

A reader too old for a model version must fail as before until reset. Updating without resetting restores the original context when the reader understands it. Updating after a successful reset leaves that history stored but outside the next request, even without derived checkpoint metadata. Keep Session-wide provider replay restrictions and return markers; they are not conversation content. No schema change or automatic reset.

Read history off the write lock. A commit elsewhere during this read must not invalidate the reset. Call and result records are append-only. Under a fresh, non-waiting writer reservation, recheck the same end, idle ownership, lineage, each rejected row by identity and the independent evidence of its completion. A busy writer or changed evidence still blocks the cut.

This handles damaged inputs and independently settled final responses, not damaged tool steps, events or an unknown version of the whole transcript. Fork creation and raw inspection still require readable canonical rows. A reset cannot restore those features while the old reader cannot decode the history.

Exercise broken JSON and unsupported version at the backend boundary, before and after a restart, upgrade, and a cold rebuild. Check an overlong but readable input through the normal path. Negative controls cover an active writer, unsettled calls, invalid ownership, read failure and racing writes. Existing reset tests start with readable rows and cannot distinguish failure to cut from failure to reopen the cut.
