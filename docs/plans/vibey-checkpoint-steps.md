# Saving completed checkpoint steps

Today a checkpoint runs synchronously under the Session writer. A Stop cancels its in-flight operation. Starting over can cost minutes even when the only work left was to publish. Keep this scheduling here; running beside the chat and starting early are separate work.

## Commit points

- One private `state_meta` key per Session, outside context, just like other Session-local bookkeeping. No schema change. An older release can neither see it in a fork nor mistake it for a context row. Version and checksum cover the base, completed private suffix, repair and tool budget state, usage and scratch. The conversation is already durable; don't duplicate the prefix, a model request, a continuation handle or the attempt ledger. A resumed model call starts a fresh transport thread.
- One answer with **all** its results is a step. Never store a streamed fragment. Stage scratch edits relative to the open root. Within a batch, a read or edit sees its own writes. Replace the journal in one transaction before refreshing the working copies. On restart, seed from the journal, not from those copies. A hard kill can leave an unreferenced temporary file, never a partial journal. An accepted final answer is saved before folding.
- On the next live run, before new checkpoint work, compare the route, previous checkpoint, reset, return, carry, projected rows and reconstructed prompt. A late result can replace a placeholder without moving a unit. Compare the projection **now**, not history queried as of the old sequence. Earlier inputs pinned at the cut stay pinned; later units are absent from the side request and remain in the chat. Recheck the request budget on each call. Never consume a new repair or tool allowance just because the process restarted.
- Publish today's compaction payload with the existing writer. Retire the work in that transaction. A failed transaction leaves the previous step intact. A terminal failure (not a Stop) retires the attempt; reset, context replacement and Session teardown retire it too. Forks and restore points never copy it. A changed or unreadable base cannot authorize publication or calls from a saved suffix.

## Cost and fallback

One indexed read on the first live preparation of a run, not per tool or per preview. No new chat tokens or page state. On the checkpoint path: fingerprint the projection once, then serialize and replace the accumulated private work at each step, off the controller loop. If the optional storage fails, continue synchronously; only a successfully committed step is recoverable. The internal `state/disable-checkpoint-work` marker at Agent construction disables saving and resuming, not checkpointing.

## Verification

`tests/test_vibey_checkpoint_steps.py` uses real adapter and SQLite boundaries. Its test-only `Barrier` is usable as a provider script (`barrier.stream`) or inside a wrapper at a tool, store or host boundary (`await barrier.hold()`). Wait for `barrier.entered`, perform the action and set `barrier.release`; `barrier.stop` does this with Stop. Existing checkpoint tests exercise fresh runs and published history, not partial scratch batches, repair replay, interrupted publication or changes to frozen rows. The transaction test raises after every statement of a save and of publication. Also check unfinished and published synthetic chats with a real older release, then forward again, before landing.
