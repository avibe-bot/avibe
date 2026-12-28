# Refused input in a shared conversation

An explicit refusal with no output, repeated on the same request, can leave a message or result in every later prompt. Retrying another person's question then cannot help. Preserve the transcript, including versions and the refused step. Change only what the model is shown, not permissions, tools, the instruction prefix, or the provider's decision.

## Change contract

- The existing unchanged retry still comes first. A successful retry costs no text or prefix. Never infer a refusal from prose, an empty stop, an interruption or a transport failure. No substitution for a partial reply. A queued delivery is not evidence for a second refusal.
- Collect inputs and actual tool results since the last answered request. At the confirmed refusal, record which row identities were left out, in optional response metadata, not canonical message content. Show a factual marker in each such position. Preserve host context and every call/result pair. Handle mixed input by trying without the other sources first. Only a further explicit silent refusal can take the surviving personal input out too. One changed request at most per Turn. Do not retry its refusal. Notify once in the owning room.
- Old unannotated silent refusals count only if no answer followed. Bind a healing request's omissions so its own answer cannot resurrect the words. Preserve the same view through shorter runtime reads, restarts, forks and context returns. No migration; earlier readers ignore optional metadata. No reclassification of words based on content.
- Use that view for history, checkpoints and memo candidates, including resumed work. A side request cannot condemn previously answered conversation. Keep a path to the unprojected original for editing and restoration.

## Verification plan

1. Reproduce a repeated silent refusal through the recording provider. Current retry tests end at the failure; assert the third request, next Turn, terminal refusal and queue handoff. Check mixed, result batches, and failure/partial controls there.
2. Compare full and compact projections, fork boundaries and old/new writer sequences. Test actual SQLite decode, capture and return: an in-memory success could lose the binding at any of these boundaries. Compare unaffected request bytes and marker stability.
3. Exercise both checkpoint reads of the input and successful and refused side work. Existing memo tests do not cover the independent read of omitted originals. Verify notices in both room configurations, real-provider behavior separately and a long installed conversation through the next answer before merge.
