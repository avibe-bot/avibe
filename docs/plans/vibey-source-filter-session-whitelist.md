# Information cocoon: session whitelist (design proposal)

Status: **proposed** (design only; no backend or production UI changes yet).
Related: [`vibey-source-filter-hooks.md`](vibey-source-filter-hooks.md), design frames in `ui/design/frames/settings/source-filter-whitelist.design.tsx`.

## Problem

Today, turning on **Settings › Experimental › Information cocoon** affects every Vibey session on the machine. Because hook scripts replace model-native search and may call models on `web_search`, `web_fetch`, `read`, and `bash`, leaving it on globally slows everyday sessions. The owner wants to search sessions and check specific ones so only targeted sessions enter the information cocoon while all other sessions behave normally.

## Recommended design

### 1. Switch and scope model

- Keep the existing **Use information cocoon** master switch (`ToggleSwitch`) and persistent usage note + guide link (still visible when off).
- When the master switch is **on**, show a **Scope** panel between the switch card and the **Scripts** card:
  - **Scope control (`SegmentedRadio`)**: **Selected sessions** (whitelist) vs **All sessions**.
  - **Selected sessions** (recommended default for newly enabled installs): shows a summary of currently whitelisted sessions (count, per-session row with quick remove) and a **Choose sessions** button that opens the session picker.
  - **All sessions**: preserves the existing global behavior for testing or upgraded installs.
- **Turning the master switch off** pauses the feature for every session while **remembering** the chosen scope and whitelisted session IDs, so re-enabling does not force re-selection. A subtle note on the off state says how many sessions are remembered when any exist.
- **Experimental list row (`/settings/experimental`)**: replaces the bare `On` badge with a scope-aware status badge so the user can tell at a glance whether the cocoon is scoped:
  - Off: `Off`
  - On · Selected sessions (N > 0): `On · N sessions`
  - On · Selected sessions (0): `On · No sessions` (muted/warning)
  - On · All sessions: `On · All sessions`

### 2. Session search and multi-select picker

- Clicking **Choose sessions** opens a shared `DialogContent` (`mobileSheetHeight="tall"`): a centered modal (`560px`) on desktop and a full-height (`90dvh`) bottom sheet on phones.
- **Search targets sessions, not Agents or Projects.** The search box filters sessions by title or exact/prefix `session_id` (so pasting a session ID always finds the exact session).
- **Whitelist identity binds to immutable `session_id`**, never the mutable title. Renaming a session keeps it in the whitelist and reflects its latest title in the summary.
- **Disambiguating same-title sessions:** each row displays:
  1. Session title (or `Untitled session` when untitled) plus a subtle source badge when applicable (`Bot`, `Background`, `Slack`, etc.).
  2. Secondary metadata line: `<project or channel/source> · <last active time> · <session_id>` (in monospace). Two sessions with identical titles in different projects or times are immediately distinguishable.
- **Multi-select & cancellation:**
  - When the search field is empty, already-selected sessions appear in a pinned **Selected (N)** group above **Recent Vibey sessions**, so unchecking never requires scrolling through history.
  - Typing a query preserves prior checks across searches. The footer shows the live selection count (`N selected`), an optional clear control, and **Cancel** / **Save**.
  - **No results:** shows a clear empty state with a **Clear search** action while keeping existing selections intact.
- **Empty whitelist (0 selected):** shows a clear notice inside the Scope panel that no sessions are currently affected and offers a direct **Choose sessions** button.

### 3. Session types and backend boundaries

Information cocoon hooks run **only inside the Vibey backend** (`web_search`/`web_fetch` via Model Hub `TurnHostedTools`, `read`/`bash` via `modules/agents/vibey/source_filter.py`). Non-Vibey backends (`Claude Code`, `Codex`, `OpenCode`, `Antigravity`) do not run these hooks.

| Session type | Proposed behavior in picker & whitelist |
| --- | --- |
| **Foreground Vibey sessions** (Web projects & Vibey IM chats) | Listed by default; checkable. IM chats show platform + channel context instead of project name. |
| **Bot fixed sessions** (`ses_<handle>`, e.g. `ses_main`) | **Proposed:** included when backed by Vibey and marked with a `Bot` badge, so the owner can explicitly include or avoid a Bot without guessing. Non-Vibey Bots are non-selectable. |
| **Background sessions** (`visibility='background'`) | **Proposed:** hidden from the default list to prevent sub-agent noise; reachable via a footer toggle (**Include background sessions**, off by default) or direct `session_id` search, marked `Background`. |
| **Non-Vibey sessions** (`Claude Code`, `Codex`, `OpenCode`, `Antigravity`) | Excluded from the default list. If matched during search, shown in a dimmed **Not supported (non-Vibey)** section with disabled checkboxes and a badge naming the backend (`Claude Code · Vibey only`), so the user understands why it cannot be selected and is never misled into thinking hooks apply. |
| **Archived / unavailable whitelisted sessions** | Kept visible in the selected summary with an `Archived` / `Unavailable` badge and a one-click remove button; ignored at runtime. |

### 4. Runtime semantics (proposed contracts marked explicitly)

- **Next-turn boundary (existing):** changing the switch, scope, or selected sessions never interrupts or alters a running turn; each session freezes its effective state at the start of its next turn.
- **Exact affected set:**
  - Off → no session is affected.
  - On + Selected (N > 0) → only those N Vibey sessions enter the cocoon on their next turn; all other sessions behave normally.
  - On + Selected (0) → **proposed:** no session is affected (never falls back to global).
  - On + All sessions → all Vibey sessions enter the cocoon on their next turn.
- **New & derived sessions (proposed):** in **Selected sessions** mode, newly created sessions, forked sessions, and background child sessions spawned from a whitelisted session are **not** automatically added to the whitelist.
- **Migration & compatibility (proposed):** keep `model_hub.hosted_tools.web_search.source_filter: bool` as the master switch and add additive scope + session ID list fields. Existing installs with `source_filter: true` and no scope field read as `scope = "all"` so current behavior does not break silently; newly enabled installs default to `scope = "selected"`. Malformed new fields degrade safely without blocking startup.
- **Non-goals (unchanged):** no domain/source allowlist, no per-session script directory or scripts, no per-tool toggles, no new model picker. Existing `~/.avibe/hooks/source_filter/` folder copy and six clickable Editor script links stay intact.

## Open decisions (minimal)

1. **Keep the "All sessions" mode, or whitelist-only?** Recommended: keep `Selected sessions` / `All sessions` so existing global configs migrate without surprise and full-machine testing stays one click away; default newly enabled setups to `Selected sessions`.
2. **Allow Vibey Bot fixed sessions in the whitelist?** Recommended: yes (clearly badged `Bot`); easy to hide if the owner wants the whitelist limited to ordinary project/IM sessions.
3. **Default scope on first enable (when no prior global switch was on):** recommended `Selected sessions` (0 selected until the owner picks sessions, affecting nothing prematurely).
