---
name: background-watch-hook
slug: background-watch-hook
description: Run durable `vibe watch` waits for PR reviews, CI, files or external signals, then resume the Agent in the right Session.
version: 0.20.8
---

# Background Watch Hook

Use `vibe watch` for a durable wait that resumes an Agent when an external event
arrives. The waiter detects events; the follow-up Agent verifies live state and
acts. A success candidate is not merge authorization.

## Contract and lifecycle

| Waiter exit | Meaning |
| --- | --- |
| `0` | One **new** reportable event; summary on stdout |
| `75` / retry code | Still waiting; no turn (one notice after 1h) |
| `64` + `avibe-watch: no-event` on stderr | Quiet cycle: end `once`, re-arm `--forever` |
| `65` + `avibe-watch: done` on stderr | End `--forever` cleanly; nonblank stdout is the last report |
| `124` / other error | `once`/job: notify & stop. `--forever`: retry with 30–300s backoff; notice at 3 failures |

Bare `64`/`65`, any `65` in `once`, missing cwd, and launch errors fail; `0`, marked
`64`, or a retry code (incl. `124`) resets the streak. A custom `--forever` waiter
ends itself with `echo 'Deploy done'; echo 'avibe-watch: done' >&2; exit 65`. Never
pipe a waiter (`| tee log` makes every exit `0`, a new event) or add `2>&1` (hides the
marker). Logs go to stderr. `--forever` waiters need a cursor: six events in 60s pause
the Watch. `--timeout` bounds a cycle (default 6h; `0` for PR loops),
`--lifetime-timeout` the Watch. Inspect with `vibe watch <list|show|update|pause|resume|remove>`,
read `vibe watch add --help`, and avoid detached shells.

## Session targeting

- Inside an Avibe-injected Agent shell, omitting the target continues this conversation.
- Use `--session-id <id>` only when resuming a different existing Agent Session.
- Use `--create-session --same-scope` for one visible sibling Session; use
  `--create-session-per-run --same-scope` for a separate visible Session per event.
- Use `--scope-id <scopes.id>` instead of `--same-scope` for an explicit scope.
- If `--cwd` is omitted, Avibe uses the command's current working directory.

## Preferred PR + CI watch

Use `--forever` and one owner-specific state file for the whole loop. Seed and
arm before the watched push/review trigger (for a new PR, right after creating
it) and keep the same Watch and cursor across rounds.

- `--workflow <exact-name>` (or `id:<workflow-id>` for duplicates) adds
  exact-head CI; repeat per required workflow. Verify the names: one that matches
  no workflow stays silent, it is never green. Omit `--sha` to follow pushes.
- Authenticated watches report merge-queue `ENQUEUED`, `DEQUEUED` (with reason),
  and `MERGED` (with merge commit/ref) across filters and coalescing. Keep the
  Watch through queue checks; only live `MERGED` readback closes out.
- `--coalesce-success --actionable-only` keeps half-success, review triggers,
  empty envelopes, pushes, and unresolved→resolved threads quiet, while reporting
  findings, CI failures, new/reopened threads, and one same-head success
  candidate. On merge it reports once and retires (`65`); an unmerged close
  reports first and retires once the next quiet poll confirms closure (reopened
  later: `vibe watch resume <id>`). Without `--notify-head`, an open head with no
  check or review after 45 minutes (or no Codex review where Codex wrote before)
  wakes you once per SHA. To hear another writer's pushes, add
  `--notify-head`. Give the seed and the Watch the same reporting flags
  (`--coalesce-success --actionable-only --notify-head` on **both**); if they
  differ, the Watch refuses the state file and fails.
- `--settle 20` batches review bursts (new CI failures bypass it). A running
  Codex review stuck for `--review-stall-minutes` (default 30, `0` disables)
  reports `Codex review stalled` each window; final gates belong to
  `pr-delivery-loop`.
- Set `--timeout 0` on both sides of the `--` command separator (six quiet hours
  is not a failure). Never reseed or replace its state between rounds; repair
  cursor errors with evidence preserved. Retryable GitHub errors keep waiting.

Run scripts from the loaded Skill directory, not a guessed installation path:

```bash
BACKGROUND_WATCH_HOOK_DIR="<directory containing the loaded SKILL.md>"
STATE_FILE="$HOME/.avibe/state/watch-cursors/pr-151-review.json"
BRANCH="$(gh pr view 151 --repo avibe-bot/avibe --json headRefName --jq .headRefName)"

uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
  --repo avibe-bot/avibe --pr 151 --branch "$BRANCH" \
  --workflow lint --coalesce-success --actionable-only \
  --state-file "$STATE_FILE" --seed-state

vibe watch add \
  --name 'Watch PR 151 review and CI' --forever --timeout 0 \
  --message-file - \
  -- \
  uv run --no-project "$BACKGROUND_WATCH_HOOK_DIR/scripts/wait_pr.py" \
    --repo avibe-bot/avibe --pr 151 --branch "$BRANCH" \
    --workflow lint --coalesce-success --actionable-only \
    --settle 20 --state-file "$STATE_FILE" --interval 60 --timeout 0 <<'MSG_END'
PR #151 has an event. Follow pr-delivery-loop; verify live gates, handle findings/errors, and keep half-success silent.
MSG_END
```

After confirming the seeded Watch is live, push or trigger review. While the
PR is open, end each round with exactly one live Watch per owner/PR/concern. After
merge or close do not re-arm; `vibe watch remove <id>` a CI-only, PR-only or custom
Watch, which may not end itself. The state file stages
reports until delivery acknowledgement, so an undelivered report may replay;
never discard it merely to avoid a duplicate.

## Other waits and troubleshooting

Use `wait_pr.py` without CI arguments for PR-only activity; use `wait_action.py`
for standalone Actions and `wait_issue.py` for issues. Do not combine `--new-prs`
with CI options. `--catch-up` and explicit cursors deliberately replay history,
not routine re-arming. Keep Watch messages short and action-oriented; reference
loaded policy rather than restating it on every fire.

[Detailed waiter reference](references/waiters.md) covers alternative commands,
filters, replay, authentication, and cursor/settle internals. Read it only for
those tasks or a concrete failure, not for routine PR monitoring.
