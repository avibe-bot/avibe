# Agent Prompt Audit — Surface Map, Evidence Queries & Symptom Guide

On-demand reference for `skills/agent-prompt-audit/SKILL.md`. Read when resolving
prompt layers, querying run evidence, or mapping user symptoms to prompt defects.

## Where the surface lives

Verify against the current machine; these are starting points. Each backend
also reads its own native configuration — config directories moved by
environment variables (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, OpenCode's config
path), and native subagent definitions such as `.claude/agents/`,
`.codex/agents/`, or OpenCode agents — so resolve what the target backend
actually loads rather than assuming default paths.

| Layer | Where | How it changes |
| --- | --- | --- |
| Avibe runtime prompt | `vibe debug prompt export --format json` lists every source; `vibe debug prompt export --format json --context-file <file>` renders a composition from the inputs you supply (backend, Agent instructions, Skill directory, context), so it approximates the target only as well as those inputs match (history in the Avibe repo `core/prompts/`, if checked out) | Proposal to the Avibe repository |
| Global rules and native backend config | `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, Codex `developer_instructions` in `$CODEX_HOME/config.toml` (default `~/.codex`), OpenCode `instructions` in global or project `opencode.json[c]`, …; Vibey: `~/.avibe/AGENTS.md` plus every `AGENTS.md` / `CLAUDE.md` from `/` down to the working directory, loaded by Avibe; Antigravity: no Avibe load of those files, `agy` finds the workspace's own `AGENTS.md`, and Avibe adds only its generated per-Session rules under `~/.avibe/state/antigravity-rules/` | Edit the source if the file is generated or imports others |
| Project rules | nearest `AGENTS.md` / `CLAUDE.md` chain | The repository's own delivery process |
| Agent system prompt, model, effort | `vibe agent show <name>` | `vibe agent update <name> --system-prompt-file <file>` |
| Skills | user skill dirs (follow symlinks), Avibe `skills/`, project `.agents/skills/` | The directory's owner |
| Task and Watch messages (re-sent every fire) | `vibe task list --session-id <id>` / `vibe watch list --session-id <id>` (or `--global`) for ids, then `vibe task show <id>` / `vibe watch show <id>` for the full text | `vibe task update`, `vibe watch update` |
| Delegation briefs and callbacks | `agent_runs.message` / `result_text` | The prompt or Skill that writes them |

Only Skill descriptions on the first catalog page are loaded every turn;
later pages, `disable-model-invocation` Skills, Skill bodies, and references
load on demand. Project Skills in that catalog resolve from the target
Session's working directory, not yours, so read them from there.

## Finding evidence

Resolve the actual target (backend, model, effort) from the run record, not
the Agent's current definition. A Session's model and effort can change during
its life and ordinary IM turns have no run record, so treat the Session row as
the current setting and mark the target unconfirmed if it may have changed.
Attribute a symptom only to prompt text that existed when it ran. Each run's
`message` in `vibe runs show` snapshots what a Task or Watch actually
sent; file-owned text needs Git or release history matching the run;
Agent system prompts have no history. A long-lived Codex thread also keeps
earlier injected prompt snapshots in its native history, so text since removed
may still have been in view. Where the text may have changed since the run and
no history covers it, say the attribution is unconfirmed.

`vibe runs show <id>` gives one run's message, result, and delivery metadata;
`vibe data query` is read-only SQLite over `agent_sessions`, `agent_runs`, and
`messages`. Keep evidence to the Session the user reported, plus any others they point
to — a channel's `scope_id` can hold other people's threads; the user's
own corrections in `messages` are usually the sharpest evidence. For a
recurring Task or Watch, `vibe runs list --global --definition-id <id>` gathers its
fires across per-run Sessions. A stuck delegated turn stays `running`, so include
long-running rows when the complaint is a stall; ordinary IM turns have no
`agent_runs` row, so read that Session's messages instead. A delegated run can succeed while
its report never arrives. Check explicit return messages and `session_delegations`:
its sender is told once that a recipient is idle and owes an answer, unless
`no_reply` was set. An unanswered letter of the recipient's own defers that, and a
job, Watch, or one-time Task made after it took the letter in. `callback_status` and `callback_error` describe
failure notices, not a promised result. Two starting points, each run
with `vibe data query --sql-file <file>` (or `--sql-file -` for stdin):

```sql
-- The reported session and its current backend, model, and effort
select id, scope_id, agent_name, agent_backend, model, reasoning_effort, status
from agent_sessions where id = '<session>';

-- Recent failed, cancelled, or silent Agent runs in that session
select id, run_type, status, model, created_at
from agent_runs
where session_id = '<session>'
  and run_type in ('agent_run','scheduled','watch','webhook','task_escalation')
  and exit_code is null  -- command-backed Tasks record an exit code instead
  and (status in ('failed','canceled','cancelled')
       or (status in ('succeeded','completed') and coalesce(trim(result_text),'') = ''))
order by created_at desc;
```

Quote the minimum excerpt and redact secrets and unrelated private content.

A before/after probe spends the user's account and writes session state, so
propose it in the report unless the user asked for verification. A useful probe
reproduces the original conditions — same backend, model, and effort, and only
the context before the failing turn — rather than forking a session that
already holds the failure and its correction.

## From symptom to likely cause

User complaints map to recurring prompt defects. Treat these as leads to
check against the transcript, not verdicts.

| What the user sees | Where to look first |
| --- | --- |
| Agent stopped or went quiet mid-task | A "stop / wait / do not proceed" with no stated exit; "don't narrate" or "report only at the end"; a wait with no durable Watch or expiry meaning |
| Keeps asking for permission | "Ask before…" with no threshold separating reversible in-scope steps from irreversible or outward-facing ones |
| Did far more than asked | Autonomy with no scope bound or definition of done, most often on strong Claude models |
| Followed a rule where it made no sense | A bare prohibition with no reason or scope, most often on GPT/Codex; pressure language (caps, `MUST/NEVER`) |
| Behaves differently across Agents or backends | The same rule at different strengths in different layers; backend-specific tool names in shared text |
| Delegated work came back unusable | A brief missing goal, acceptance evidence, or report target; a callback or report that says "done" without the result |
| Recurring Task or Watch runs drift or repeat themselves | The fire message restates loaded rules, names finished work, or asks for output the recipient cannot act on |
| Stale commands, paths, or answers | Facts that no longer match the CLI or code; fossils like named-model workarounds or "now / no longer" phrasing |

## Report

Open with counts and up to three findings that matter most; zero findings is a valid report. For each
finding: location, the evidence excerpt, which idea above it violates and why
on which target, confidence (high: reproduced in transcripts or documented;
medium: consistent known behavior; low: heuristic, flag only), and the
proposed change — a file hunk, or a before/after payload plus the update
command for text stored in Avibe state. Rewrite rather than delete when the
concern is still live, and complete each removal across duplicates, tests, and
mirrors.

State each finding's confidence once and the audit's overall limits once;
repeating caveats in every paragraph buries the findings. Read-only checks,
such as `--help` or reading a file, settle a doubt faster than flagging it.
