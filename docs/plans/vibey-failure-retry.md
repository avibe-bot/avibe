# Retrying a failed Vibey Turn

A failed Turn can leave its real input in a queued successor, already hidden from transcript projection. A new textless resume can then replay an unrelated assistant tail. The failure notice is an action on the existing work, not permission to replay an accepted input or to bypass a route hold.

- Keep pre-write retry and refusal of uncertain acceptance. On accepted failures, find queued carries of the source and prior retries, including later generations. Bind the press to the waiting Delivery; reconcile changed model bindings and wake the ordinary FIFO, retaining Run identity, access checks and same-route recovery. Test two held Runs and duplicate presses with SQLite and the Vibey request builder; the existing Web tests stop at dispatch and do not cover carry projection.
- Otherwise admit one Harness input from the public notice and the two times. The transcript draws no row for it (only the Activity chips anchored to it); the notice's button reads Retried. Keep original and steer compaction pins across retries. Test Web → controller and actual outgoing requests: old assertions expected a hidden control and would miss a human-authored continuation. Native backends' continuation is separate.
- Check only the first conversation request of a transcript resume, on Anthropic Messages models known not to accept prefill (versioned Claude 4.6+ and the Mythos family). Judge the full rendered messages before thread deltas, after checkpoint placement, interrupted-unit omission and tool pairing. Never apply it to a provider's own pinned pause continuation. Leave other protocols, older Claude versions and unknown aliases to their provider. Test through the real projection and HTTP adapters, not just the pre-transform transcript. A local refusal follows the ordinary failed-Turn notice path, without charging the Source or forwarding a raw exception to a Run.

## Isolated regression checklist (not a record of results)

Use a new local worktree target from the exact PR head, with the regression runner's normal seed. Run only with the regression slot and permission to restart **this target**. On macOS export `INCUS_CMD="limactl shell avibe-incus-regression -- sudo incus"`. From this checkout:

```sh
r() { python3 scripts/incus_regression.py "$1" --target worktree --slug retry-check "${@:2}"; }
r status
# Continue only for a new slug; never take over an existing environment.
r up
r hold --owner retry-check --reason 'Failure retry and restart exercise'
r status
r shell
```

In that shell only, `cd /opt/avibe/source && export PATH=/opt/avibe/venv/bin:$PATH`; run `vibe runtime status --json` and `vibe agent models`. Set `CLAUDE` and `GPT` to enabled Claude Messages and GPT Responses model IDs. Use `new() { vibe agent run --agent vibey --visible --model "$1" --message "$2"; }` and record each returned Session and Run ID as `SID` and `RUN`. Check `vibe runs show "$RUN"`, `vibe session queue list --session-id "$SID"` and the target's chat at each boundary. For a cut, **from a second host terminal** in the same checkout with the same export and `r` definition, first `r status`, verify our hold, then `r up --hold-owner retry-check && r status`. Verify the revision, health and runtime status again; re-enter via `r shell` if needed. Do not restart the host. No row passes unless its precondition was observed.

| Row | Setup → action → evidence |
| --- | --- |
| Two waiting Runs, changed model | `new "$CLAUDE" 'Reply BASE only'`; after BASE set `OLD` to an isolated regression route already returning a temporary pre-stream supply refusal; `vibe session update --session-id "$SID" --model "$OLD"`; `vibe task add --session-id "$SID" --at "$(date -u -d '+1 minute' +%FT%TZ)" --message 'Reply ONE only'`; after it parks, `vibe agent run --session-id "$SID" --message 'Reply TWO only'`. Require both queued successors and a latest failure notice. `vibe session update --session-id "$SID" --model "$CLAUDE"`; press Retry before the recovery scan. ONE then TWO, each original Run settled once, no prefill. A scan that wins is not a press test. |
| Accepted failure, nothing waiting | `new "$CLAUDE" 'Reply BASE only'`; switch that Session using `vibe session update --session-id "$SID" --model "$OLD"`; send a **person's** message `Reply THREE only` in chat. Require an accepted Turn, failure notice and empty queue. Switch back as above, Retry twice; the notice's button reads Retried and no Retry row is drawn, one answer, no invented human input. |
| Claude restart | `new "$CLAUDE" 'Run sleep 45 once in the foreground. After the result reply FOUR only.'` Cut during the call; confirm the same Turn recovers with one result, one answer and no second execution. |
| GPT restart | `new "$GPT" 'Run sleep 45 once in the foreground. After the result reply FIVE only.'` Same cut and checks; no Claude admission decision. |
| Restart after compaction | Use a disposable Session on an enabled small-window route. `new "$CLAUDE" 'Read the source file core/session_turns.py in successive nonoverlapping 200-line chunks. After ten reads stop and report the last line number.'` Cut on the first committed threshold checkpoint, before a final. Verify the next request retains the checkpoint and kept tool result or input, and the same Turn finishes. If no checkpoint is observed in that window, report not exercised. There is no manual Vibey compact command; reset is not a substitute. |

A waiting route is a prerequisite, not a request to cause a real outage. If unavailable, mark the live row unexercised. For deterministic boundary checks from the checkout (not substitutes for live model calls), run:

```sh
.venv/bin/python -m pytest -q tests/test_backend_failure_retry.py::test_retry_wakes_held_work_through_fifo tests/test_vibey_agent.py::test_vibey_retry_resumes_the_existing_transcript_without_a_continue_message tests/test_backend_failure_retry.py::test_restart_reruns_a_cut_vibey_turn_in_place_without_a_notice tests/agent_core/agent/test_compaction.py::test_restart_after_threshold_checkpoint_resumes_the_kept_tool_result tests/agent_core/agent/test_loop.py::test_resume_uses_the_rendered_protocol_tail
```

When done, check `r status` on the host, then `r release` only for our own hold and `r delete --yes` only for this disposable target.
