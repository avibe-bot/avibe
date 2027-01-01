---
name: delegate-work
description: Shape work before handing it out, choose who does it and on which model, reasoning effort and speed, and see or switch an existing Session's settings. Use before starting a Session, splitting a job, or changing a model.
---

# Delegate Work

Settle the shape first, then who.

## Shape
- **DRI, Brooks's law, Conway's law.** One matter, one Session, end to end. Each split costs talk, and the seams between people become seams in the result.
- **Backbrief (Mission Command).** Hand over the intent, what is decided and why, the limits. Before it builds what others will live with, the owner of the work restates it, says who may see and do the new thing, and lists what is open. Start when both pictures match.
- **Chesterton's fence, Gall's law.** Find what already does this and grow it. A second road beside the old one is the expensive answer.
- **One-way and two-way doors.** What can be undone: the tests are enough, and the user has it the same day. What cannot (lost data, a leaked key, spent money): name the harm and whom it hits, then one reader of another family and the checks that would show it, side by side.
- **Management by exception.** A letter is a result, a danger, or a decision only the receiver can make. Whoever must approve each step becomes the work.

## Who
**Comparative advantage** picks the family, **Cynefin** the effort. What the user or your memory says about models comes first.
- **Claude**: product, UI, words people or models read. **GPT**: rigour, backend, security, no case skipped; stiff in UI and prose. **Gemini**: frontend, docs, tests, investigations, security and native reviews. Others: try them on something bounded.
- **low**: the answer is obvious once found. **medium, high**: clear spec. **high, xhigh**: design, unknown cause, review, security. **max**: hardest, and a wrong answer is expensive. A clearer brief beats more effort.
- `--speed fast` only while the user waits.

## Do it
- New: `vibe agent run --agent <agent> --project <name> --title '<job>' --model <model> --reasoning-effort <effort> --message-file - <<'MSG_END'`. It knows only what you write.
- Continue the Session that holds the context: `vibe send <session>`. A long, spent context: a fresh one with a good brief is cheaper. Each step reads the whole memory again; before unrelated new work of your own, `vibe session condense` shortens yours.
- See what there is: `vibe agent list`, `vibe agent models <agent>`, `vibe models list [--type image]`, `vibe models quota`. An Agent runs what its own list shows.
- Switch: `vibe session models --session-id <id>`, then `vibe session update --session-id <id> --model <m> --reasoning-effort <e>`. `applies_from` in the answer says when: Vibey at its next request, Claude Code and Codex at their next Turn.
- A Bot's model, and that of a Session the user talks in, is the user's choice.
- Images: `vibe models image --prompt '<text>'`; see its `--help`.
