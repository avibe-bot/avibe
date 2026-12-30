---
name: agent-prompt-audit
slug: agent-prompt-audit
description: Audit and improve the prompt surface of Avibe Agents across backends (Claude, Codex/GPT, OpenCode) — global and project rules, Agent system prompts, Skills, delegation briefs, and Task and Watch messages — using real run evidence. Use when an Agent misbehaves (stalls, over-asks, over-reaches, ignores or over-applies a rule), after a model or backend change, or when the user asks to review, clean up, or tighten prompts.
version: 0.1.4
---

# Agent Prompt Audit

Verify strict empirical run evidence across Avibe's prompt surface, isolate the text driving user-visible misbehavior on the backend and model that actually ran it, and propose the minimal surgical fix (apply edits only when asked; a clean surface is valid).

## Core Principles

- **Evidence over reading:** Trace real transcripts and user corrections (`git blame` for history); unbacked observations are flags, not fixes.
- **Context stays; stale constraints earn space:** Keep environment facts, contracts, ownership, exact scripts where one sequence is safe (destructive commands, auth, merge gates, key custody), prohibitions against failures that still reproduce, and autonomy bounds.
- **State intent and reason, not pressure:** Give clear scope and rationale in place of rigid formats, model fossils, and caps, `MUST/NEVER`, or emphasis without a reason.
- **Every stop needs an exit:** Fix lifecycle gaps—stalled stops, over-asking on reversible steps, unbounded retries, missing waiters/exits, vague delegation briefs, result-free "done" reports, and Tasks/Watches repeating loaded rules.
- **One home per rule:** Scrutinize always-loaded/recurring text. Where duplicates disagree, keep the mechanism in one place and a principle or pointer elsewhere; agreeing fallbacks are fine. Keep long procedures in on-demand Skills and `references/`.
- **Cross-backend portability:** GPT/Codex take bare prohibitions literally (add scope/exits); Claude tends to over-reach (add scope bounds/done criteria); avoid dangling backend tool names. Take model-specific behavior from the vendor's current docs, and lower confidence when you cannot reach them.
- **Removals are hypotheses:** Propose a scratch before/after probe (same backend, model, effort, pre-failure context) rather than asking the model if it needs a rule.

## Entry CLI & On-Demand Reference

Inspect live state directly:
- Composition & agents: `vibe debug prompt export --format json --context-file <file>`, `vibe agent show <name>`
- Runs, Tasks & Watches: `vibe runs show <id>`, `vibe task list --session-id <session>`, `vibe watch list --session-id <session>`, `vibe data query --sql-file <file>`

Keep evidence to the Session the user reported, plus any others they point to; a channel's `scope_id` can hold other people's threads.

Before querying evidence or naming a layer, read [Surface map, evidence queries, and symptom guide](references/surface-and-evidence.md).

Only when asked to apply changes: `vibe agent update <name> --system-prompt-file <file>`.

## Report

Open with counts and up to three findings that matter most; zero findings is a valid report. For each
finding: location, the redacted evidence excerpt, which idea above it violates and why
on which target, confidence (high: reproduced in transcripts or documented;
medium: consistent known behavior; low: heuristic, flag only), and the
proposed change — a file hunk, or a before/after payload plus the update
command for text stored in Avibe state. Rewrite rather than delete when the
concern is still live, and complete each removal across duplicates, tests, and
mirrors.

State each finding's confidence once and the audit's overall limits once.
Read-only checks, such as `--help` or reading a file, settle a doubt faster than flagging it.
