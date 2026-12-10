# Antigravity AGY content profile

Status: design agreed in the 2026-12-09 owner session; implementation starts on
the `avibe-bot/CLIProxyAPI` fork. Some open decisions are listed at the end.

## 1. Goal

Make an Antigravity **Gemini** request produced by this fork look like the
request an official Antigravity CLI (agy) **custom agent** sends, at the
content layer, not only at the envelope layer:

- the same system-prompt template and section order;
- downstream tools wrapped as MCP tools behind `call_mcp_tool`;
- user turns wrapped in `<USER_REQUEST>`;
- tool results carried as `role: "model"` function responses;
- no fabricated turns, timestamps, settings-change notices, or environment
  facts;
- a byte-stable prompt prefix across turns so upstream prefix caching keeps
  working.

Target shape is the **custom agent** captured from agy 1.5.25
(`requestType: custom_agent`, one lazy MCP tool). The built-in agent identity
(`You are Antigravity Agent, ...`) is explicitly **not** emulated.

Non-goals:

- emulating the built-in agent (15 built-in tools, default identity);
- providing artifact or background-messaging capabilities;
- changing Claude models on Antigravity;
- changing `web_search`, `image_gen`, or `countTokens` paths;
- changing `loadCodeAssist` or model discovery.

## 2. Evidence

- Isolated Lima VM capture of agy 1.5.25 running a custom agent with a single
  `read` MCP tool on `gemini-4-neon-high`:
  - UA `antigravity/cli/1.5.25 (...; cl=1036773067; auth_method=consumer)`;
  - `requestType: custom_agent`;
  - `requestId: custom_agent/<cascade>/<epoch_ms>/<trajectory>/<step>`;
  - `labels` with `trajectory_source: CORTEX_TRAJECTORY_SOURCE_CLI`;
  - positive `request.sessionId`;
  - system prompt sections and user-turn wrapper as quoted below;
  - tool result as a separate `role: "model"` content with
    `functionResponse: {id, name: "call_mcp_tool", response: {output}}`.
- The official Hub 2.39.0 `language_server` embeds the same template strings
  (`Each MCP server has a directory …`, `Artifacts are special markdown …`,
  `The USER's OS version is %s`) and the same default identity
  (`You are Antigravity Agent, ...`). The template is shared between Hub and
  CLI; the custom-agent shape replaces only the identity slot.
- CPA v8.1.12 already carries most of the envelope (labels, step numbering,
  label order) and the CLI identity/profile after Avibe patch 9.

## 2.1 Decision log

- 2026-12-09: full outer template; `<user_information>` omitted; no metadata
  time; no settings-change notice.
- 2026-12-09: `<USER_REQUEST>` wrapper kept; tool results use `role: model`
  and separate contents.
- 2026-12-09: built-in tools are `omit` by default; `client` is opt-in.
- 2026-12-11: both modes are retained; Avibe/Vibey uses `client`, so the
  captured built-ins are declared and an unknown call gets the agent loop's
  "Tool <name> is not available." result. `omit` remains the safe opt-out.
- 2026-12-09: `compact` tool catalog is the default.
- 2026-12-09: cascade/trajectory are derived deterministically under this
  profile.
- 2026-12-09: default built-in identity is not emulated; the custom-agent
  capture is the reference.
- 2026-12-09: maintain the content profile in a fork, not in the Avibe patch
  series.
- 2026-12-09: `<artifacts>` and `<messaging>` keep the captured text plus a
  "no artifacts / no background messaging" guardrail in `<System Prompt>`.
- 2026-12-09: the real-account smoke is deferred until the owner names an
  account and environment.
- 2026-12-09: the first fork build is `model-hub-engine-v8.1.12-2`.
- 2026-12-09: the fork syncs upstream continuously; release branches receive
  upstream tags through PRs, never rebases.
- 2026-12-10: CPA keeps the AGY content profile opt-in (default off) for the
  generic, upstreamable surface; Avibe's Model Hub gateway writes it by default
  for Antigravity. Default-off in Avibe would leave users on the Hub identity
  and exposed to account risk. An internal kill-switch marker remains for
  rollback/debugging. If the upstream accepts the profile, revisit making it
  the CPA default then; not before.
- 2026-12-09: patches 1-7 stay in `avibe/patches/model-hub-cpa-*` and are
  applied by the engine build manifest; the fork carries patches 8 and 9 plus
  the content profile. The engine source is the fork commit plus that patch
  list, not the fork commit alone.

## 3. Configuration

```yaml
oauth:
  providers:
    antigravity:
      client-profile: cli        # patch 9; required by content-profile
      content-profile: agy       # opt-in in CPA; Avibe writes it by default
      agy-mcp-server-name: tools # default tools
      agy-tool-catalog: compact  # compact (default) | off | full
      agy-user-information: off  # reserved; no values are rendered when off
```

Validation:

- `content-profile: agy` requires `client-profile: cli`; mismatched config
  fails validation.
- `content-profile: agy` applies only to Gemini-family Antigravity models.

Layering: CPA is the generic engine and keeps `content-profile` opt-in
(default `off`) and `client-profile` default `hub`, so an upstream user is never
forced into the AGY identity. Avibe's Model Hub gateway is the caller that
writes this block for every Antigravity source by default: leaving it off there
keeps users on the Hub identity, the shape this profile exists to avoid, so it
is not a user-facing choice. If the CPA upstream accepts the profile, revisit a
CPA-wide default; until then it stays opt-in. The marker
`<state-dir>/disable-antigravity-content-profile` is an emergency kill switch
only; a running engine reads it on its next config render/restart.
`agy-user-information` remains reserved and is not rendered.

## 4. Request transformation

Order (payload barrier): translator output -> envelope/profile -> content
adapter -> signature scrub/replay -> `FinalizePayloadDoc` -> serialize.

### 4.1 `systemInstruction`

One `role: "user"` part with the following sections, in this order:

1. `<System Prompt>` — the downstream agent prompt, plus CPA-owned lines:
   - disabled built-ins (omit mode only);
   - the `call_mcp_tool` calling convention;
   - the compact MCP tool reference;
   - the no-artifacts/no-background-messaging guardrail (open decision).
2. `<mcp_servers>` — generated list (`# tools`, `Eager:`, sorted tool names).
3. `<messaging>` — static text from the agy 1.5.25 template.
4. `<artifacts>` — static text from the template.
5. `<guidelines>` — static text.
6. `<communication_style>` — static text.

No `<user_information>` section: OS, workspace, app data directory,
conversation ID and artifact directory are **not fabricated**. If a future
customer passes trusted context, the renderer can be re-enabled behind
`agy-user-information`, but it stays off by default.

No `<ADDITIONAL_METADATA>` and no `<USER_SETTINGS_CHANGE>`: both are per-turn
dynamic values that would change history on replay and break prefix caching;
their omission is also behaviorally safer.

Template fixture:

- frozen from agy 1.5.25 (custom agent);
- hash pinned in a constant and asserted by a test;
- `AntigravityCLIVersion` / `AntigravityCLIChangelist` and the fixture move
  together in one change;
- upgrade procedure: re-capture a minimal custom-agent request in the isolated
  VM, diff the outer sections, update the fixture and UA constants, run the
  determinism/prefix tests.

### 4.2 Tools

Downstream tools are never sent as top-level declarations under this profile.

- `omit`: `request.tools` contains only the captured `call_mcp_tool`
  declaration.
- `client`: the five captured declarations (`send_message`, `call_mcp_tool`,
  `list_resources`, `read_resource`, `manage_task`) are copied verbatim; the
  downstream client must implement them or return a tool error. CPA never
  synthesizes a tool result.
- Downstream tools are documented in the `<System Prompt>` catalog and reached
  through `call_mcp_tool`.
- Server name: `agy-mcp-server-name` (default `tools`). Tool names are kept if
  they match `^[A-Za-z0-9_.-]{1,64}$`; otherwise a deterministic, ordered
  alias is allocated and stored in a session-scoped symbol table.
- Catalog (`compact`): one line per tool, sorted by name, signature + first
  sentence of description; object/array parameters are expanded one level;
  enums rendered as `"a"|"b"`. Caps: 64 tools, 200 chars per description,
  4096 chars total. `off` renders no catalog; `full` renders the complete
  JSON Schema.
- `<mcp_servers>` lists the same server and tools as `Eager`, sorted.

### 4.3 `contents`

User turns (role `user`, text parts only):

```
<USER_REQUEST>
{text}
</USER_REQUEST>
```

Non-text parts (images, files) stay as separate parts and are not wrapped.
The wrapper is not applied twice if the text already starts with
`<USER_REQUEST>`.

Model + tool turns:

- function call: `role: "model"`, part
  `functionCall {id, name: "call_mcp_tool", args: {Arguments, ServerName, ToolName}}`
  with its `thoughtSignature`; thought text follows the existing replay policy.
- tool result: `role: "model"`, a separate content with
  `functionResponse {id, name: "call_mcp_tool", response: {output}}`; no
  thoughtSignature on the response part.
- multiple calls/results keep their order and are not merged with user text.

History replay rewrites **all** prior turns to the same shape. The rewrite is
idempotent and depends only on the downstream history (tool name/args/id), not
on the current tool list.

### 4.4 Envelope

Patch 9 behavior is kept (CLI UA, `custom_agent`, requestId prefix,
`trajectory_source`, positive sessionId, maxOutputTokens, includeThoughts).

Under `content-profile: agy`, `cascade_id` and `trajectory_id` are derived
deterministically (UUIDv5 of `auth/homeScope/grant/session` plus `cascade` or
`trajectory`), reusing the existing strict-path helper. The sessionId stays
derived from the cascade hash. Restarting CPA does not change them; a
credential switch does (the cache is per credential).

`requestId` epoch/step and `last_step_index` still change per turn, matching
the native client. No dynamic value is embedded in the system prompt.

## 5. Response and history mapping

Upstream:

```json
{"functionCall": {"id":"call_x", "name":"call_mcp_tool",
  "args":{"ServerName":"tools","ToolName":"read","Arguments":{"path":"a.txt"}}}}
```

Downstream: the original tool call (`read`, `{"path":"a.txt"}`), preserving the
upstream `call_x` id. If the downstream protocol cannot carry the id, a
per-turn map restores it.

Downstream result: upstream `functionResponse` with
`response: {output: "<text>"}`. Structured results become compact JSON text;
errors stay in `output` (`"Error: ..."`). Unknown `ServerName`/`ToolName`
values are forwarded to the downstream client as the original tool call and
its error is wrapped back; CPA never invents a result.

Thinking/signature handling reuses the existing modules:

- `antigravity_reasoning_replay.go`
- `helps/antigravity_signature_scrub.go`
- Claude-side replay/display logic for cross-provider histories

The wrapper only preserves part ids, roles, and order so those policies can
decide what to replay or drop. No new signature rules and no synthetic turns.

## 6. Determinism and prefix caching

Invariants:

1. Same downstream bytes + same session state -> same upstream bytes.
2. Turn N+1's `systemInstruction` + `tools` + historical `contents` are
   byte-identical to turn N's, up to the new user turn.
3. No client-invisible turns.

Rules:

- no timestamps, counters, random IDs, or `os.Getwd()` in the prompt prefix;
- catalog and `<mcp_servers>` sorted and session-stable;
- aliases session-stable, not per-request;
- cascade/trajectory deterministic (section 4.4);
- existing payload order/serializer, no Go map iteration in the adapter;
- downstream contract: stable system prompt, stable tool list, stable session
  id; a changed workspace/tool set starts a new conversation.

The existing signature replay keeps its deterministic synthetic-ID behavior.

Tests:

- capture golden test (fixed clock/ids): body matches the capture modulo
  random IDs;
- determinism: two builds of the same input are identical;
- prefix stability: turn N vs N+1 prefix equality;
- restart: empty in-memory state still yields the same cascade/trajectory;
- alias stability across turns and tool-set changes;
- gating: hub, Claude, web_search, image_gen, countTokens unchanged;
- no synthetic function responses in the stream.

## 7. Fork and release policy

Fork: `avibe-bot/CLIProxyAPI` (created 2026-12-09).

Branches:

- `main`: upstream `main` plus the Avibe `upstream-sync` workflow commit.
- `avibe/v8.1.12`: release branch for the pinned engine base; patches 8 and 9
  plus the content profile. Patches 1-7 stay in `avibe/patches/` and are applied
  by the engine build, so the branch stays close to upstream.
- `feat/agy-content-profile`: feature branch off the release branch; merges
  into it after review.

Upstream sync:

- `.github/workflows/upstream-sync.yml` (fork `main`, commit `a7cfe9d`) runs
  daily and on demand; GitHub Actions must be enabled on the fork for the
  schedule to fire.
- It merges `router-for-me/CLIProxyAPI:main` into the fork `main` (merge, not
  rebase); a conflict fails the job and leaves the branch untouched.
- For release branches it opens a PR from a `sync/upstream-<tag>` branch when a
  newer upstream tag exists; the PR is merged only after CI and review.
- Release branches receive upstream by merge, never rebase. The content
  profile stays a small commit series so these merges stay tractable.
- When the engine moves to a newer upstream tag, a new release branch/tag is
  created; the old branch stays for the previous engine line.

Rules:

- upstream tags are merged, not rebased, into `avibe/v8.1.12`;
- patches 8 and 9 are still proposed upstream; if accepted, drop them from the
  fork;
- patches 1-7 are not commits on the fork; the engine manifest lists them in
  `build.patches` and the builder applies them to the fork checkout;
- the engine manifest source changes from `router-for-me/CLIProxyAPI` to the
  fork commit; `model_hub_engine_release_guard` and provenance checks must be
  updated in the same change;
- keep the upstream MIT license and attribution;
- do not grow `avibe/patches/model-hub-cpa-*` with the content profile; the
  patch set stays for small compatibility fixes only.

## 8. Implementation phases

1. Template fixture + renderer + config (`content-profile`, catalog/omit
   defaults); unit tests; no tool wrapping yet.
2. Deterministic cascade/trajectory + envelope integration; restart and
   determinism tests.
3. MCP tool wrapper: request declarations, catalog, symbol table, response
   mapping, history replay; golden tests.
4. User-turn wrapper and model-role tool results; signature/replay
   integration.
5. Gating and compatibility tests (hub/Claude/web_search/image/countTokens).
6. Isolated real-account smoke (missing today; the local model-hub instance
   has no Antigravity credential).

## 9. Open decisions

1. Real-account verification: deferred until the owner names a test account
   and isolated environment. The content profile cannot be called accepted
   before this smoke runs.
2. Fork release mechanics: first build is `model-hub-engine-v8.1.12-2`; the
   manifest source becomes the fork commit and the release guard/provenance
   checks must be updated in the same change.
