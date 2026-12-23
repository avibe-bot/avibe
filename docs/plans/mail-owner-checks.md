# Owner decisions on peer mail

The private peer store already holds changed correspondents; only the web owner may decide. No CLI, Bot tool, activation, notification text, key replacement or UI here.

- Extend `mail_changes`, not the identity namespace. Keep placement through a question, replace it on reopening, throttle blocked send reminders and persist counts of actual state transitions. Select the chat using bounded index seeks, never by opening a held letter.
- Authorize direct owner reads and decisions in Web. Ask the controller only to validate one fresh directory entry on an independent client; never send answers to its socket. Fence reset, pairing, mailbox generation and the displayed facts again inside the writer. Offline refusal is local; offline undo removes only the block. Invalidate owner windows after commit without waking mail notices.
- Verify the seams missing from store tests: older reader/writer against the expanded schema; placement query plans and re-open/release counts; changed facts and interrupted pairings across a web click; delegated owners and Session smuggling at HTTP and SSE; the actual socket surface and controller thread during a pull. Use isolated homes, relay and helper doubles.

**Accepted limit (Product, 2026-12-23).** Only the owner may answer: on this machine, or signed in for exactly this Avibe. No command, tool or Session has a way to. But a program running with the owner's own rights on their computer, or a Show Page they open, could still answer in their place. The letters stay sealed until the yes, and no passkey is asked for, because a fence a local shell can imitate would only cost the owner a step. The same holds for the switch and for "Make a new key" (`mail-own-state.md`).
