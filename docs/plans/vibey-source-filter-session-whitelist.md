# Information cocoon: session whitelist (design)

Status: **approved** (owner approved on 2026-11-29; direction, copy, and save contract confirmed by Product; ready for implementation, design-only PR with no backend or production UI changes).
Related: [`vibey-source-filter-hooks.md`](vibey-source-filter-hooks.md), design frames in `ui/design/frames/settings/source-filter-whitelist.design.tsx`.

## Problem

Today, turning on **Settings › Experimental › Information cocoon** affects every Vibey session on the machine. Because hook scripts replace model-native search and may call models on `web_search`, `web_fetch`, `read`, and `bash`, leaving it on globally slows everyday sessions. The owner wants to search sessions and check specific ones so only targeted sessions enter the information cocoon while all other sessions behave normally.

## Design

### 1. Switch, usage note, and scope model

- Keep the existing **Use information cocoon** master switch (`ToggleSwitch`), persistent usage note (still visible when off), and guide link.
- **Scoped usage note (confirmed copy in frame `copy` fixture for `settings.experimental.sourceFilter.usageNote`; moves to `src/i18n` on implementation):**
  > When on, the Vibey sessions it applies to use Avibe's search tools, and web_search, web_fetch, read and bash pass through your scripts first. Scripts may call a model and slow those sessions down, so turn it on only where you need it.
- When the master switch is **on**, show a **Scope** panel between the switch card and the **Scripts** card:
  - **Scope control (`SegmentedRadio`)**: **Selected sessions** (default on first enable) vs **All sessions**.
  - **Selected sessions**: shows a summary of currently selected sessions (count, per-session row with quick remove `×`) and a **Choose sessions** button that opens the session picker.
  - **All sessions**: preserves the existing global behavior for testing or upgraded installs.
- **Save behavior (confirmed):** the master switch, the **Selected sessions / All sessions** scope switch, and each summary row's `×` remove button **save immediately** (taking effect on each affected session's next turn). Inside the **Choose sessions** picker, check/uncheck changes stay staged as a draft until the user clicks **Save**; **Cancel** or closing leaves the saved selection unchanged.
- **Turning the master switch off** pauses the feature for every session while **remembering** the chosen scope and selected session IDs, so re-enabling does not force re-selection. A quiet note on the off state says how many selected sessions are remembered when any exist.
- **Experimental list row (`/settings/experimental`)**: replaces the bare `On` badge with a scope-aware status badge so the user can tell at a glance whether the cocoon is scoped:
  - Off: `Off` (covered by shipped `settings/source-filter/*`)
  - On · Selected sessions (N > 0): `On · N sessions`
  - On · Selected sessions (0): `On · No sessions` (warning)
  - On · All sessions: `On · All sessions`

### 2. Session search and multi-select picker

- Clicking **Choose sessions** opens a shared `DialogContent` (`mobileSheetHeight="tall"`): a centered modal (`max-w-xl`) on desktop and a full-height (`90dvh`) bottom sheet on phones.
- **Search targets sessions, not Agents or Projects.** The search box filters sessions by title or exact/prefix `session_id` (so pasting a session ID always finds the exact session).
- **Selection identity binds to immutable `session_id`**, never the mutable title. Renaming a session keeps it selected and reflects its latest title in the summary.
- **Disambiguating same-title sessions:** each row displays:
  1. Session title (or `Untitled session` when untitled) plus a subtle source badge when applicable (`Bot`, `Background`, `Archived`, etc.).
  2. Secondary metadata line: `<project or channel/source> · <last active time>` followed by `<session_id>` in monospace. Two sessions with identical titles in different projects or times are immediately distinguishable.
- **Multi-select, clear, and empty states:**
  - When the search field is empty, already-selected sessions appear in a pinned **Selected (N)** group above **Recent Vibey sessions**, with a **Clear all** action in the **Selected (N)** group header so unchecking never requires scrolling through history.
  - Typing a query preserves prior checks across searches. The footer shows the **Include background sessions** toggle, the live selection count (`N selected`), and **Cancel** / **Save**.
  - **No results:** shows a clear empty state with a **Clear search** action while noting that already selected sessions stay checked.
  - **Zero selection (empty list):** shows a single quiet inline row inside the Scope panel — title only (**"No sessions selected yet, so nothing changes"**) plus a single primary **Choose sessions** button, with no extra description (the header's secondary choose button is hidden while empty to avoid duplicate actions).

### 3. Session types and backend boundaries

Information cocoon hooks run **only inside the Vibey backend** (`web_search`/`web_fetch` via Model Hub `TurnHostedTools`, `read`/`bash` via `modules/agents/vibey/source_filter.py`). Non-Vibey backends (`Claude Code`, `Codex`, `OpenCode`, `Antigravity`) do not run these hooks.

| Session type | Behavior in picker & selected summary |
| --- | --- |
| **Foreground Vibey sessions** (Web projects & Vibey IM chats) | Listed by default; checkable. IM chats show platform + channel context instead of project name. |
| **Bot fixed sessions** (`ses_<handle>`, e.g. `ses_main`) | Included when backed by Vibey (confirmed by Product) and marked with a `Bot` badge. Non-Vibey Bots are non-selectable. |
| **Background sessions** (`visibility='background'`) | Hidden from the default list to prevent sub-agent noise; reachable via the footer toggle (**Include background sessions**, off by default) or direct `session_id` search, marked `Background`. |
| **Non-Vibey sessions** (`Claude Code`, `Codex`, `OpenCode`, `Antigravity`) | Excluded from the default list. If matched during search, shown in a dimmed **Not supported · non-Vibey** section with disabled checkboxes and a badge naming the backend (`Claude Code · Vibey only`), so the user understands why it cannot be selected and is never misled into thinking hooks apply. |
| **Archived / unavailable selected sessions** | Kept visible in the selected summary with an `Archived` (framed in `desktop-selected`) or `Unavailable` (implementation-time fallback when a stored ID can no longer be resolved) badge and a one-click `×` remove button; ignored at runtime. |
| **Selected session whose backend is no longer Vibey** | Implementation-time defensive fallback (Avibe locks session backends via `SessionBackendLockedError`, so not an ordinary path): shown muted in the summary as `<Backend> · inactive` with a `×` remove button and ignored at runtime. |

### 4. Runtime semantics (proposed backend contracts marked explicitly)

- **Next-turn boundary (existing):** changing the switch, scope, or selected sessions never interrupts or alters a running turn; each session freezes its effective state at the start of its next turn.
- **Exact affected set:**
  - Off → no session is affected.
  - On + Selected (N > 0) → only those N active Vibey sessions enter the cocoon on their next turn; all other sessions behave normally.
  - On + Selected (0) → no session is affected (never falls back to global).
  - On + All sessions → all Vibey sessions enter the cocoon on their next turn.
- **New & derived sessions (proposed):** in **Selected sessions** mode, newly created sessions, forked sessions, and background child sessions spawned from a selected session are **not** automatically added.
- **Migration & compatibility (proposed):** keep `model_hub.hosted_tools.web_search.source_filter: bool` as the master switch and add additive scope + session ID list fields. Existing installs with `source_filter: true` and no scope field read as `scope = "all"` so current behavior does not break silently; newly enabled installs default to `scope = "selected"`. Malformed new fields degrade safely without blocking startup.
- **Non-goals (unchanged):** no domain/source allowlist, no per-session script directory or scripts, no per-tool toggles, no new model picker. Existing `~/.avibe/hooks/source_filter/` folder copy and six clickable Editor script links stay intact.

## Direction decisions (confirmed by Product, 2026-11-29)

1. Keep both **Selected sessions** and **All sessions** modes (seamless migration for existing global installs).
2. Allow Vibey **Bot fixed sessions** in the picker, clearly badged `Bot`.
3. Default newly enabled setups to **Selected sessions** (0 selected affects nothing until the owner chooses sessions, with a quiet inline notice so it never looks broken).
