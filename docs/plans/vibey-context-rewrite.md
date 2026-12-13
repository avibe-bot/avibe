# Vibey context rewriting

## System prompt contract

The editor needs the system string a Turn would actually send. The files and
catalogs on disk can already differ from a warm Session's selected prefix.
Changing only the snapshot would lose the edit at its next refresh. This part
therefore stores edits separately, applies them to every candidate and lists
**the result of the ordinary tier decision**, not the candidate by itself.
No route, switch, UI, conversation edit or new prompt copy is enabled here.

`await VibeyAgent.list_system_blocks(session_id, language=...)` is for trusted
controller callers under Owner authority. It reuses detached request preparation,
not dispatch, export or a provider call. The result has `blocks`, `overrides`
(including removals), and `inert_ids`. In order, concatenate every `text` with
**no delimiter** to get the exact selected `system`. `chars` counts code points;
`estimated_tokens` rounds UTF-8 bytes / 4 up per span, not a provider count.
`label` and `hint` are localized separately from the prompt. Built-in paths are
source labels, never paths to open. A person's `edit_text` is the payload, not
its framing. The renderer owns separators, file tags and the Agent heading.
Only rendered content is in the list; no tool schemas, input environment,
conversation, private reasoning or diagnostics. A mismatch fails the read
rather than guessing boundaries or affecting a Turn.

### Actual order and ownership

The first spans come from `modules/agents/vibey/prompt.py` and `instructions.py`.
Everything after them is in `core/prompt_registry.py` order, selected by
`core/system_prompt_injection.py`, `core/managed_skills.py` and `core/mcp_hub/prompt.py`.
A module ID maps directly to the registry's `core/prompts/<filename>` label.
All rows below are **built-in and locked** unless marked **person**.

| Stable ID(s), in order | When and what |
| --- | --- |
| `agent-identity`, `available-tools`, `coding-rules` | Always. Vibey for the built-in Agent, neutral otherwise; offered coding-tool snippets, shell and ripgrep rules, parallel calls, paths, instruction updates and final response (including `reply` if offered). |
| `instruction-contract` | Always. Opens project context, with precedence when files apply; without files the subtree rule and closing tag are together here. |
| `file:<absolute path>` **person** | One per included file: global Avibe home `AGENTS.md`, then root through cwd, including a Bot's own home instructions. First readable of `AGENTS.override.md`, `AGENTS.md`, `AGENTS.MD`, `CLAUDE.md`, `CLAUDE.MD` per directory; realpath deduplication, worktree shadowing and blank filtering apply. The shared 65,536-byte budget goes to global then nearest first. Truncation notice stays in the cut span; omitted files have no editable body. |
| `instruction-close` | After rendered files: any omitted-file notice and the closing tag. |
| `base-capabilities-intro`, `agent-working-principles` | Always. |
| `gpt-reporting-prompt` | Resolved model vendor is OpenAI. |
| `bot-identity-prompt`, `bot-memory-prompt`, `bot-main-prompt`, `bot-harness-prompt` | Bot Agent in its own directory, including forks. Main guidance only for the built-in Bot. Identity fields are part of the locked template. No automatic loading of memory directories. |
| `base-capabilities-body` | Always. |
| `skills-prompt` | Advertisable Skills page present. |
| `show-pages-prompt` | Always; guidance, not page contents. |
| `quick-replies-prompt` | Reply enhancements enabled and not WeChat. |
| `vault-routing-prompt` | `use-avibe-vault` is advertisable. |
| `harness-routing-prompt`, `harness-agents-prompt`, `projects-prompt` | Harness guidance for every Vibey Turn; roster only with enabled Agent or Bot rows; Projects only for Bots, including the empty-catalog sentence. These catalogs stay locked. |
| `project-context-prompt` | Always; project and history guidance. |
| `mcp-capabilities-prompt`, `mcp-pagination-prompt`, `mcp-catalog` **person**, `mcp-more-notice` | Enabled, healthy generated packages in scope. Only the first page's server rows form one editable block. Pagination and more only with a next page. |
| `skills-manual-prompt` | No advertised rows but at least one manual-only Skill. |
| `skills-catalog-heading`, `skills-pagination-prompt`, `skills-catalog` **person**, `skills-more-notice` | Advertisable resolved Skills for cwd and Project. Only the first page's rows form one editable block. Pagination and more only with a next page. No discovery sections for an empty list. |
| `session-title-prompt` | Web (`avibe` or `web`), not a Bot. |
| `agent-instructions` **person** | Nonempty custom instructions from the Agent record. |

For example the non-GPT Web test with quick replies, a roster and no files,
Skills, MCP or custom instructions has **13 locked spans** (3 + 1 + 9).
Counts are not a product constant. Vibey does not add the other backends'
snapshot wrappers, Codex modules, Session-start or fork-correction modules.

### Persistence and next Turn

`storage.prompt_overrides` offers `set_override(conn, session_id, block_id,
action, text=None)`, `clear_override(conn, session_id, block_id)` and
`list_overrides(conn, session_id)` inside the caller's transaction. Alembic
`20261213_0113` adds private `session_prompt_overrides` in `vibe.sqlite`:
primary key `(session_id, block_id)`, `action` (`replace` or `remove`), `text`
(NULL for removal), UTC `created_at`. No backfill. Downgrade drops these edits.
Set and clear require an active Vibey Session. A replacement is at most 65,536
UTF-8 bytes, an ID at most 8,192; malformed text and NULs are invalid. Hard
deletion releases rows; archive retains them. A fork copies the snapshot but
not the override rows: the missing marker refreshes a rewritten prefix before
the first child request. The table is not a generic data-query surface. Store reads for editing
are strict. For running or previewing a Turn, unreadable or missing storage
logs a warning without payloads and uses ordinary sources.

`candidate_prefix` substitutes only discovered personal sources before normal
rendering and file budgeting. Paths are keys, never instructions to read a new
file. A missing source leaves its stored row inert; reappearance at the same
ID reactivates it. File replacements must fit in full: an edit with insufficient
room is inert until it fits. The omission notice describes the file on disk,
never a fictitious remainder of an edit. Validate fit at save time and reject
new over-budget replacements with `limit`. Clearing follows the source again.
Edits never grant tool access or update discovery; a rewritten Skills list is
not attributed to the live Skills catalog. A nonempty edit set adds a tier-one
component covering the saved revisions and source presence. It participates in
prefix equality even for equal text. Its change or disappearance replaces the
whole snapshot on the next Turn, including pending updates. Without overrides
the on-disk schema, revision and request bytes stay unchanged. Existing tier
and fallback behavior still applies. A system change breaks prefix matching
through the conversation: estimate a fresh read of the whole context next
Turn. Earlier tool declarations may still match; remote billing is not known.

### Validation and remaining integration

`tests/test_vibey_system_blocks.py` checks master snapshot and detached request
bytes, saved warm spans, source changes, missing storage, migration both ways,
indexed lookup, private reads and transaction rollback. The next layer must
validate current block membership and limits, fence idle Sessions, check the
head, capture **the prior override set** for restore, and save overrides with
the new active base and automatic point in the same transaction. Do not expose
the store directly. Keep saving dormant until rollback and real-provider gates
are satisfied; see [restore points](vibey-restore-points.md).
