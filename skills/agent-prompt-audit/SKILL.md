---
name: agent-prompt-audit
slug: agent-prompt-audit
description: Audit and improve the prompt surface of Avibe Agents across backends (Claude, Codex/GPT, OpenCode) — global and project rules, Agent system prompts, Skills, delegation briefs, and Task and Watch messages — using real run evidence. Use when an Agent misbehaves (stalls, over-asks, over-reaches, ignores or over-applies a rule), after a model or backend change, or when the user asks to review, clean up, or tighten prompts.
version: 0.1.4
---

# Agent Prompt Audit

Verify strict empirical run evidence across Avibe's prompt surface, isolate the text driving user-visible misbehavior on the active backend and model, and propose the minimal surgical fix (apply edits only when asked; a clean surface is valid).

## Core Principles

- **Evidence over reading:** Trace real transcripts and user corrections (`git blame` for history); unbacked observations are flags, not fixes.
- **Context stays; stale constraints earn space:** Keep environment facts, contracts, ownership, safe-sequence scripts, active failure guards, and autonomy bounds.
- **State intent and reason, not pressure:** Replace bare caps, `MUST/NEVER`, rigid formats, and model fossils with clear scope and rationale.
- **Every stop needs an exit:** Fix lifecycle gaps—stalled stops, over-asking on reversible steps, unbounded retries, missing waiters/exits, vague delegation briefs, result-free "done" reports, and Tasks/Watches repeating loaded rules.
- **One home per rule:** Scrutinize always-loaded/recurring text; remove conflicting duplicates; keep long procedures in on-demand Skills and `references/`.
- **Cross-backend portability:** GPT/Codex take bare prohibitions literally (add scope/exits); Claude tends to over-reach (add scope bounds/done criteria); avoid dangling backend tool names.
- **Removals are hypotheses:** Propose a scratch before/after probe (same backend, model, effort, pre-failure context) rather than asking the model if it needs a rule.

## Entry CLI & On-Demand Reference

Inspect live state directly:
- Composition & agents: `vibe debug prompt export --format json --context-file <file>`, `vibe agent show <name>`, `vibe agent update <name> --system-prompt-file <file>`
- Runs, Tasks & Watches: `vibe runs show <id>`, `vibe task list --session-id <session>`, `vibe watch list --session-id <session>`, `vibe data query --sql-file <file>`

Read [Surface map, evidence queries, and symptom guide](references/surface-and-evidence.md) for the full layer table, backend config paths, SQLite evidence queries, delegation/letter rules, and the symptom-to-cause table.

## Report

Lead with counts and up to three top findings (zero is valid). Per finding include: location, redacted evidence excerpt, violated principle on that target, confidence (`high`/`medium`/`low`, once), and concrete diff or update command. State audit limits once.
