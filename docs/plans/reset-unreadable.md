# Explicit reset after a model row stops decoding

A partner can get stuck before it answers: call recovery reads the transcript, and even a manual reset used the same reader twice. A new reset row alone would not suffice: a cold checkpoint rebuild also decodes the discarded prefix.

Only the existing explicit partner reset may cross unreadable input/answer payloads. Do not rewrite an old row, guess tool results, accept a different lineage, or turn a read/lock failure into an empty history. Keep the admission fence, session writer, quota and Stop cleanup, topic dividers and existing silent v1 drop. A damaged answer needs evidence outside its body of completed work. An uncertain tool owner or pending input blocks the exceptional path. Verify the same end and ownership at publication.

A reader too old for a model version must fail as before until reset. Updating without resetting restores the original context when the reader understands it. Updating after a successful reset leaves that history stored but outside the next request, even without derived checkpoint metadata. Keep Session-wide provider replay restrictions and return markers; they are not conversation content. No schema change or automatic reset.

Read history off the write lock. A commit elsewhere during this read must not invalidate the reset. Call and result records are append-only. Under a fresh, non-waiting writer reservation, recheck the same end, idle ownership, lineage, each rejected row by identity and the independent evidence of its completion. A busy writer or changed evidence still blocks the cut.

This handles damaged inputs and independently settled final responses. Fork creation and raw inspection still require readable canonical rows. A reset cannot restore those features while the old reader cannot decode the history.

## One unreadable row in a tool batch

A later Turn is not proof that every row decoded: the runtime can read a checkpoint closure. Nor is a list of displayed calls an inventory: their facts are added as results commit. Instead require both a complete, contiguous result batch with the same Turn and independently committed end facts, and a later real model answer. The current writer commits results in call order and joins the group before advancing. A new run waits for recovery before acceptance. A Watch which already owns a command stays its owner, as for an ordinary reset. Do not call tools or write a substitute result.

For an unreadable step the results must agree with the completion facts. For an unreadable result its readable step supplies the ordered calls. Verify the rest of the transcript for open work separately. Bind the batch, answer, accepted start and settlement again under the writer. Refuse unknown ownership, incomplete batches, an unsupported writer or a damaged blob, and leave raw history unchanged. Exercise both failures through a cold reopen and another tool call with a reused id. Existing coverage only damages inputs and final answers; neither can orphan result rows.

Exercise broken JSON and unsupported version at the backend boundary, before and after a restart, upgrade, and a cold rebuild. Check an overlong but readable input through the normal path. Negative controls cover an active writer, unsettled calls, invalid ownership, read failure and racing writes. Existing reset tests start with readable rows and cannot distinguish failure to cut from failure to reopen the cut.
