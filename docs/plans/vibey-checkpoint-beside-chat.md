# Checkpoints beside the conversation

A completed step survives an interruption, but the foreground loop still waits for every step.
The owner of the live rows must stop being the owner of the slow work. No new prompt, displayed
state or user action. The existing internal off path must retain synchronous operation.

## Contract

- Freeze at a settled request boundary after ordinary clearing. Keep the existing whole-unit cut,
  pinned inputs, verbatim tail budget and projection. Start a normal fold up to 8% of the refill
  span early, not 8% of the whole window. Check frequency against the same input trace: no more
  than 10% additional folds, no shorter tail. A soft threshold is not an overflow.
- One work per Session. A service-wide limit of three simultaneous steps, yielding between steps
  and before backoff. Bound occupancy, including a stalled upstream. No foreground permit. No
  Session writer, chat route, thread, request capture, retry state or live answer events on a
  background send. Meter real usage, but a private failure must not alter foreground supply,
  choose a fallback, consume recovery capacity or put a person into quota wait. We cannot
  guarantee how an external provider schedules a request it has accepted.
- Build with an independent run scope and the existing checkpoint-only tool policy. Stop of a
  visible answer is not cancellation of completed work. Keep the atomic step journal, including
  the accepted final answer. Shutdown interrupts outstanding work without draining a slow model.
  Reset, archive, restore, competing writes and shutdown must not let a late step resurrect work.
- Only the foreground writer publishes, at a request boundary. Validate the live projection of
  all frozen units, applied prompt, route, reset, checkpoint and return lineage before folding.
  On mismatch discard the entire result, never splice two histories. Recompute the published
  row against current history with the frozen cut. Retain every later unit in order. Publication
  and journal retirement are one transaction, with the same row shape older binaries accept.
- An answer that still fits goes first. At mandatory relief join only the existing work, check
  the base again and recompose. Count and time this wait separately from preparation, user
  queueing and first word. A stale, failed or unavailable job may not spin or bypass the normal
  overflow ladder. Bound immediate successors after publication.

## Checks before landing

- Compare real requests to the synchronous control. Hold before a send, in stream, at an answer,
  between and after tools, and before and inside publication. Cross these with input, steer,
  Stop, restart, hard kill, reset, smaller window, changed model, rewritten input, late result,
  cleared tool, restore, archive, fork and old-row cleanup. Use test barriers, not production hooks.
- Check statement failures, old-version reads before and after publication, no double fold,
  service shutdown, and twenty competing Sessions including a live foreground send. Check actual
  gateway decisions on a refusal, 429, exhausted quota and unavailable Source. Compare tokens,
  uploads, cache writes, first word, fold counts, hard waits and every uncovered row.
- Use wholly synthetic histories at the measured threshold and input/tool/image mix. Compare
  ordinary and early cuts after **two consecutive folds**, with an identical event stream and
  matched questions for each of three model families. Cover a corrected decision, an unfinished
  task with a late result, and a multi-day Chinese conversation with a prohibition and reason,
  a dated promise, a deferral, two changes of mind and a form of address. Blind the readers;
  count unsupported additions separately from lost facts. No production content in fixtures.
