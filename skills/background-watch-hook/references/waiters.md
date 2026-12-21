# Watch Operations and GitHub Waiter Reference

Optional command variants and implementation details for `background-watch-hook`.
Do not load this reference for routine PR monitoring; the Skill entry contains the
normal workflow. Script paths below are relative to the Skill root.

Use this skill when the job is "wait now, continue later in the same conversation".

What it gives the agent:

- a managed background task instead of manual polling
- a clean way to come back to the same channel or thread later
- a reusable pattern that works for reviews, CI, files, logs, and process completion

Good trigger scenarios:

- PR reviews or comments may arrive later
- CI, deployments, or exports need time to finish
- a file, log line, or process exit should wake the agent up later

Prefer `vibe watch` when the wait should be inspectable, pausable, resumable, or removable later.

## Merge queue lifecycle

For authenticated single-PR watches, `wait_pr.py` reads all pages of the GraphQL
`ADDED_TO_MERGE_QUEUE_EVENT`, `REMOVED_FROM_MERGE_QUEUE_EVENT`, and `MERGED_EVENT`
timeline. Enqueue is reported as `ENQUEUED`, removal as `DEQUEUED` with GitHub's
reason when supplied, and merge as `MERGED` with the merge commit OID and target
ref. These are mandatory lifecycle events, not self-authored comment noise or
coalesced review success. An enqueue and dequeue between two polls are both
reported even though current queue membership ends unchanged.

Timeline entries live in the existing PR snapshot and pending-delivery transaction:
a fresh seed adopts history, normal resumes report only new/changed entries, and
an unacknowledged report is replayed rather than silently consumed. Pagination or
API failures do not replace the saved timeline with an empty one. Without a token,
queue timeline observation is unavailable; the waiter retains an existing saved
observation and still monitors REST PR state, but cannot promise enqueue/dequeue
notifications.

The `--workflow` inventory remains bound to the PR head. It does not certify a
synthetic merge-group head. After enqueue, keep the Watch alive, inspect queue runs
when recovering a removal, and only clean up after live `MERGED` plus merge-commit
readback. A success exit from `gh pr merge`, an auto-merge request, and absence from
the queue are not completion signals.

## Main Tools

- `vibe watch add`
  Main entrypoint. Starts a managed background watch and creates a follow-up Agent Run on event, once-Watch failure, or forever-Watch failure notice.
- `vibe watch list`, `vibe watch show`, `vibe watch update`, `vibe watch pause`, `vibe watch resume`, `vibe watch remove`
  Use these to inspect and manage the watch after creation.
- `scripts/wait_pr.py`
  Bundled GitHub waiter for PR activity, with optional exact-head Actions monitoring.

## Use `vibe watch` First

Use `vibe watch add` first. Most tasks only need:

1. a short action-oriented message
2. a blocking waiter command

Generic shape:

```bash
vibe watch add \
  --message-file - \
  --name '<optional label>' \
  -- \
  <waiter command ...> <<'MSG_END'
<what the next Agent Run should do>
MSG_END
```

Default behavior:

- returns immediately
- keeps the waiter managed by Avibe
- lets the agent inspect or stop the watch later
- creates a follow-up Agent Run on event, once-Watch failure, or forever-Watch failure notice

Use `--forever` when the same waiter should re-arm after each detected event instead of exiting after one follow-up.

## `vibe watch` Parameters To Remember

- `--message-file -`: the instruction template for the follow-up Agent Run created from waiter output, as the text below `<<'MSG_END'` (inside double quotes the shell runs backticks and `$`; a quoted heredoc does not); `--message '<line>'` only for a line without quotes, backticks or `$`
- `--name`: optional label for later management
- `--session-id`: only when the follow-up should continue a different explicit Agent Session
- `--create-session --same-scope`: create a visible sibling Session for the follow-up instead of continuing this conversation
- `--create-session --scope-id <scopes.id>`: create the follow-up Session in a specific existing scope
- `--forever`: re-arm after each detected event
- `--timeout`: per-cycle timeout
- `--lifetime-timeout`: whole-watch lifetime cap, mainly for forever watches

Management commands:

- `vibe watch list`
- `vibe watch show <watch-id>`
- `vibe watch update <watch-id> --name '...'`
- `vibe watch pause <watch-id>`
- `vibe watch resume <watch-id>`
- `vibe watch remove <watch-id>` hides the watch while keeping prior run history

## Waiter Contract

Write waiters to follow this contract:

- `exit 0`: one new reportable event; summary on `stdout`
- `exit 75` (or configured `--retry-exit-code`): still waiting; no turn, except one notice after 1h of healthy retries
- `exit 64` + `avibe-watch: no-event` on `stderr`: quiet cycle, **no Agent Run**; retires `once` or re-arms `--forever`
- `exit 124` (unconfigured) or other non-zero / launch / missing-cwd error: `once`/`job` Watches stop and notify; `--forever` command Watches retry with backoff (no stop code; see `SKILL.md`) and notify once at 3 consecutive failures until `0`, marked `64`, or a configured retry code (incl. `124`) resets the streak

Exit `64` saves turns when an outcome is uninteresting (e.g., filtered chatter):
a `once` watch retires as completed rather than failed, and `stderr` is logged
beside the watch id. The marker is mandatory because `64` is also BSD `EX_USAGE`:
a bare `64` is an error (stops `once`, or backs off toward the 3-failure notice in
`--forever`), never a quiet cycle. Bundled waiters emit it via
`_github_wait_common.no_event("<summary>")`.

Keep the output split clean:

- `stdout`: final summary for the next turn
- `stderr`: polling logs and diagnostics

## Generic Examples

Delay:

```bash
vibe watch add \
  --name 'Delay follow-up' \
  --message-file - \
  -- \
  bash -lc 'sleep 120; echo "Timer finished after 120 seconds."' <<'MSG_END'
The delayed check completed. Continue from the result below.
MSG_END
```

File appears:

```bash
vibe watch add \
  --name 'Wait for export file' \
  --message-file - \
  -- \
  bash -lc 'while [ ! -f /tmp/export.json ]; do sleep 10; done; echo "Detected /tmp/export.json"' <<'MSG_END'
The export file is ready. Inspect it and continue.
MSG_END
```

Log match:

```bash
vibe watch add \
  --name 'Watch app log' \
  --message-file - \
  --forever \
  -- \
  bash -lc 'tail -Fn0 /tmp/app.log | while read -r line; do case "$line" in *READY*) echo "$line"; break;; esac; done' <<'MSG_END'
The expected log pattern appeared. Inspect the event and continue.
MSG_END
```

## Session Targeting

Use the current Avibe context:

- Inside an Avibe-injected Agent shell, omitting the target continues this conversation.
- Use `--session-id <id>` only when the follow-up should continue a different existing Agent Session.
- Use `--create-session --same-scope` when follow-ups should run in one visible sibling Session under the same Workbench project or IM scope.
- For `--forever` watches that need a separate visible Session for each event, use `--create-session-per-run --same-scope`.
- Use `--create-session --scope-id <scopes.id>` when follow-ups should run in one Session under a specific existing scope.
- For separate visible Sessions in a specific existing scope, use `--create-session-per-run --scope-id <scopes.id>`.
- If `--cwd` is omitted while creating a Session, Avibe uses the command's current working directory.

## Timeout And Lifecycle

For `vibe watch add`:

- `--timeout` is the waiter timeout for one cycle
- default is `21600` seconds
- `0` means no per-cycle timeout
- `--forever` means re-arm after each detected event
- an allowed `--retry-exit-code` keeps either mode waiting; a once Watch stops after its first event
- `--lifetime-timeout` limits the whole long-running watch; default is `0` meaning run until killed

This separation matters: a once Watch may now have several retry cycles, and a forever
Watch can still use a bounded timeout for each cycle.

Exit `0` means one new reportable event, never merely that a condition remains true.
For a persistent level, return an allowed retry code (default `75`) until a new edge is
observed. Exit `64` plus `avibe-watch: no-event` on stderr is a completed cycle with
nothing worth reporting. A forever waiter must keep a durable cursor, state transition,
or domain cooldown so it cannot emit the same level repeatedly.

Avibe admits only one queued/running follow-up per Watch. A forever Watch re-arms after
that Agent Run settles and a five-second safety delay. If the waiter still produces six
successful events within 60 seconds, Avibe pauses the Watch and sends the target Agent
one repair message containing the bounded latest waiter output. The Agent should inspect
and fix the waiter, and resume only after verifying an unambiguous, reversible fix.

## Bundled Waiter Example

This skill ships bundled GitHub waiters:

- `scripts/wait_pr.py`
  Waits for GitHub PR review activity, including reviews, inline review comments, PR conversation comments, PR status transitions such as `draft -> open`, `open -> merged`, or `open -> closed`, and the special Codex `+1` reaction on the PR body. It can also wait for newly opened PRs in a repository.
  When one or more `--workflow` values are provided for a specific PR, the same
  waiter also watches every matching Actions run at the PR's current head and
  optional branch. Add `--sha` only to pin a one-shot wait to one exact head.
- `scripts/wait_issue.py`
  Waits for GitHub issue activity, either newly opened issues in a repository or new comments on a single issue.
- `scripts/wait_action.py`
  Waits for selected GitHub Actions workflow runs on a specific commit SHA to finish
  when there is no PR activity stream to combine with them. Workflow failures are
  reported as an event so the follow-up turn can inspect and handle them.

Use bundled waiters as examples or as ready-to-run building blocks. The main skill is still `vibe watch`; the waiter is only the thing that blocks until the condition is met.
When running a bundled script through `uv`, prefer `uv run --no-project ...` so the script does not accidentally attach itself to an unrelated parent project.
Bundled GitHub waiters classify temporary network failures and GitHub
`408/429/5xx` responses as retryable. The one-shot PR and Actions waiters retry
those failures inside the same process so the managed watch stays alive. A
cycle-oriented waiter may use exit code `75` only when its supervisor explicitly
opts into retrying that code. Exit code `64` with the
`avibe-watch: no-event` marker means a cycle finished with nothing worth an Agent
turn.

**A waiter detects reportable change; the follow-up Agent Run makes the decision.**
Do not turn the waiter into a merge authorizer. `--coalesce-success` is a narrow
notification policy for recognized success shapes, not a generic readiness gate:
known half-successes stay quiet, but findings, errors, unfamiliar review payloads,
and head/lifecycle/thread changes still reach the Agent. The Agent must fetch live
state and apply the repository's exact-head review, complete CI, and thread gates.
A summary's "Completed" row or a `Reviewed commit` line alone is not a clean pass.

Both Actions waiters accept an exact workflow name or `--workflow id:<workflow-id>`.
Names resolve against the repository's Actions workflow list, not the run's
title (GitHub may return the PR title as the run's `name`). To find the ID, use
`gh workflow list --all --limit 1000 --repo OWNER/REPO --json id,name,path`. An ambiguous
name remains unmatched until you select the intended ID or IDs. For each
resolved workflow, the waiter matches the exact head and optional branch,
keeps distinct run IDs, and uses the latest attempt observed for each run.
The original selector still keys the cursor and labels the result.

A workflow with no matching run cannot establish success. Coalescing still
reports failures from other matching workflows and actionable PR activity.

A predicate never seen to fire has not been tested. Verify it the way the delivery
loop below is armed — seed the baseline, produce one event, confirm exit `0` — not by
starting it on an event that already exists: an edge-triggered waiter is supposed to
adopt that as its baseline, and one that fires there is level-triggered and will
re-report forever. `--catch-up` is the bundled waiters' explicit replay mode for
deliberately processing history.

Run bundled waiters relative to the directory containing this loaded `SKILL.md`.
The examples below use `BACKGROUND_WATCH_HOOK_DIR` for that directory:

```bash
BACKGROUND_WATCH_HOOK_DIR="<directory containing the loaded SKILL.md>"
```

## GitHub Example Waiter

For a PR delivery loop, prefer one durable combined `wait_pr.py` watch. It observes
PR review, comment, reaction, thread, lifecycle, and head-change events together
with selected Actions workflows for the PR's current head. Use `--forever` and one
state file for the whole loop: when a push changes the head, the next cycle fetches
Actions for the new exact SHA without replacing the Watch or rebuilding its PR
baseline. Use `wait_pr.py` without CI arguments for PR-only monitoring. Use
`wait_action.py` only for an Actions wait that is not attached to a PR.

### Preferred PR + CI watch

At least one repeatable `--workflow` enables combined CI monitoring. Omit `--sha`
for the normal delivery loop: each cycle resolves the PR's current head and queries
Actions for that exact SHA. `--branch`, `--max-pages`, and `--success-conclusion`
remain optional. Add `--sha` only when the caller intentionally wants a fixed-head
one-shot wait. Prefer `--coalesce-success` for delivery loops:

| Observation | Report |
| --- | --- |
| Only CI is green, or only a recognized Codex pass arrived | None; persist it and keep waiting |
| Both successes at the same head, with no unresolved threads | One combined success **candidate** for Agent verification |
| A requested CI run fails/cancels/times out | Report immediately, even if another workflow is missing/running |
| Review findings, Codex errors, or unfamiliar review payloads | Report without waiting for CI |
| CI turns green after an unfamiliar verdict was reported | Report the CI result once, since the Agent may be judging that verdict |

Recognized review successes are Codex-authored clean-pass comments/reviews naming
the current SHA, Codex's review summary whose `codex-review-state` line names the
current head in full as `completed` with no findings (and every other review it
lists finished without any), and a new Codex `+1` on the PR body observed after an
unchanged head's baseline. A clean-pass comment is either the bare two-line verdict
or Codex's complete receipt: the `codex-review-receipt` marker, the verdict with a
short plain sign-off (`:+1:`, "Chef's kiss.", ...), the `Reviewed commit` line, and
its standard details footer. Any other text in it, or problem text in the sign-off,
keeps it reportable. A reaction present at seeding or first seen with a head change
cannot be bound this way; head-transition reactions remain visible as ordinary
activity. The summary state names its commit, so it is bound even when its edit is
first seen with the head change; without it, a pass that lands before the next poll
would leave the later green CI a half-success forever (#3040). A reaction candidate
still needs the repository's stricter epoch and prior-review checks in the
follow-up; the waiter does not certify that gate. Codex's mutable summary comment is
otherwise progress, not a verdict: routine updates stay quiet in this mode, while
its error/failure text remains reportable. Unknown verdict formats are surfaced
rather than silently interpreted as success.

Deferred evidence lives in the same owner-specific state file and pending delivery
transaction. Retain the latest ordered bot outcome, per-resource semantic history,
and reaction-ID high-water mark through every poll and settle fetch, including
temporary missing rows. The latest observation is independently head-tagged; an
older retained PR event cannot erase a valid verdict on the subsequently observed
head. A later clean verdict may supersede an earlier error, but restoring old
evidence or changing its metadata cannot erase a newer failure.
A head change, changed/deleted verdict, or newer bot finding/error invalidates the
deferred review; CI from another SHA cannot complete its pair. Preserve known
unresolved threads when GraphQL is unavailable, rather than treating absence as
resolution. Fail-fast CI rejects older attempts, preserves terminal observations
and prior partial failures, and reports an observed failure without settling it away.
A combined success is deduplicated across ordinary polls and restarts using both
CI verdicts and semantic review evidence. A new CI run/attempt, stronger review
proof, or recovery after a reported problem can produce a fresh pair.

Without `--coalesce-success`, combined mode retains the activity stream: each PR
change is reportable and CI reports once all requested workflows have terminal
runs. Every distinct matching run ID is included in either mode, so an earlier
failed rerun remains visible. Set the forever Watch's `--timeout 0`: the default
21600-second per-cycle timeout exits `124` after six quiet hours, which counts as a
failure toward backoff and the 3-failure notice instead of waiting quietly.

The reporting mode is part of cursor ownership. Enable it on a new, pre-action
seed and Watch with the same arguments; do not append it to an armed activity-mode
Watch, replace its cursor, or reseed between rounds. Existing Watches and installed
Skill snapshots retain their configured behavior until deliberately rolled out.
Malformed deferred notification history is a waiter failure, not permission to
silently discard evidence or reseed. The supervisor reports that failure; Avibe
service startup is unaffected.

The durable Actions snapshot is the notification baseline, not the latest poll.
Missing runs, nonterminal responses, and older rerun attempts do not erase a
previously reported result. A new head starts a new baseline; complete terminal
results for new run IDs, rerun attempts, or conclusions still wake the Agent.
An inventory missing a previously known run cannot establish a new CI verdict.
Review/comment/thread activity remains reportable while CI is incomplete; in
`--coalesce-success` mode only recognized success/progress payloads are deferred.
The current head's known run inventory is retained separately from notification
progress, including through a PR-only report or a restart. Existing cursor files
are accepted without reseeding; notification history already overwritten by an
older waiter cannot be reconstructed.
Explicit `--catch-up` and PR cursor replay reset the observed run inventory to
the initial current response, just as `--seed-state` does. Catch-up reports
current completed CI; explicit PR replay baselines unrelated CI silently.
Permitted fresh manual initialization also adopts the current inventory.
Subsequent polls retain newly observed runs normally. Do not use these reset
modes when re-arming an existing Watch.

```bash
STATE_FILE="$HOME/.avibe/state/watch-cursors/pr-151-review.json"
BRANCH="$(gh pr view 151 --repo avibe-bot/avibe --json headRefName --jq .headRefName)"

uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
  --repo avibe-bot/avibe --pr 151 \
  --branch "$BRANCH" \
  --workflow lint \
  --coalesce-success --actionable-only \
  --state-file "$STATE_FILE" --seed-state

vibe watch add \
  --name 'Watch PR 151 review and CI' \
  --forever \
  --timeout 0 \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe --pr 151 \
    --branch "$BRANCH" \
    --workflow lint \
    --coalesce-success --actionable-only --settle 20 --state-file "$STATE_FILE" --interval 60 \
    --timeout 0 <<'MSG_END'
PR #151 has a combined review/CI success candidate or new actionable activity. Fetch live PR, review threads, and exact-head Actions state. Handle findings/errors promptly and summarize actual fixes or blockers briefly; do not announce a half-success. For a success candidate, verify all delivery gates and send one combined final report. Keep this durable combined Watch armed until close-out. Do not post round summaries as PR comments.
MSG_END

# After the seeded Watch is confirmed live, push or post the review trigger.
# Keep this same state file and Watch for every later head and review round.
```

Do not combine `--new-prs` with CI arguments. A new PR has no stable exact-head
gate until the follow-up turn resolves its head and workflow set.

One-shot watch:

```bash
STATE_FILE="$HOME/.avibe/state/watch-cursors/pr-151-review.json"
uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
  --repo avibe-bot/avibe --pr 151 --state-file "$STATE_FILE" --seed-state

# Push or post the review trigger only after the baseline is durable.
vibe watch add \
  --name 'Watch PR 151 reviews' \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe \
    --pr 151 \
    --actionable-only \
    --settle 20 \
    --state-file "$STATE_FILE" \
    --interval 60 <<'MSG_END'
PR #151 has new review activity. Fetch the latest review state and resolve the actionable findings on the PR. Then summarise the round here in one or two lines -- which findings you resolved and what changed -- and do not post that summary as a PR comment. Save a longer message for the review passing, the loop being blocked, or a decision that needs the user.
MSG_END
```

Before the first watched push or review trigger in the delivery loop, seed an
owner-specific state file from the current complete PR snapshot. Arm the forever
Watch with that exact file and confirm it is live before taking the watched action.
Set `--timeout 0` on both sides of the `--` command separator: the first disables
the Watch supervisor's per-cycle deadline, while the second disables the bundled
waiter's own default six-hour deadline. GitHub request timeouts remain bounded inside
the waiter. A nonzero timeout at either layer is for a Watch whose lack of an event
by that deadline is itself reportable.
After the Watch starts, never reseed or replace its state between rounds: a later
event may already exist, and turning it into the new baseline silently drops it.
The forever Watch promotes each delivered batch and compares the next cycle against
that durable pre-event snapshot, including activity that landed while the Agent
follow-up was running.

Use `--catch-up` only when deliberately processing historical activity. It is
not a substitute for the pre-action baseline in a review loop. Catch-up and
explicit `--since-*-id` cursors replay requested verdicts as ordinary activity,
even with `--coalesce-success`; normal monitoring still defers half-success.

Prefer `--actionable-only` for review loops. Without it the waiter wakes the Agent
for every comment on the PR, including the `@codex review` triggers the loop itself
posts and the bodyless `COMMENTED` review envelope GitHub wraps around inline
comments. With it the waiter still reports inline review comments, reviews carrying
a verdict or a body, the Codex pass reaction, and merged/closed transitions — which
is everything the review loop needs to make progress or close out.

Narrow it further with `--ignore-author <login>` and `--ignore-comment-pattern <regex>`
(both repeatable). Filtered items still advance the cursors, so they are examined
once and never re-reported. These filters suppress review/comment payloads, not
review-thread status. A thread becoming unresolved or resolved remains an
independent wake signal because thread state is a separate mutable resource and
may later be changed by a different actor.

A review can stall after Codex picks it up: its summary keeps saying "running"
and GitHub emits nothing more, so a loop waiting for the verdict would stay silent.
`wait_pr.py --pr` therefore reports `Codex review stalled` when the summary of an
open, ready PR has shown the current head's review running for
`--review-stall-minutes` (default 30; `0` disables) with no Codex answer naming
that head since (a review of its commit, or a verdict comment for it). The clock
starts at the latest of the summary's last update, a standalone `@codex review`
request, and when the watch saw the head become reviewable (pushed, reopened, or
marked ready). A re-request therefore restarts it, and one left unanswered is
reported a window later. A head Codex never started on stays the post-push pickup
check of `pr-delivery-loop`. The report rides the
same staged delivery as any other event. Only a non-default window is part of the
watch identity, so existing state files keep working.

`--settle <seconds>` is worth setting on any review loop. A bot review arrives as a
burst of inline comments plus an envelope, so the poll that happens to catch the
first fragment would otherwise report it alone and the rest would arrive as a second
event. With `--settle` the waiter re-polls until the set stops growing (at most three
extra polls) and reports the whole batch as one event, which is one Agent turn
instead of several. 20 seconds is a reasonable starting point. The window never runs
past `--timeout`: settling is skipped unless both the wait and a full re-poll fit in
what is left of the deadline, so a batch already worth a turn is reported rather than
lost to the timeout kill. Keep `--settle` well under `--timeout`.

Catch up on existing activity first:

```bash
STATE_FILE="$HOME/.avibe/state/watch-cursors/pr-151-catch-up.json"
vibe watch add \
  --name 'Catch up PR 151 reviews' \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe \
    --pr 151 \
    --state-file "$STATE_FILE" \
    --catch-up <<'MSG_END'
PR #151 already has review activity. Fetch the latest review state and resolve the actionable findings on the PR. Then summarise the round here in one or two lines -- which findings you resolved and what changed -- and do not post that summary as a PR comment. Save a longer message for the review passing, the loop being blocked, or a decision that needs the user.
MSG_END
```

Stay armed for future activity:

```bash
STATE_FILE="$HOME/.avibe/state/watch-cursors/pr-151-forever.json"
uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
  --repo avibe-bot/avibe --pr 151 --state-file "$STATE_FILE" --seed-state

vibe watch add \
  --name 'Monitor PR 151 reviews' \
  --forever \
  --timeout 0 \
  --lifetime-timeout 0 \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe \
    --pr 151 \
    --actionable-only \
    --settle 20 \
    --state-file "$STATE_FILE" \
    --interval 60 \
    --timeout 0 <<'MSG_END'
PR #151 has new review activity. Fetch the latest review state and resolve the actionable findings on the PR. Then summarise the round here in one or two lines -- which findings you resolved and what changed -- and do not post that summary as a PR comment. Save a longer message for the review passing, the loop being blocked, or a decision that needs the user.
MSG_END
```

Always pass `--state-file` to a `--forever` watch. Each cycle is a fresh waiter
process, so without it the next cycle re-snapshots the PR as its baseline and
anything that arrived between the previous cycle's exit and that snapshot is lost.
The file carries the resolved GitHub login and the complete mutable PR baseline
forward. PR cycles reread complete review/comment/thread collections because
edits, deletions, and thread-resolution changes are wake-worthy state.
For an ordinary wait, that normalized complete snapshot is the single wake/no-wake
decision. Numeric cursors, fingerprints, and the thread map only describe a detected
change; they cannot wake independently. `--catch-up` and explicit `--since-*-id`
flags are the deliberate replay modes and therefore remain cursor-driven. A legacy
state file with cursors but no complete snapshot is rejected until it is deliberately
caught up or reseeded, rather than silently absorbing mutable changes.
The login is reused only while the token still fingerprints to the account it was
resolved for. Explicit cursor flags still request a replay from that cursor, while
the complete PR collections remain the source of truth for edits and removals. The
state also records the last observed PR head, review/comment fingerprints, and every
review-thread resolution state, so a pushed head, edited object, deletion, or thread
transition is activity even when no new numeric ID exists. Cursors that cover a reported event are not committed by the
cycle that reports it. A waiter cannot observe its own delivery — `vibe watch` reads
its stdout only after the process exits — so those cursors are staged under `pending`
while the committed ones stay before the event, together with the rendered report
and the value of
`AVIBE_WATCH_LAST_DELIVERY` the cycle started from. That variable is when this watch
last had a report durably queued, stamped in the same transaction as the follow-up, so
any later cycle that reads a *different* value knows the report was delivered and
promotes the staged cursors. An unchanged value means it may never have been queued,
so they are dropped and the event is reported again: at-least-once, costing one
repeated Agent turn instead of losing the activity for good. Comparing a durable stamp
rather than consuming a one-shot acknowledgement is what makes this correct across a
service restart, and for a `once` watch, whose one report is followed by no cycle at
all until the user resumes it. A manual run has no supervisor, and there printing *is*
the delivery, so it commits straight after reporting. Progress made by filtering — new
activity that was deliberately not reported — commits immediately either way, since
there is no delivery to wait for. Three state-file errors abort the waiter rather than warning —
a path that cannot be written to (checked before the first poll), a path already owned
by another watch, and an existing file whose cursors cannot be read — each exiting `1`
(stopping a `once` watch, or retrying with backoff in `--forever`) rather than polling
without the cursors it was asked to keep or clobbering another watch's. A corrupt or unrecognised state file is left
exactly as found: re-baselining from the current PR would skip everything that
arrived after the cursor it did hold and then overwrite the only evidence of how far
the watch had got. An empty file is the one exception, since it is a claim caught
between its exclusive create and its first write and never held a cursor at all.

Ownership is claimed, not assumed. A missing state file is created before the first
poll holding nothing but the identity it belongs to, so two watches started together
cannot both see an unowned path; the one that loses that exclusive create reads the
winner's claim and stops. Ownership is re-checked before every replacement as well,
because the loser of a microsecond-wide race has already passed the startup check.
Identity is the repo, the PR, and the options that decide what the watch reports
(`--actionable-only`, `--coalesce-success`, `--ignore-author`, `--ignore-comment-pattern`,
`--include-self-comments`, `--new-prs`) — two watches on the same PR that report
different things cannot share cursors either, because the filtered one advances past
events the other never reported. Pacing options such as `--interval` and `--settle`
are not part of it. When `vibe watch` runs the cycle it also names the watch in
`AVIBE_WATCH_ID`, and the waiter records it as the owner, so even two watches
configured identically down to the last filter are kept apart; a manual run has no
id and adopts whatever it finds -- and a managed watch that starts on a file with no
owner, from a manual run or an older version, stamps itself on it before polling,
because an owner that is absent fits every watch and two of them would share the
path. That decision is read-then-write, so it is taken under a `<state-file>.lock`
sidecar; the lock lives beside the state file rather than on it, since the state file
is replaced rather than rewritten. Give each watch its own state file.

Arguments are validated before any of this: a rejected `--ignore-comment-pattern` or
a missing token exits `2` without claiming the path, so the corrected re-run is not
refused as a different watch's state.

GitHub-specific notes:

- `--catch-up` reports activity that already exists at startup, and overrides saved
  cursors when a state file is present; an explicit `--since-*-id` still wins
- without `--catch-up` or a `--state-file`, the waiter snapshots current PR activity as the baseline
- an authenticated PR, Actions, or issue waiter that hits a primary limit waits for
  the reset plus jitter. Secondary limits honor `Retry-After` and back off on
  repeats. Missing or unusable timing defaults to one minute; one wait is at most
  65 minutes and cannot extend `--timeout`. Neither case changes identity or
  advances the cursor. An ordinary permission refusal still stops the waiter.
- polling is cheap by design: mutable review/comment collections are fetched in full
  so edits and deletions remain observable, reactions are filtered server-side with
  `content=+1`, and unchanged pages revalidate to `304`, which GitHub does not charge
  against the rate limit — an idle watch can poll for hours for free
- a Codex verdict arrives in more than one shape: findings as a review with inline
  comments, and a pass as a PR-body `+1` reaction or PR conversation comment. Pass reactions remain visible
  even when `--event-limit` is reached (or are retained for the paired candidate
  in `--coalesce-success` mode). A predicate keyed to reviews alone never sees
  a pass. Whether evidence *counts* — bot author, clean-pass phrase, reviewed SHA,
  and a reaction's stricter epoch qualification — remains the follow-up Agent's
  responsibility, not a merge decision encoded in the waiter
- PR activity also includes lifecycle changes on the PR itself, for example draft/ready, closed, reopened, or merged transitions
- a changed PR head is reported as activity so a new push cannot leave the review
  loop asleep
- self-authored comments are ignored by default when the current authenticated GitHub user can be resolved; pass `--include-self-comments` to keep them
- authentication is preferred; unauthenticated polling is slower and more fragile
- a waiter that finds no GitHub token on macOS may be running in an Avibe outside the user's desktop session, where the GitHub CLI's Keychain token is out of reach; check `vibe doctor` for a login-session warning before asking anyone to run `gh auth login`

New PRs in a repository:

```bash
STATE_FILE="$HOME/.avibe/state/watch-cursors/new-prs-avibe.json"
uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
  --repo avibe-bot/avibe --new-prs --state-file "$STATE_FILE" --seed-state

vibe watch add \
  --name 'Watch new PRs' \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe \
    --new-prs \
    --state-file "$STATE_FILE" \
    --interval 60 <<'MSG_END'
The repository has new pull requests. Review the new PRs and continue as needed.
MSG_END
```

New issues or issue comments:

```bash
uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_issue.py" --repo avibe-bot/avibe --new-issues --interval 60
uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_issue.py" --repo avibe-bot/avibe --issue 157 --interval 60
```

Standalone GitHub Actions for a pushed commit that is not being monitored through a PR:

```bash
vibe watch add \
  --name 'Watch CI' \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_action.py" \
    --repo cyhhao/sub2api \
    --branch main \
    --sha "$HEAD_SHA" \
    --workflow CI \
    --workflow "Security Scan" \
    --interval 60 <<'MSG_END'
GitHub Actions failed. Inspect the result below and fix the failures. Then summarise the round here in one or two lines -- what failed and what you changed. Save a longer message for the build going green, the loop being blocked, or a decision that needs the user.
MSG_END
```

For a merge gate, omit `--only-on-failure`: a successful exact-head build must
wake the Agent so it can perform the final gate and close out the watch. Use
`--only-on-failure` only when a green result intentionally needs no follow-up;
that mode exits `64` with the no-event marker and records the summary in the
Avibe watch log instead of creating an Agent turn.

## Practical Advice

- Keep messages action-oriented. Tell the next turn what to do with the waiter result.
- In a fix loop, have every round report itself in one or two lines. The user is
  watching a loop they cannot see inside: with no per-round summary all they get is a
  stream of tool activity, and no way to tell a converging PR from one that is
  thrashing on the same finding. Name the findings resolved and what changed, not a
  diff walkthrough — the detail is already in the commit and on the PR. Keep it in the
  conversation only; re-posting the same summary as a PR comment adds noise to the
  review the bot is reading. Save a longer, user-facing message for the outcomes a
  human has to act on: the review passed, the loop is blocked, or a decision has to be
  made. A reply containing only a `<silent>...</silent>` block sends nothing at all, so
  keep that for cycles that genuinely produced nothing worth reading — a re-poll that
  found no new findings — not for the rounds that did the work.
- If this is the first time using `vibe watch add`, read `vibe watch add --help` first; the help text explains both argument syntax and runtime behavior such as how `--message` and waiter stdout become the follow-up Agent Run input.
- Prefer `vibe watch` over ad-hoc detached shells when the wait should survive the current turn cleanly.
- Treat GitHub as just one example waiter, not the main point of the skill.
- If a watch is no longer useful, remove it instead of leaving stale background work behind.
