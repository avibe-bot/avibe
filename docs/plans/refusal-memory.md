# Refused input in a shared conversation

An explicit refusal with no output, repeated on the same request, can leave a message or result in every later prompt. Retrying another person's question then cannot help. Preserve the transcript, including versions and the refused step. Change only what the model is shown, not permissions, tools, the instruction prefix, or the provider's decision.

## Change contract

- The existing unchanged retry still comes first. A successful retry costs no text or prefix. Never infer a refusal from prose, an empty stop, an interruption or a transport failure. No substitution for a partial reply. A queued delivery is not evidence for a second refusal.
- Collect unanswered inputs and actual tool results. A normal blank stop clears the results, not unanswered words. After confirmation, record omitted row IDs beside the response and project factual markers, preserving host context and every call/result pair. A single earlier refusal while another question waited distinguishes the first personal input from that later question; alone it never authorizes an omission.
- Only confirmed outside senders in chat apps, with nothing else waiting: end successfully after the unchanged retry. Do not ask the model to act on just the marker. Commit under the input lock so new work still gets a request. Unknown senders count as personal. Letters, tasks and tool results are not personal and do not end a Turn quietly by themselves.
- Otherwise make at most one changed request. Omit other sources first, retaining personal questions. Only another confirmed refusal binds the remaining personal inputs. Deliver the notice once for the omission, even on blank stop or network failure. Bind it to the skipped Web room or, for app input, to the partner's main chat without the sender's identity. A further terminal refusal uses the private failure path.
- Old unannotated silent refusals count only if no answer followed. Bind a healing request's omissions so its own answer cannot resurrect the words. Preserve the same view through shorter runtime reads, restarts, forks and context returns. No migration; earlier readers ignore optional metadata. No reclassification of words based on content.
- Use that view for history, checkpoints and memo candidates, including resumed work. A side request cannot condemn previously answered conversation. Keep a path to the unprojected original for editing and restoration.

## Verification plan

1. Assert the two-request quiet end, changed request where applicable, next Turn, terminal refusal and queue handoff. Stop and resume through the adapter after either refusal and on either side of quiet notice insertion. Check mixed input, result batches and failure/partial controls.
2. Compare full and compact projections, fork boundaries and old/new writer sequences. Test actual SQLite decode, capture and return: an in-memory success could lose the binding at any of these boundaries. Compare unaffected request bytes and marker stability.
3. Exercise both checkpoint reads of the input and successful and refused side work. Existing memo tests do not cover the independent read of omitted originals. Verify notices in both room configurations, real-provider behavior separately and a long installed conversation through the next answer before merge.
