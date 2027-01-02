# Model Hub — Product Spec

## Save-first API-key amendment — 2026-09-08

`model-hub-save-first-testing.md` records the owner's replacement for add-time
automatic-detection admission in the UI: save configuration, attempt optional
inventory discovery, and offer a separate real-model test. Test failure does
not block saving or condemn the provider. Discovery is not invocation proof;
the existing credential-identity-bound verification marker remains authoritative.
Older explicit observation clients and subscription OAuth admission are unchanged.

Status: **Routing modes, contract_version 10** (2026-09-06).
Owner-approved implementation contract: `model-hub-routing-modes.md`, frozen before
implementation at `2db273891`, with API-key scope/synchronization decision `c1d398d5f`
and Empty Route Inheritance correction `352486374`. It replaces one-time matching with sparse manual
intent and a shared effective planner. The complete schema, runtime, UI and consumer
closure lands on one tested feature head. Supported persisted shapes and historical
TurnProvenance remain readable under the repository persisted-shape rule.
Design source: `../avibe-docs/design.pen`; approved routing frames `bmi25`, `ziils`,
`NuxyR`, `jCs2A`, `ztAos`, `P6Zi8k`, and reusable row `tFl3R`.

## 0. Revision note — why v3 replaces v2

Owner ruling (2026-08-07): **Model Hub is Avibe's default local model gateway.**
Its end-to-end product model is:

1. upstream sources — vendor subscriptions, API keys, and third-party relays represented
   as API keys with custom Base URLs;
2. the local Gateway — protocol adaptation, model pairing, ordered routing, failover,
   retry, and recovery;
3. downstream Agents — consumers of the Gateway, not owners of upstream credentials.

Every `(backend, menu model)` has one effective ordered route. A sparse persisted
`routes` map stores only manual overrides; every hop names the exact
`(source_id, model_id)` to call. Absence and a valid empty hop array both inherit
defaults. Only a nonempty route establishes manual intent, even when its array equals
the generated result. Restoring automatic or submitting empty hops deletes the key
through the same exact guarded operation; canonical output never retains an empty value.

For API-key defaults [A, B], model M uses B alone when only B lists M. When neither lists M,
the route is empty and unsupplied. A saved manual route replaces the whole generated
chain; an explicit Hub API-key hop may still forward an unlisted target unchanged.
API-key inventory is required matching evidence for automatic routing, not a manual
invocation whitelist. Subscriptions keep their existing known-model admission,
matching and stale-hop retention rules. No Source kind speculates about unknown models.
§4.2 owns effective planning and §4.3 owns execution of that plan. There is no separate
mapping structure or second persisted policy flag. Nonempty overrides remain exact,
including stale and dormant entries. Supported legacy empties normalize to absence
after validation without dropping catalog identities or other configuration; historical
arrays do not prove human authorship. Reads and previews never persist normalization.

**Subscription ruling (owner 2026-08-07, amended later the same day).** Recommended
custody is vendor-specific. Claude subscriptions stay in Claude Code's local login by
default for compliance; adding one as a Gateway upstream remains an explicit optional
path. ChatGPT subscriptions are recommended and defaulted to a Gateway-held Source;
native Codex login remains supported but is neither recommended nor the default
add-flow guidance. Each backend has at most one `native_cli` Source because its official
CLI exposes one current local login; additional accounts are added as Gateway-held
Sources. This singleton ruling is **owner-vetoable (2026-08-08)**. The channel handoff
remains a first-class product story, not an escape hatch or hidden pre-pass; §4.3 alone
defines its exact runtime behavior.

**Claude subscription amendment — owner 2026-11-11 (item 2 of the new-user review).**
Supersedes the Claude half of the ruling above and the warning paragraph below.
Vibey is what Avibe offers, and only a Model Hub-held subscription can supply it,
so a Claude subscription now signs in to Model Hub by default, as ChatGPT already
did:

- The setup wizard's 「Sign in with Claude」 / 「Sign in with ChatGPT」 start the
  Model Hub sign-in directly; the one-option chooser in between is gone.
- The account-restriction warning becomes one grey line under that button:
  “Anthropic's subscription terms cover only its own apps. Learn more” /
  「Anthropic 的订阅条款只覆盖它自己的应用。了解更多」, linking to the Model Hub
  docs. The owner chose this over removing it.
- Settings › Models: Model Hub management (“Managed”) is the default and first
  option for a Claude subscription; Claude Code's own login (“Own login”) stays
  available second. The Recommended / Second choice badges, and the subscription
  menu's recommendation badges, are removed.
- The `native_cli` singleton and the channel handoff are unchanged.

A user may explicitly add either subscription as a Gateway-held upstream, and a
Gateway-held subscription may participate in a cross-vendor configured chain. The only
warning is one factual sentence shown when the user chooses the Claude-as-Gateway
path: Anthropic explicitly prohibits it, enforces server-side blocks, real account
bans have occurred, and the path may fail intermittently. Native Claude, ChatGPT in
either channel, and cross-vendor routing show no warning. No experimental flag or
per-source consent record exists in the final specification.

**Surface ruling (owner 2026-08-07).** The Models page has two product modules:
Sources and **Gateway**. Sources answer what upstream access the user owns. Gateway is
the main work surface for exact pairing, model mapping, and per-model chain order.
The line between them visualizes current state; it is not a configurable object. A
third “Configure Agents” module — adding models, reasoning effort, and related Agent
settings to Agent definitions — is explicitly deferred; v3 records the intent and
does not design it.

**GA direction (owner 2026-08-07).** Three directions are accepted, without expanding
the GA scope in this revision: conversion-fidelity evidence, a release gate covering
Avibe-owned engine asset mirroring plus the supported-platform matrix, and the
vocabulary recut in §3. §10 records only the remaining research questions and evidence
owed before those gates can be specified mechanically.

---

## 1. Background

Today each agent backend (Claude Code / Codex / OpenCode) carries its own
provider configuration, and Avibe edits the user's **native** CLI config files
(`settings.json`, `config.toml`, opencode config). Credentials, base URLs and
model choices are scattered per backend; users must understand each CLI's
config model; Avibe mutates user-owned files.

Meanwhile many users own **subscriptions** (Claude Pro/Max, ChatGPT Plus/Pro)
plus one or more **API keys** (official vendors or OpenAI/Anthropic-compatible
endpoints). They want subscription quota consumed first, automatic fallback
when it runs out, automatic switch-back on recovery — without understanding
base URLs, protocol conversion, account pools or routers.

## 2. Product promise (user-facing, locked 2026-08-07)

1. **Connect upstream access once.** A vendor subscription, API key, or API key
   with a custom Base URL becomes a Source that every eligible Gateway route can
   use.
2. **Subscription custody is vendor-specific, and native takeover stays seamless.**
   Claude recommends its compliant native login; ChatGPT recommends a Gateway-held
   Source. Each backend has at most one native Source. §4.3 defines the complete
   native-to-Gateway handoff, recovery, and no-replay behavior without placing a hidden
   native attempt ahead of a user-owned configured chain.
3. **Every route exposes its intent and effective result.** Backend defaults generate
   inventory-matched automatic routes only. A manual override replaces that result
   exactly only when nonempty; Restore automatic or empty input removes the override.
4. **The user owns every configured order and mapping.** No health score, learned
   ranking or vendor label rewrites manual intent. Automatic routes follow current
   defaults and evidence; live availability only annotates the chosen plan.
5. **Adaptation stays local and invisible.** The Gateway performs protocol
   conversion, retry, failover, and recovery. Agents consume a stable model menu;
   users never configure an engine plugin or account pool.

Core persona: individual users who already pay for Claude Pro/Max or ChatGPT
Plus/Pro ("spend what I bought first"). Secondary: API-key-only users.
Explicit non-persona: relay-station operators ("站长") — Avibe ships no
operations console.

## 3. Vocabulary (v3 recut; UI copy uses only these nouns)

**Provider / Model Hub amendment — owner 2026-11-12.** The new-user review found
one thing under four English names (source, upstream source, vendor, provider)
and a second name for the hub in English only. The owner chose the full rename
of user-facing copy; it supersedes the Source and Gateway rows and the
“Provider (as a UI noun) — Banned” ruling below:

- What the tables call a Source is 供应商 / **provider** in every UI string,
  including the setup wizard and the API-key form (which previously said
  来源, 服务商, Vendor). The Models tab is 供应商与路由 / **Providers & routing**.
- The hub is 模型网关 / **Model Hub**; English no longer uses “gateway” as a
  noun. The routing module heading is 路由 / **Routes**.
- The API-key form says **API format** for the interface type, and its custom
  choice is “Other provider · enter its address” instead of 兼容端点 / 钉死接口.
- In the wizard, the assistant card's default-model control opens the model
  picker and writes the Agent's model; route chains are edited only in
  Settings › Models.
- Only copy changes: wire values (`hub | direct`, `source_id`), API fields, and
  code identifiers keep the Source / Gateway names, and this spec keeps them as
  technical prose.
- Per-backend mode words (owner chose option B the same day): Gateway mode reads
  模型网关管理 / **Managed** (“Managed · Ready”), Direct mode and a native hop
  both read Agent 管理 / **Own login**; the switches read “Let Model Hub manage”
  and “Use own login”. The wire values stay `hub | direct` and `native_cli`.

| Concept | zh | en | Notes |
| --- | --- | --- | --- |
| The settings surface | 模型 | Models | Single nav entry between 通讯平台 and 后端 |
| Upstream module | 来源 | Sources | Inventory of access the user owns; never an ordering surface |
| Local adaptation and routing module | 网关 | Gateway | First-class product noun, owner-locked 2026-08-07; pairing, allocation, ordering, retry, failover, recovery |
| Where tokens come from | 来源 | Source | Two kinds only: 订阅账号 (OAuth) and API Key (key + editable Base URL); a relay is the latter, not a third kind |
| Per-model route | 路由链 | Route chain | Ordered hops for one `(backend, menu model)`; every hop is an exact Source + upstream model pair |
| Explicit model mapping | 型号映射 | Model mapping | A configured hop whose upstream `model_id` differs from its menu model; the system never invents one at runtime |
| Per-backend path | 网关 / 直连 | Gateway / Direct | Wire values are `hub | direct`; Gateway is the default product path, Direct is the diagnostic/self-managed path |
| Gateway hop using the official CLI login | 原生 | Native | Required for a `native_cli` hop inside Gateway mode; it is not Direct mode |
| Per-backend health rollup | 供给状态 | Supply status | 正常 / 降级 / 暂时全部在冷却 / 无可用来源 (§4.5) |
| Recoverable fallback state | 接管 | Takeover | Derived by §4.3 when a later hop is current because the first hop is recoverably unavailable; never persisted |

The remaining vocabulary rulings below are **owner-vetoable (2026-08-07)**; they
apply to UI nouns, not precise technical prose in this specification.

| Formerly banned term | v3 ruling | Reason |
| --- | --- | --- |
| 网关 / Gateway | **Required product noun** | The owner named the main module Gateway; banning it now hides the product model |
| 路由 / route | **Allowed only as 路由链 / route chain or as a verb**; standalone 路由器 / router remains banned | Gateway is the component; route chain is the user-owned configuration |
| 逻辑模型 / logical model | **Banned** | Menu model and upstream model id already name the two real identities |
| Provider (as a UI noun) | **Banned** | The UI manages concrete Sources; vendor may appear as metadata, and “upstream provider” remains valid architecture prose |
| 账号池 / account pool | **Banned** | It implies operator tooling and multi-tenant pooling that Avibe does not ship |
| 中转站 / relay station as a category | **Banned** | It is an API Key Source with a custom Base URL; helper copy may use it as an example |
| 优先级 / priority as a standalone global noun | **Banned**, except in the backend-scoped UI title “全局路由优先级” / “Global route priority” | The title names one backend's shared Source order; otherwise name the owning model Route chain and use ordinal copy such as “first upstream” |

**Copy-density rule (owner-approved interaction baseline, 2026-08-07 afternoon).**
Use the glossary nouns in controls and status. Put explanations behind a compact info
icon or contextual affordance; do not turn Sources or Gateway into permanent help-text
panels. This is the vocabulary recut applied to interaction copy, not a third module or
an excuse to hide action-required state.

## 4. Architecture: upstream → Gateway → Agents

The v3 split, stated once: **Sources represent upstream access; Gateway owns local
adaptation and routing; Agents consume the result.** Ordering is never a property of
a Source.

### 4.1 Supply — Sources (global assets, no ordering)

Each source carries: kind (subscription | api_key), vendor, credential
reference, protocol (`anthropic | openai_responses | openai_chat`), an editable base
URL (api_key kind; prefilled for known vendors), a **model list** it can supply
(auto-discovered where possible, e.g. `/models`; manually extendable via custom
model entries), billing type (包月 | 按量 ¥), state (§4.5), and usage
(subscription cycle % / monthly spend). Existing `last_discovered_at` records the last
committed discovery: a full inventory replacement, or a background refresh that changed
the inventory. It is not a connectivity-check timestamp.
Every Source read also carries the server-derived
`adopted_by: [{backend, menu_model}]` projection of persisted Route references for
backends currently in Hub mode. That unique projection is sorted by backend then menu
model. It is reloadable Source-card data, not persisted Source state, and clients never
reconstruct it from live chains. Routes retained while a backend is in Direct mode are
not included because that backend bypasses the gateway.

The Source workflow is complete at both entry points:

- **Connectivity and protocol observation.** The normal Add Source form asks for an
  optional name, an interface selection (Auto detect by default), Base URL, and API key.
  A concrete interface restricts the preflight to one candidate; Auto detect tries the
  supported candidates in the adapter's authoritative order. The user-triggered Add
  action reuses one connectivity interaction to classify reachability/authentication
  and establish a protocol owner before Save can commit. Its schema-invalid probe settles before
  a relay selects or invokes a model, so observation never depends on a synthetic model
  being routable. This unsaved operation does not save a Source, consume routing order,
  or run an Agent turn. For an API key it may provision an engine credential only
  transiently:
  every success, failure, timeout, and cancellation path revokes that ref before the
  operation settles. A revoke failure enters the existing durable pending-revocation
  reconciliation rather than leaving an unreferenced credential untracked. No test
  response exposes the ref. A reachability or authentication failure is reported
  independently from protocol observation: Save may proceed only when that interaction
  still established the protocol on the named-owner ladder, and it provisions the committed
  Source independently.
- **CPA ownership after Save.** CPA requires a concrete upstream provider configuration,
  so it cannot identify an unsaved Source without first being told the interface this
  preflight exists to establish. Once the Source is saved, Avibe maps its established protocol to
  CPA's existing `claude-api-key`, `codex-api-key`, or `openai-compatibility` provider
  section and every Agent invocation runs through CPA. Avibe owns only the bounded
  pre-save establishment step; CPA owns compatible request translation and upstream dispatch.
- **Saved Source refresh and recovery.** Source details exposes the distinct
  `POST /api/models/sources/<id>/refresh` operation. It is intentionally mutating: it
  tests the stored protocol, rediscovers inventory, updates Source health, and clears a
  `needs_action` or `error` blocker only when current evidence proves recovery. Before
  committing a smaller inventory it runs §4.5's configured-hop and supply-gap guards.
  This is the **only user-triggered saved-Source test/discovery mutation and the only
  corresponding Source-details button**, labelled “Refresh models” / 「重新拉取」. Its request,
  guarded refusal, and success are exactly the refresh row of §4.5's authoritative
  Source-mutation matrix. The UI displays the resulting inventory and state and never
  presents a second “Test connectivity” action.
- **Model discovery.** Third-party Anthropic-compatible and OpenAI-compatible Sources
  expose an explicit “Fetch models” action while they are still in Add Source. A saved
  Source gets the same discovery behavior only through the refresh operation above;
  there is no parallel saved discovery route, and the background refresh below only
  adds. Discovery uses the observed protocol
  adapter, replaces only the discovered slice, preserves manual entries, and renders
  added, removed, unchanged, and failed results. Rediscovering an unchanged model id
  preserves its edited `reasoning_efforts`, `display_name`, `discovered_at`, and
  `retired` value. A non-retired discovered id absent from the new upstream list leaves
  the discovered slice; a retired row is the exception and remains a persistent
  tombstone whether the id is present or absent upstream. Unsaved Add Source discovery applies
  the same transient credential rule as connectivity observation: success, failure,
  timeout, and cancellation all revoke the provisioned ref, and a revoke failure enters
  durable pending-revocation reconciliation before the operation settles.
  The saved Source surface may render freshness only as “Model list updated at …” /
  「型号列表更新于…」 from `last_discovered_at`. It carries no latency or “last checked”
  field or copy.
- **A credential that cannot be opened.** A stored credential whose record or envelope is
  missing or malformed, or whose envelope avault itself refuses, leaves only its own
  Source out of the engine config; every other failure to read (a locked Keychain, a
  timeout, a missing or damaged master key) still ends the whole render. What was left
  out is known from the last applied config and never stored: routes, Source lists and
  the reply without a next Source read it as `credential_unreadable` laid over the saved
  state. The 5-minute background pass tries only those credentials again and reloads the
  config when one opens.
- **Background inventory refresh.** While the runtime is enabled, the controller-owned
  service lists every Source in the background, API-key and OAuth alike, a native one
  by asking its own CLI; credentials waiting on the user (`oauth_expired`,
  `credential_revoked`, `account_banned`) are skipped. Each Source is due about every
  6 hours, at a stable per-Source period within ±20% so Sources listed together drift
  apart. The first pass runs one 5-minute tick after startup, never at boot, and catches up
  every Source never listed or last listed more than 6 hours ago. The refresh is add-only:
  it admits newly listed models and updates listed metadata such as reasoning tiers
  through the same discovery application, but never removes a model or route hop, and
  it leaves any listing that would remove effective hops or open a supply gap to the
  manual refresh and its confirmation. Success never changes Source state: cooldown,
  `needs_action`, `error`, and live recovery stay, because a listing is not inference
  evidence, and no recovery event is recorded. An unchanged listing writes neither
  config nor the engine projection; it advances only the process-local schedule. A
  native listing is saved with its date, and puts the names it lists on that CLI's own
  menu, except those a person removed; a stored row alone never does. A
  failure changes nothing persisted and records no event: it logs one redacted warning
  and retries after 15 minutes, doubling up to 6 hours, until any later successful
  listing, background or manual, resets the backoff. Discovery runs outside the mutation
  lock, and its result applies only if the Source still has the identity and
  `last_discovered_at` it was listed with. A viewer's read of Source inventory
  (`list_sources`, `agent_model_candidates`) also requests one coalesced background pass
  with a 30-minute age instead of the period, so a model released upstream appears when
  someone looks. The read never waits for it, the pass honors the same backoff and
  rules, it runs only while the schedule runs, and no Source is listed twice at once.
- **Model inventory and manual entries.** Model `id` is unique within a Source. Every
  model-list item has
  `{id, origin: "discovered" | "manual", reasoning_efforts: string[], retired?:
  boolean}`; discovery
  creates `origin: "discovered"`, while a user-created entry uses `origin: "manual"`.
  Omitted `retired` means false, and only a discovered entry may carry true. A retired
  row remains readable but is excluded from add-time matching, model-capability
  eligibility, new Route validation, live runnability, and invocation. DELETE on a
  discovered entry stages `retired: true`; DELETE on a manual entry removes the row.
  Both use §4.5's exact-hop and protected-supply guards, and no refresh automatically
  clears retirement.
  `reasoning_efforts` is required and may be empty. It declares the exact reasoning
  effort values that the upstream model supports; it does not select one value. An
  empty list declares none, and no entry receives a default, selected value, or
  prefilled value. Existing optional `display_name` and `discovered_at` metadata remain
  part of the entry and survive refresh. This capability list belongs to
  Source model inventory, not the deferred Configure Agents module: it describes which
  invocation values that exact upstream model accepts, not which model or effort an
  Agent selects.
  Editing the list on either a discovered or manual entry uses the atomic
  `PATCH /api/models/sources/<source_id>/models/<model_id>` mutation with
  `{reasoning_efforts}`; the adapter validates the submitted list
  and re-echoes the canonical stored value as `{source: Source}`. Editing the list never
  changes `id`, `origin`, or a route chain. Model creation, retirement, and manual
  deletion use the same Source-model subresource. This all-inventory editing scope is an
  owner-vetoable orchestrator
  ruling dated 2026-08-08: discovery endpoints commonly return only ids, so a
  discovered-only immutable list would leave the capability permanently undeclarable.

**Source-create boundary.** `source-create.schema.json` is the complete API-key create
request: `vendor` and transient `key`, plus optional `display_name`, `base_url`,
`protocol`, client-generated `client_nonce`, and boolean
`accept_unavailable_inventory`; omission is `false`, and the boolean consents only when
the server's repeated observation has established a protocol (catalog pin, user
declaration, or matching response shape) but returns
`discovery: failed`. Omitted `protocol` selects the shipped vendor pin when one exists;
otherwise only `custom` omission auto-detects across the supported interfaces and still
requires matching response proof. A supplied value is persisted when observation is
authenticated and either the vendor catalog pins that protocol, the client declared it
on `custom`, or a matching protocol-shaped response proves it. Source identity, protocol
evidence, discovered inventory, health, usage, custody metadata, and timestamps remain
server-owned. When supplied, `client_nonce` is unique among live Sources and live-process
create reservations. The server reserves it atomically in process before observation or
credential work and persists `Source.client_nonce` unchanged only on commit, so a client
that loses the response can identify the committed row on the next Source list read.
There is no durable pre-create claim record, and neither representation stores a request
digest, terminal envelope, or plaintext credential. Pre-commit failure or
cancellation releases it only after AC-26 retained-material settlement. On restart an
in-flight create and its process-local reservation no longer exist; pending revocation
is reconciled before a retry begins fresh. Source deletion releases the nonce. A lost-response client
must read Sources before retrying; after that read observes no live nonce owner, a
same-nonce request is a fresh create, including after deletion. It is not Source identity
or a routing input.

**Source-create nonce state machine (authoritative and exhaustive; simplified by owner
subtraction ruling 2026-08-11 20:35, superseding the 19:10/19:42 receipt design).** After
a lost response the client reads Sources before retrying the same nonce. An exact match
reconciles the Source; a list miss permits a fresh retry. An in-progress conflict means
wait and retry; a committed conflict means repeat the Source read and select the exact
`client_nonce` match. Malformed request fields retain shared request-validation behavior.

| Decision | Live condition | Retry relation | Server action and HTTP/API result | Upstream work | First consumer |
| --- | --- | --- | --- | --- | --- |
| `nonce.in_flight` | this process holds the nonce reservation for unfinished create work | same nonce with any otherwise-valid request | retain reservation; HTTP 409 `source_create_in_progress` | none | Add Source wait/retry loop and concurrent-create fixture |
| `nonce.released` | no live-process reservation and no live Source owns the nonce, including after restart | same nonce with any otherwise-valid request | atomically reserve the nonce in process and proceed as a fresh create | exactly one new attempt owned by the reservation | create retry loop, AC-26 cleanup/recovery, restart, and Source-delete tests |
| `nonce.committed` | one live Source carries the nonce | same nonce with any otherwise-valid request | HTTP 409 `source_nonce_conflict`; client list read finds exactly one Source with that nonce | none | D-36 list reconciliation and committed-conflict fixture |

There is no committed replay promise: ordinary Source reads, not a stored terminal
envelope, reconcile the rare lost-response path. `released` is absence, not a tombstone
row; Source deletion makes the nonce claimable again, and a same-nonce create after the
required list miss is definitionally new. A stale client that skips the D-36 read can
recreate a deleted Source and is outside the single supported UI client's threat model.
These rules add no endpoint, receipt, digest, or server-side response snapshot.

**OAuth-start nonce state machine (authoritative and exhaustive; owner ruling
2026-08-11 19:42).** The key is the exact `(client_nonce, vendor, channel)` tuple and is
claimed before provider work. A different tuple never resolves to this claim or flow.
Every flow created from a nonce-bearing request has a non-null date-time `expires_at`
from its first response through every terminal replay, which bounds both reconciliation
and retained cancellation. A flow without a nonce keeps the existing nullable expiry
branch for ordinary or presentation-only lifetime handling.

| Decision | Tuple condition | Server action and HTTP/API result | Provider starts | First consumer |
| --- | --- | --- | --- | --- |
| `oauth_nonce.released` | no claim or unexpired flow exists, including after pending-start failure/task-cancellation cleanup or after a retained canceled flow reaches its existing `expires_at` | atomically claim, start once, and make all coalesced callers await the same terminal result | exactly one under the new claim | I3 OAuth registry, cleanup-release fixture, and clocked expiry/restart fixture |
| `oauth_nonce.in_flight` | one provider start owns the claim but has not produced a flow | coalesce the exact-tuple retry with that pending start and return its same terminal result | none for the retry | AUTH-SETUP-210 blocked-first-call/concurrent-retry fixture |
| `oauth_nonce.committed` | provider success atomically converted the claim into one unexpired `OAuthFlow`, including one explicitly canceled afterward | return the same `flow_id`, current state, presentation, and echoed nonce; a canceled retry returns the retained `state: "cancelled"` flow | none | OAuth API idempotency and canceled-retry/provider-zero fixtures |

A shared provider-start failure or task cancellation before a flow exists settles
cleanup and releases the claim; success creates the flow atomically with no claim gap.
Explicitly canceling a nonce-bearing committed flow cancels provider work but retains
that same bounded terminal flow until its existing expiry, so a delayed exact-tuple
retry cannot reverse the user's cancellation. Expiry releases the tuple and makes a
later same-tuple request a fresh start. Canceling a flow without a nonce forgets it. A
new user action uses a new nonce. Source-create and OAuth-start correlation therefore
share D-36's rule: reconciliation is possible only when the client held the subject
correlation before sending.

**OAuth terminal response and materialization-error matrix (authoritative and exhaustive;
PM ruling 2026-08-12 01:28).** This matrix governs status/submit settlement.
`interrupted_pairs` uses the existing `SupplyGap` shape and reports a persisted effect
that already happened; it is never a refusal plan and never aliases `would_interrupt`.

| Decision | Flow/service condition | HTTP/API result | `interrupted_pairs` | First consumer |
| --- | --- | --- | --- | --- |
| `oauth_terminal.flow_only` | flow is non-terminal, or the adapter terminal is `failed` or `cancelled` without a local materialization error | successful `{flow}` | absent | OAuth poll/submit state machine |
| `oauth_terminal.create_success` | terminal create succeeds and its Source materializes | `{flow, source, added_to, adopted_by}` | absent | Add Subscription completion |
| `oauth_terminal.reauth_success` | terminal re-auth succeeds and its existing Source materializes | `{flow, source, recovered, interrupted_pairs}` | present as the complete report; may be empty | repair completion UI |
| `oauth_terminal.materialization_interrupted` | local terminal materialization fails after an acquisition-stage Source mutation has already left at least one sibling `(backend, model_id)` without supply | standard error envelope with the existing materialization error, no `flow`, and the exact nonempty report | present and nonempty | re-auth failure gap report and Source-list refetch |
| `oauth_terminal.materialization_plain_error` | local terminal materialization fails before any such interruption, or its exact report is empty | standard error envelope with the existing materialization error and no `flow` | absent, never an empty placeholder | ordinary OAuth failure rendering and Source-list refetch |

The same materialization error code can enter either error row; the deciding fact is the
persisted acquisition-stage route impact, not the error name. In particular, native
re-auth discovery failure after the Source has been cleared and marked unavailable
enters `oauth_terminal.materialization_interrupted` only when the computed report is
nonempty. Create materialization and re-auth failures with no stranded sibling enter the
plain-error row. No later Source read can reconstruct the historical report, so the
error envelope carries it exactly once.

**Protocol observation (owner ruling 2026-09-04, superseding the 2026-08-26
response-shape-only ruling, which itself superseded the 2026-08-09 ambiguity-only
selector ruling).** Every stored `protocol` has a named owner before Save. Avibe
never infers the value from a typed Base URL string. The owner is one of three
rungs, documented in `docs/plans/model-hub-vendor-preset-protocol.md`:

1. **Catalog pin.** The user picked a shipped api-key vendor (not `custom`).
   Observation must still prove reachability and authentication. The catalog
   row supplies `protocol`. Shape proof is not required.
2. **Response proof.** `custom` plus Auto detect. Today's evidence table:
   a matching protocol-shaped upstream response is required.
3. **User declaration.** `custom` plus a concrete interface. Observation must
   prove reachability and authentication on that protocol's path. Shape proof
   is not required. A wrong declaration fails on a later real call.

**Owner ruling 2026-09-07: configuration and verification are independent.**
The three owners above still determine the interface, but explicit API-key
`save_unverified: true` no longer requires a successful observation. It saves only
a catalog-pinned or user-declared protocol, with canonical validation, credential
custody, nonce reconciliation and rollback unchanged. Custom Auto without a
declaration is refused before credential work. The save-time models witness described
below now gates explicit credential rejection; inconclusive evidence still permits
saving. It reuses usable inventory without replacing manual entries; supplied manual
models remain manual.

Schema errors may precede authentication and never authenticate a key. There is no
synthetic credential control: unknown grammar/checksums and other valid credentials
make both rejection and acceptance of an altered token inconclusive. Bare 401/403
statuses likewise do not prove credential rejection. The ordinary non-persisting
observation still reports response-backed evidence without inventing certainty.

**Owner ruling 2026-09-07, later the same day, superseding the paragraph above
wherever the two conflict: an owned interface's model listing is the authentication
witness.** A model-less probe cannot succeed by construction, so the ruling above
left rungs 1 and 3 with no add-time verification at all and funnelled every API-key
add into the explicit unverified save. When a probe leaves authentication unknown on
an API-key candidate whose protocol already has an owner — a catalog pin or a
concrete `custom` declaration — observation reads that protocol's `GET /v1/models`.
A listing that answers the credential and refuses the identical request carrying no
credential authenticates it, and is reused as the discovered inventory rather than
fetched twice. `401`/`403` there rejects the candidate: the shaped-evidence rule
guards protocol claims, and this rung's protocol comes from its owner, so the refusal
speaks only about the credential. Every other answer — no listing, a non-JSON body, a
timeout, a listing open to anyone — leaves the outcome the paragraph above would have
produced, unverified-save exit included. There is still no synthetic credential
control: the control request carries no credential at all, and a public list still
repairs no proof. What the witness establishes is bounded there — the interface
admits this credential and refuses admission without one, not that it read the
value, since a gate on presence alone answers those two requests identically and
the third request that would separate them is the altered credential this ladder
declines. A credential no interface validated is caught by the first real call,
like one revoked after its add. Custom Auto is never asked, because a listing names no protocol.

**Save-time API-key witness (2026-11-17).** Explicit `save_unverified: true` now
uses that same credential-gated models witness before permanent provisioning.
Confirmation clears `verification_pending` and retains discovered inventory; a
credential-bearing listing's 401/403 refuses creation with HTTP 422,
`error: discovery_failed`, `detail: modelHub.errors.authentication_failed`, without
persisting a Source or credential. Public, unavailable or timed-out listings remain
unknown and save pending. The authenticated and keyless listings each use the existing
15-second discovery budget; the control adds at most one request. A successful first
listing supplies inventory even if its keyless control is inconclusive or times out.
There is no additional discovery fetch and no model invocation.

API-key replacement and Base URL edits follow the same three-way rule. Rejection
refuses the whole mutation, preserving the prior Source/credential and using the
existing replacement rollback lifecycle. Unknown saves pending; if no inventory was
available it keeps all existing models and discovery timestamps rather than inventing
an empty listing. Valid returned inventory retains the canonical and route guards.
No new response field is needed: confirmed omits `verification_pending`, unknown
returns it equal to the new `credential_generation`; that generation survives later
verification. Tool-only search and Hub OAuth behavior are unchanged.

Completed Hub OAuth consent may retain its bound credential as an unverified Source
under the fixed vendor protocol. The engine retains OAuth token custody; optional
model-free observation uses the existing allowlisted auth-index transport and token
substitution, not private-token reads. Explicit upstream credential rejection retains
the existing needs-action state. Native CLI OAuth is unchanged.

`Source.verification_pending` is one optional persisted opaque identity, independent
of health and routing eligibility. It marks a credential nothing upstream has
accepted yet, so an API-key create whose add-time observation authenticated the
credential stores none. API-key save or replacement whose gated models witness
confirms the credential likewise clears its newly generated marker. Native-config
imports and Hub OAuth admission still get one. Source list/detail use neutral
Saved / 已保存 instead of advisory unverified or healthy/in-use copy; real
error, needs-action and cooldown states retain precedence. The shared accessible
connection hint explains saved configuration and successful-call status updates,
without promising a Test entry for every Source kind. Plain inventory refresh never clears it.
A call captures the marker before invocation; any successful same-credential call
with that marker, including the existing backend probe, clears it in a fresh shared
config transaction. Later same-credential attempts do not invalidate success.
Credential/endpoint replacement generates a new marker even when OAuth reuses the
same handle, so old calls cannot verify replacement material across processes.
Legacy Sources retain their existing
state without retroactive verification claims. Successful verification of one call
does not promise that every model or operation is supported.

The form exposes a vendor select first (V4 06r / 模型网关 05). Auto detect plus
the three supported protocols remain on `custom`. Observation alone never saves
anything. The explicit unverified-save exit is available after an observation failure
or directly from a valid declared/pinned draft; it does not turn that failure into
proof or silently select the first Auto candidate.

Once saved, `protocol` is immutable for that Source. Connectivity retest, model
discovery, refresh, credential replacement, Base URL replacement, and restart all use
the stored adapter and never rewrite it. Changing protocol means creating a new Source,
so a later operation cannot silently reinterpret existing inventory or configured hops.
The stored shape carries no manual/automatic provenance marker and no unverified
protocol state. “Add anyway” is available only after protocol has been
established on one of the three rungs and some other information, such as model inventory, remains unavailable; that
uncertainty belongs to Source health, not protocol identity. Every saved Source therefore
has a protocol with a named owner, and any path without that owner produces no Source.

`openai_chat` is the only Chat Completions transport; there is no `openai_compatible`
alias. Choose the upstream protocol by model and endpoint as specified in
[Agent Core §3, item 3](avibe-agent-core.md#3-hard-constraints).

A source carries **no position, rank, or priority field of its own**. The Sources
module is an asset inventory sorted for reading convenience. Gateway configuration
owns backend default Source orders and sparse manual per-model overrides;
neither order is stored on a Source.

**Supply channel.** Each source has a `supply_channel`:

- `native_cli` — the credential remains in the official CLI's local store. This is
  the recommended and default channel for Claude subscriptions (Claude → Claude
  Code). ChatGPT native login (ChatGPT → Codex) remains supported, but is a
  secondary, non-recommended path and is never the default add-flow guidance.
- `hub` — the managed engine holds the credential and re-originates requests. This
  is the default for API keys and the recommended add-flow path for ChatGPT
  subscriptions. It is an explicit opt-in for Claude subscriptions. A hub-held
  subscription is a normal Gateway upstream and may appear in a cross-vendor
  configured chain (§4.4).

**Native Source singleton (orchestrator ruling, owner-vetoable 2026-08-08).** Each
backend may own at most one `native_cli` Source. The official CLI exposes one current
local login and no selectable credential slot, so a second row would not identify a
second runnable account. When that row exists, Add Source disables another “Use
native” choice for the backend and the API rejects duplicate creation with the
existing Source id. Additional accounts belong in Gateway custody as `hub` Sources.
§4.3 alone defines how the singleton participates in resolution.

The ChatGPT recommendation is an owner product ruling based on Codex OAuth supporting
login from third-party applications. It supersedes the earlier memo's experimental
default; it does not weaken the single Claude warning below.

There is no feature flag, consent stamp, experimental row state, or per-route warning
for hub-held subscriptions. The single exception is informational copy shown while
adding **Claude as a hub-held Source**:

> Anthropic explicitly prohibits routing Claude subscriptions through third-party
> gateways, enforces server-side blocks, and real account bans have occurred; this
> path may stop working intermittently.

That sentence does not appear for native Claude, ChatGPT in either channel, or when
the user later places an already-added Source in a cross-vendor chain.

The same model may be supplied by multiple Sources; §4.3 alone executes the exact
effective route for that model.

### 4.2 Gateway strategy - backend defaults and sparse manual overrides

Each backend owns `sources.order`, the sole default membership and priority, and a
sparse `routes` map. Source assets own no ordering. Source creation and native import
append a new eligible Source to defaults in the existing deterministic placement
transaction. They never append hops to manual arrays or seed route keys. Catalog
creation and built-in reconciliation add model metadata without a route key.

Cancellation retains one durable Source commit boundary: before commit, transient
cleanup and pending-revocation accounting finish; after commit, cancellation ends the
caller wait but does not roll back committed Source/default placement.

The pure planner in `core/handlers/model_hub/resolver.py` produces
`{manual_override, route_origin, hops}` from the current configuration, backend and
canonical requested model. Preview invokes that owner with an isolated draft config.
Reads, summaries, guards, adoption, probes, launches and execution consume this result.

**Effective-route decision matrix (authoritative and exhaustive).** Conditions are
evaluated in this order, before transient health or invocation-channel filtering.

| Decision | Condition | Effective hops | Origin |
| --- | --- | --- | --- |
| `route_plan.manual` | a nonempty manual value exists | exact saved nonempty array and order | manual |
| `route_plan.automatic` | absent or valid empty manual value; eligible defaults provide matching evidence | all accepted matching pairs in default order | automatic |
| `route_plan.empty` | absent or valid empty manual value and no eligible matching inventory pair | empty | null |

Matching uses complete non-retired inventory, independent of health and CLI readiness:

| Backend/source case | Accepted match and tie-break |
| --- | --- |
| Claude backend, family alias (`fable`, `opus`, `opus[1m]`, `sonnet`, `sonnet[1m]`, `haiku`), on any Source | The alias matches the family. Select max(version tuple, date or zero, model id) among that Source's inventory. A Hub Source listing no member of the family falls back to the literal rule in the last row. |
| Claude backend, any other request, on native anthropic Source | Dated request is literal; undated version requires the exact family/version tuple and selects max(date or zero, model id). |
| Other backend, or any other Claude request on an API Source | Literal canonical model-id equality only. No vendor or fuzzy inference; a pinned id never matches another member of its family. |

The alias row is the one exception to literal API matching, and it exists because of
what the Claude CLI does: given an alias it sends a concrete id it chose itself, and
given a concrete id it sends that id unchanged. A route credential answers only for the
id its launch was told to send, so a Claude launch must name a concrete id. An
alias selection keeps its own menu row, limits and manual Route; only its inherited
hops name the member each Source lists. The set of aliases is closed, and a suffix or
version never makes a new one. A Hub Source that lists neither a member of the family nor the literal alias
provides no inherited hop; select a listed full id or save a manual Route.

An inventory change that moves an alias to another member on a Source still serving
it re-targets that Source's inherited hop. It is not a removed hop for the §4.5
guards, and background discovery may commit it.

Automatic routing never invents speculative hops. A Hub-only HTTP request filters
transport availability after planning; a native matching tier cannot cause an
unlisted Hub hop to be invented. Explicit `retired: true` excludes that exact
Source/model pair from matching and invocation. An absent API-key inventory row
excludes automatic matching but does not block an explicit manual hop. Subscription membership and retirement admission
remain unchanged, including stale-hop retention. Deleting an API-key manual inventory row
removes matching evidence and preserves explicit routes; subscription deletion retains
its existing admission and guard semantics. Source deletion still atomically
removes its references under §4.5 guards.

The planner never writes configuration. Manual intent survives Source additions,
default edits, discovery, catalog changes, health changes and reload. Automatic routes
follow current defaults and evidence. Equal-to-automatic manual saves remain manual;
nonempty arrays never imply historical authorship. Valid empty values inherit under the
explicit owner compatibility correction, including directly constructed configuration.
Source health, quota, latency, cost, usage and timestamps never choose a tier or reorder
it. Live inspection only annotates runnability, current position and recovery state.

**2026-11-17 compatibility and acceptance amendment.** The wire enum retains
`passthrough` for older producers, but the planner no longer emits it. No schema
version, persisted intent, key, or Source-state migration is required. Empty inherited
routes report null origin, `chain_length: 0`, `has_runnable_hop: false`, and
`supply_state: interrupted`. Every enabled Agent selecting such a model remains in
`named_agents` with its unchanged Agent-level model, `route_reason: route_unconfigured`,
and `supply_status: interrupted`. This includes the main Bot's underlying enabled
Agent definition, but **not a different model override on the Bot's permanent
Session**: the existing callback reads Agent definitions only. The orchestrator
assigned effective Bot-Session selection reporting to a separate follow-up on
2026-11-17; this change does not touch controller/store or expand supply-guard inputs.
Users whose reported selection is unsupplied see the existing unconfigured-route
issue rather than available supply. Existing Source
blockers are not blindly cleared: their stored form cannot prove which request caused
them. Acceptance covers the shared planner, manual save/preview/invocation, load and
named-Agent projections (MH-ROUTING-002/003/004/006/013/015), and parsed opaque 4xx
through settlement followed by another model's successful request (MH-ROUTING-016).
No UI, credential-save validation, or engine upgrade belongs to this change.

Sources PUT replaces defaults atomically and guards actual effective hop/supply removal.
The compatibility chains/reorder POST has identical semantics when order is supplied;
without order it returns the current projection. Neither operation changes manual
arrays. Pure reordering without removal needs no guard. Direct-to-Hub adoption still
recognizes and creates at most one sanctioned native Source in the mode transaction,
appends default membership, and then projects the effective routes.

### 4.3 The only normative effective-chain execution algorithm

For backend `B` and menu model `M`, let `C` be §4.2's effective hop array.
Each hop's model id is the exact upstream value to invoke. New or changed manual pairs
validate canonical nonempty identifiers, Source existence/eligibility and explicit
retirement; API-key inventory membership is not required. Subscription targets retain
existing model-membership admission and stale-hop retention. Existing stale manual arrays remain
readable. The executor preserves the chosen tier, membership and order.

The following pseudocode is normative and exhaustive:

```text
if B.mode == "direct":
    return DIRECT

attempted = false
for hop in C, in effective-plan order:
    live = inspect_exact_hop(hop)
    annotate hop with live.runnable, live.reason, and live.retry_at
    if not live.runnable:
        continue

    attempted = true
    result = invoke_exact(hop.source_id, hop.model_id, original_request)
    if result == served: return SERVED(hop)
    if result == canceled: return CANCELED
    if result is terminal_request_error: return FAILED_TERMINAL(result)
    if result is engine_down_at_any_request_phase: return FAILED_TERMINAL(engine_down)

    apply_attributable_failure_decision(result)
    if result.output_started: return FAILED_TERMINAL(result)
    if result is fallback_class: continue
    return FAILED_TERMINAL(result)

return NO_CANDIDATE(classify_blockers(C)) if not attempted
else EXHAUSTED(classify_blockers(C))
```

`inspect_exact_hop` checks only whether that configured hop can run now. `healthy` and
an elapsed cooldown are eligible, unless a real request already owns half-open
admission. Eligibility is not proof of recovery. An unelapsed cooldown, live
connection backoff, `needs_action`, `error`, a
missing/deleted Source, a configured model no longer callable by that Source, or an
unavailable native CLI process is not runnable; the hop stays at its configured
position. The canonical reasons are respectively the existing classified Source reason,
`source_missing`, `model_unsupported`, and `native_cli_unavailable`. A normal turn never
repairs or rewrites configuration.

`invoke_exact` preserves chain order. A `native_cli` hop uses the sanctioned backend's
singleton local login; a `hub` hop uses the local Gateway and may be cross-vendor. The
system never prepends native supply or chooses a model. Owner amendment (2026-09-08):
the shared resolver passes the original reasoning intent to the adapter on every
attempt, including credential retries and provider fallback. Source inventory
capability metadata is not a forwarding allowlist: an absent declaration does not
establish unsupported reasoning. The resolver neither removes nor approximates the
requested value. Protocol translation remains the managed adapter's responsibility;
the separate engine boundary and remaining compatibility limitations are recorded in
[Reasoning intent](model-hub-reasoning-intent.md).

Parameter, protocol, and tool-compatibility failures are terminal without fallthrough.
A local Gateway start, listener, or process loss at **any** request phase is terminal
`engine_down`: it mutates no Source, does not replay output, and does not walk another
hop. In contrast, CLIProxyAPI's exact 400 `unknown provider for model <prefix>/<model>`
naming the request's routed model is a local registration miss, not an outage. Like
an upstream `model_not_found` or `unknown_model` (including a pre-output 2xx error
event), it skips just that Source/model hop, without changing health or retry timers.
So does a pre-output 404 whose kind is only "not found" (`not_found_error`, as Anthropic,
Google and relays answer for a model they do not serve) and whose text names the requested
model: the same kind also stands for a file, a container or a provider-side thread, and
those stay request errors. Providers that call it a bad request (400, 404 or 422 without a
telling code) are believed only when they state in so many words that this very model is not
served; the statements are a closed list in `classification.py`. One pre-output 404 is no
refusal at all: Google's bare "Requested entity was not found." for a model the Source lists
is a passing fault, tried again after 1, 2, 4 ... seconds within the ordinary recovery window,
without a word against the Source. A refusal for want of the model does
not end a request while another hop only stumbled: that hop is waited for as usual, and
the refusing one is not asked again for this request. For five minutes afterwards the
running service asks the refusing hop after the others; the saved chain keeps its order.
When this refusal exhausts the route, return `model_unavailable`, naming the last
attempt's actual model and Source; never infer an upstream machine code for a local miss. Credential failures follow the authoritative matrix below. The
network-failure matrix owns every upstream transport branch. While `stream_started` is false, shaped
quota/429/authentication/5xx results retain their existing classifier while an
unclassified connection failure creates only live short backoff. The fact flips only at
the first user-visible model-output byte, never at HTTP status, headers, or another
response byte. After it flips, a stream interruption creates only its existing redacted
event and never mutates Source health or creates backoff. No post-output failure is
replayed. An error frame whose class no machine-code row names, arriving inside a 2xx
response, is ambiguous evidence (the relay, the engine, or a transient fault) and never
writes Source health (orchestrator decision 2026-10-11): before output it falls back for
this turn only, recorded as `unclassified_error`, with no cooldown, live backoff, or
Source event; after output it is event-only, like a stream interruption.

An HTTP 4xx without a recognized body classification, other than 401/403/429, is
request-scoped: surface `upstream_request_invalid` (downstream 400,
`request_nonfallback`) without fallback, Source health mutation, cooldown, live
backoff, or Source event. This includes opaque 402/408 as well as 400/404/422 and
applies whether the attempted model is listed or manually forwarded. HTML, plain
text, empty bodies and unknown JSON codes do not justify disabling the entire relay.
Recognized machine-code decisions keep their existing precedence, including the
408 plus recognized request-family timeout rule. An otherwise unclassified provider 403
refuses only this request: fall back to the next Source before output, with neither
cooldown nor a credential verdict. Closed machine revocation codes, not message text,
can still establish revocation. 401 credential handling,
429 limits, 5xx and actual transport errors are unchanged, except an unlisted
target's `server_error` 5xx (2026-11-17 amendment below). `unclassified_error`
remains the residual Source-level classification outside these request/status rules;
raw upstream bodies never become persisted detail keys or log content.

The read projection is `C` with live annotations plus `current`, never a reconstructed
provider list. Takeover remains derived: the current hop is not `C[0]` and `C[0]` is
unavailable for a recoverable quota/cooldown or live connection-backoff reason. Recovery changes current execution
position on the next turn without changing `C`. Every switch is recorded for pull
surfaces; a successful handoff emits no conversation notice or setting.

**Wire observation contract (authoritative and exhaustive; owner ruling 2026-08-12).**
Observation is not validation. Model Hub observes upstream wire data only to settle
health, provenance, and fallback. It is a byte-transparent intermediary: bytes delivered
to the caller are identical to the bytes received from upstream, and it does not act as a
protocol conformance validator.

The complete observation surface is limited to these facts:

1. An official error envelope at a terminal position is `failed_terminal`; machine-code
   extraction reads only the protocol's declared C12 trust roots. Classification reads
   only those machine codes, never the engine client's own account of how the call
   ended. An HTTP error body that matches none of its protocol's roots is also read at
   Google's array-wrapped RPC envelope (`[{"error": …}]`), and a Google RPC envelope
   (one with a string `status`) projects its integer `code` to a machine code as a
   native Gemini error does, whatever protocol the Source speaks.
2. An official success terminal is `served` when its discriminator identity matches. For
   named SSE events this is the minimal `(event name, data.type)` match. This is
   discriminator-only observation, not validation of the remaining envelope members or
   event lifecycle.
3. EOF without a recognized terminal is the existing network family and is
   non-punitive to durable Source health.
4. `stream_started` flips only when content, refusal, tool-call, or image-generation
   model output crosses the caller boundary. Role metadata, transport frames, and error
   frames do not flip it.
5. The observer performs only the framing normalization required to see those facts:
   stripping an initial UTF-8 BOM and splitting SSE lines and events across CRLF, LF, or
   CR boundaries. Its private metadata copy has a fixed memory budget: large string
   values are elided, and an event whose remaining JSON structure still exceeds that
   budget becomes unobserved rather than invalid. Event names are retained only up to
   the supported discriminator budget. The original bytes continue downstream
   unchanged, and no model-output fact is asserted until the event's data discriminator
   has been observed.

Response size is not a protocol-validity rule. Model Hub applies no local byte ceiling to
successful upstream response bodies, SSE lines or frames, pre-output replay, or model
inventory responses. Request admission limits remain separate request-side policy. Memory
thresholds may spill retained replay bytes to a temporary file, but must never truncate,
reject, reclassify, or trigger fallback for an otherwise valid response. Pre-output
replay has one absolute transport deadline, so keepalives cannot renew the wait forever;
buffered responses spill before replay. One taxonomy-backed selective JSON projector owns
their terminal error, machine-code, and usage facts for every body size; it lexes only
the finite protocol paths and skips unrelated subtrees while the exact body remains on
disk for replay. Model discovery uses the same selective projection for its inventory.
Optional response mutation, such as restoring an OpenCode tool alias, operates on the
same exact-byte spool for every body size, has a bounded working set, and fails open to
the original bytes when it cannot
finish within that set.

Everything else is forwarded and ignored for settlement. Model Hub does not judge
`sequence_number` presence or order; completeness of the event vocabulary; lifecycle
ordering such as `created` before `completed`; envelope members beyond the terminal
discriminator and declared error trust roots; malformed data payloads; duplicate JSON
keys; non-finite JSON values; or other JSON conformance details. Unknown events and
unparseable data remain transparent and cannot poison a later recognized terminal.
Once a terminal fact is observed, it is a fact barrier: later frames, including
keep-alives, cannot replace or invalidate it.

**Credential-failure decision matrix (authoritative and exhaustive; owner ruling
2026-08-09).** The refresh branch is selected by the credential's actual refresh
capability, not by vendor, Source kind label, or HTTP status alone. Surrounding prose
and every contract consumer may reference this matrix but cannot introduce another
credential-failure branch.

| Decision | Observed result | Credential capability | Retry / classification | Persisted state and remedy | Route effect |
| --- | --- | --- | --- | --- | --- |
| `credential.refresh_once` | first `401` | exposes a refresh operation | refresh once, then retry the same hop exactly once | none before the retry resolves | stay on this hop for the bounded retry |
| `credential.refresh_failed` | the refresh operation times out, is rejected, or returns an invalid response | exposes a refresh operation | no retry; use the existing `credential_expired` or `credential_revoked` classification the adapter can prove | the matching existing `needs_action` detail and refresh-capability-specific remedy | before output, continue to the next runnable hop |
| `credential.refresh_rejected` | retry after refresh is still `401` | exposes a refresh operation | no second refresh; `credential_expired` | `needs_action` + `models.source.needs_action.oauth_expired`; `POST /sources/<id>/reauth` | before output, continue to the next runnable hop |
| `credential.static_unauthorized` | first `401` | no refresh operation, including a static API key | no retry; `credential_revoked` | `needs_action` + `models.source.needs_action.credential_revoked`; `PUT /sources/<id>/credential` | before output, continue to the next runnable hop |
| `credential.account_classified` | classified `402/403` account result | any | no credential refresh; retain the adapter's existing source-global credential classification | `needs_action`; choose the remedy from both classification and credential capability: refresh-capable auth re-authorizes, a static key is replaced, balance is topped up, and a banned account goes to the vendor | before output, continue to the next runnable hop |
| `credential.request_refused` | provider `403` with no closed classification | any | no refresh or same-Source retry | no health change | try the next Source before output only |
| `credential.request_nonfallback` | a non-fallback request-level failure | any | no credential refresh and no Source-global credential classification | no Source-health mutation; surface the request failure | terminal without fallback |

**Network-failure totality matrix (authoritative and exhaustive; owner ruling
2026-08-11 19:44–19:56).** “Shaped” means the adapter received an explicit, closed
machine classification such as quota exhaustion/429, an authentication-family result,
or 5xx. “Transport” means connection or stream failure without such a code. The phase is
the existing `stream_started` fact: false until the first user-visible model-output byte,
and true from that byte onward. HTTP status, headers, and other response bytes do not
start the model-output stream.

| Decision | Failure shape | Phase | Persisted Source judgment | Live backoff | Route/event effect |
| --- | --- | --- | --- | --- | --- |
| `network_failure.shaped_before_first_byte` | explicit closed code/classification | `stream_started: false`; before first user-visible model output | apply the existing non-permanent quota/rate/auth/server family and its unchanged recovery rule | none | before output, follow that family's existing retry/fallback rule and emit its existing redacted event |
| `network_failure.transport_before_first_byte` | no explicit code; connection failed | `stream_started: false`; before first user-visible model output | none; retain the prior Source state byte-for-byte | set Source-scoped in-memory connection backoff, then continue to the next runnable hop | emit redacted `network` event; no configuration mutation |
| `network_failure.shaped_after_first_byte` | explicit closed code/classification arrives only after model output began | `stream_started: true`; after first user-visible model output | apply that existing non-permanent family and its unchanged recovery rule | none | terminal, no replay; emit only the existing redacted event |
| `network_failure.transport_after_first_byte` | stream interrupted without explicit code | `stream_started: true`; after first user-visible model output | none; the successful connection/authentication/output evidence wins | none | terminal, no replay; emit only the existing redacted `network` event |

**Unlisted-target server refusal (2026-11-17 amendment).** This supersedes the
2026-11-12 Part 3 ruling, which kept a request-private 503 wait; that wait, its
private Source-id deadlines and its `Retry-After` handling are removed. When the
actual upstream model a Hub hop sent was absent from that Source's listed inventory
at transport admission, an HTTP 5xx that the taxonomy classifies as `server_error`
is a request refusal, not evidence about the Source: surface `upstream_request_invalid`
(downstream 400, `request_nonfallback`). The request ends on that hop, with no fallback
to a later hop of the same Route, no retry, no recovery wait, and no Source health,
cooldown, live backoff or Source event. Membership is frozen at admission and judged
by the id actually sent, so a mapped manual target counts as unlisted when its Source
does not list the mapped id; the same membership applies to the credential-refresh
retry, to probes and to consumed-stream settlement. Named auth, quota and rate-limit
codes, transport failures (including the engine's own connection labels below),
listed targets, exact HTTP 200 buffered overload, and every shared blocker keep the
behavior above and below. No model-keyed or persisted state exists.

The engine answers its own failed upstream connection or read, before any upstream
response, with one of exactly two JSON error bodies, both produced by the pinned
engine's error writers: the Anthropic form
`{"type":"error","error":{"type":"api_error","message":M}}` and the OpenAI form
`{"error":{"type":"server_error","code":"internal_server_error","message":M}}`. The
engine always sets that `code` for a 5xx in the OpenAI form; no code-less form exists.
When `M` is the transport error text, such as `dial tcp ...: i/o timeout` or
`read tcp ...: operation timed out`, that exact body is the engine's label, not an
upstream verdict, so the engine client projects it to
`network_failure.transport_before_first_byte`. An upstream that answered adds or
omits fields (for example a request id, a specific code, or no code), so any other
body, a 4xx, and any streamed error event keep their own classification.

Connection backoff is live execution state, never Source/configuration state. For the
same Source, consecutive `transport_before_first_byte` decisions use delays
`1, 2, 4, 8, 16, 30, 30, ...` seconds. While the deadline is future, it overlays only
an otherwise `healthy` exact hop whose Source and configured model capability are still
present. That hop reads `health: backoff`, `runnable: false`, the deadline as `retry_at`,
and `reason: models.source.backoff.connection_failed`. Source cooldown,
`needs_action`, `error`, `source_missing`, or `model_unsupported` suppresses the live
overlay and keeps that durable/self-healing blocker's established health, reason, and
retry facts. The one process-layer exception is simultaneous `native_cli` unavailability:
its actionable `native_cli_unavailable` reason takes the single reason slot while the
backoff health and deadline remain visible and the chain is `interrupted`.
Deadline expiry makes the hop eligible again without a write or `recover` event. The
first subsequent recognized model output, or `SUCCESS` with `recovery_verified: true`,
produced by that same affected Source clears both deadline and streak automatically.
Permissive buffered HTTP 200 admission and its compatibility `stream_started` flag
are not recovery evidence; actual streaming output is read from
`handle.observed.model_output_started`. Recognized empty protocol completion is valid
success. Successful fallback output from another Source does not clear the affected
Source. Source endpoint/credential replacement and process reconstruction also clear them
because the state is in-memory and identity-specific. Before an API read is serialized,
the assembler captures one read time and normalizes an expired overlay to the Source's
underlying non-backoff health and runnability; a stale backoff deadline never crosses the
API boundary. The local network schedule caps at 30 seconds; valid longer upstream
advice is not shortened to that cap. This family never uses
`models.source.cooldown.*`, never writes `Source.state`, and never creates a permanent
health verdict.

**Live connection-backoff projection (authoritative and exhaustive; owner ruling
2026-08-11 19:44–19:56).** This table owns the one live health value that has no
persisted Source-state counterpart.

| Decision | Required live annotation | Persistence | First consumer |
| --- | --- | --- | --- |
| `backoff` | `runnable: false`, future `retry_at`, and `reason: models.source.backoff.connection_failed`; simultaneous native-process unavailability instead takes reason precedence as `native_cli_unavailable` without erasing health/deadline | in-memory only; never Source/configuration state | AgentChain and AgentSupply health reads |

**Live-backoff blocker-precedence totality (exhaustive; PM ruling
2026-08-11 23:49).** This is projection precedence, not a second health classifier.
An internal deadline may continue to age while a stronger fact suppresses its read
overlay.

| Underlying hop fact while the deadline is live | Backoff projection | Emitted hop facts | Fully blocked chain rollup |
| --- | --- | --- | --- |
| Source `healthy`, exact Source/model capability present, process available | apply | `backoff`, `connection_failed`, future deadline, not runnable | `waiting` when every hop is cooldown or this row |
| Source `cooldown` | suppress | existing cooldown health/reason/deadline, not runnable | `waiting` when every hop is cooldown or ordinary backoff |
| Source `needs_action` | suppress | existing `needs_action` health/reason and retry facts, not runnable | `interrupted` |
| Source `error` | suppress | existing `error` health/reason and retry facts, not runnable | `interrupted` |
| Source absent (`source_missing`) | suppress | existing missing-Source health, `source_missing`, and retry facts, not runnable | `interrupted` |
| Exact model capability absent (`model_unsupported`) | suppress | existing capability-missing health, `model_unsupported`, and retry facts, not runnable | `interrupted` |
| Source `healthy`, exact capability present, `native_cli` process unavailable | apply with the process-reason exception | `backoff`, `native_cli_unavailable`, the same future deadline, not runnable | `interrupted` |

The final mirror registry checks the closed (classification, credential capability) →
`detail_key` → remedy relation in both directions. The resolver suite executes every
row and fails any extra retry or unlisted remedy.

Because health is source-global, a cooldown created through one backend affects every
route using that Source. Because every request runs the algorithm again, an elapsed
cooldown naturally makes the configured leading hop eligible without mutating order.
The Model Gateway and Usage pages remain the pull surfaces for takeover state,
connector color, recent switches, and usage; provenance remains a debug affordance.

**Bounded automatic recovery (owner amendment, September 9, 2026).** One
`ModelHubService.recovery` owns live Source deadlines and half-open admission.
The gateway calls `resolve_with_recovery`; the existing `resolve` remains one
walk for explicit probes and single-walk characterization. There is no background
probe scheduler or prompt/Turn/Source blackout deduplication.

Each pending model HTTP request has one 120-second automatic admission window,
starting at its first retryable failure or temporarily blocked admission. Fallback
passes and Source changes never reset it. The service re-reads the effective route
after waits and immediately tries a runnable fallback. It waits while any hop of the
effective chain may heal unattended: an effective cooldown, live connection backoff,
or half-open ownership. A hop that already owes user action keeps the chain
`interrupted` for display and stays in its terminal blockers, but does not end the
wait for another hop. An empty route, a chain with no such hop, or a non-retryable
failure this request itself observed keeps its existing terminal rule. Runtime
preflight launches on the same predicate. If the next eligibility time is outside
the remaining window, it ends immediately; an in-flight owner may instead wake
waiters before their window closes. Window expiry prevents another admission, never
cancels an already connected slow inference, and never permits replay after output.
Explicit Stop and downstream disconnection retain cancellation. An expired admission
remains the explicit exhausted-recovery domain result even if another owner recovers
or a route changes before this waiter resumes or finishes engine preparation. An
actual admitted request's permanent, request, engine, or post-output failure retains
its own terminal classification.

Consecutive failed HTTP attempts on the same Hub Source identity use:

- network: 1, 2, 4, 8, 16, 30 seconds;
- server error: 30, 60, 120 seconds;
- rate limit: 60, 120, 240, 300 seconds;
- quota exhaustion: 300 seconds where the provider does not say when it returns;
  where it does, until then, and at least 120, 300, 600, 1200, 1800 seconds.

The last row is the gate deputy's and Product's decision of 2027-01-02: the
provider is taken at its word, with two minutes as the least. Only a refusal at
the end of a rest moves to the next least wait: what was under way when the rest
began does not, nor does a person's question during it. Chat and Models page show
this time, not the provider's. A request does not sit out a quota rest under five
minutes inside itself; its chat is held, and held chats go one after another. A
`Retry-After` header alone says nothing about a quota and cannot shorten the 300.

A request still gives up after its window; its chat does not (Product's decision of 2027-01-02). Where every
Source of the route is out of reach, failing or asking for less, the chat waits as for a used-up quota
(`quota-auto-continue.md`, the cut is marked `away`): one chat tries after 1, 2, 5, 10, 20, then every 30 minutes, the
others follow its success, and a press on Retry tries at once. A wrong key, a missing model or a refused request waits for
nobody. A chat that alone fails eight times while others get through ends as before: then it is its own request.

Each family stays at its final value. Positive jitter adds at most 20%, capped
at that family's local maximum, and never makes a local delay shorter. A valid
`Retry-After` integer or HTTP date uses the response-header receipt instant,
not body completion; admission uses the later of upstream advice and local
backoff. Without that header, a usage cap's own reset is the same advice: in a
failed response whose error envelope has type `usage_limit_reached`, its
`resets_at` (Unix seconds) as an HTTP date, else its `resets_in_seconds` as an
integer. A ChatGPT subscription past its cap answers 429 with both, so it cools
as quota exhaustion until its reset instead of being re-probed. The same field
names in any other error envelope are not advice. Google names a used-up quota in
its 429's `details`: an `ErrorInfo` with reason `QUOTA_EXHAUSTED` or the endpoint,
product or recipe form of it cools as quota exhaustion until `RetryInfo.retryDelay`,
else until the `ErrorInfo`'s `quotaResetDelay`. Every other reason, and an answer
without details, stays a rate limit. An answer the engine rebuilds as a Claude error
keeps a `usage_limit_reached` with its `resets_at` and `resets_in_seconds` from
v8.1.37-6 on; Google's details are lost in it, so that stays a rate limit too. A 429 whose machine code names a
plan or billing cause settles its Source by that cause instead of as a rate limit:
`usage_not_included` (a ChatGPT plan without Codex) is `plan_excludes_product` and
`credit_balance_exhausted` is `balance_exhausted`, and OpenAI's
`organization_spend_limit_exceeded`, `project_spend_limit_exceeded` and
`organization_usage_limit_exceeded` are `spend_limit_reached`. All of them need the user:
retrying restores none, so none is a cooldown. Malformed, past, oversized, and
non-ASCII advice is ignored with a redacted diagnostic. Scheduling and window
duration are monotonic; aware UTC timestamps are read projections. Network
state is never persisted. Existing shaped cooldown persistence remains
compatible with earlier releases.
Direct `native_cli` failures do not enter this HTTP coordinator: no Hub handle
can prove their later success. They retain fixed native cooldowns (server 30,
rate 60, quota 300 seconds), existing deadline-based launch eligibility and
native display semantics, without live streaks, half-open ownership or
timer-generated `recover` events. Unclassified native connection failures remain
non-persistent and do not create a Hub backoff.

An eligible affected Source admits one real request as half-open owner across
waiting Sessions. A waiter whose walk admits no attempt of its own ends as
`turn.no_candidate.blocked`, never as a gateway protocol error. Ownership and stale
settlement fencing reuse the existing attempt-start generation. Cancellation
releases that owner only after transport cleanup; old generations and replaced
endpoint/credential identities cannot clear or extend the new identity's state. A
newer attempt outranks an older refusal by its answer, not by being sent: while
it is only out, the older refusal begins the rest, or its chat would ask again at
once and two chats whose refusals cross would never stop. Refusals heard while the
Source rests are one step of the streak together with the one that began it. A
valid recovery clears the streak and emits one `recover`; mere timer expiry emits
none. Live reads expose optional `recovery: eligible | in_flight` on AgentChain
hops. `in_flight` is not runnable; with no stronger blocker it is temporary
`waiting`, with nullable `retry_at`. The same annotation feeds service, runtime
launch, API chain and AgentSupply reads. If the adapter returns a completed local
failure without transport admission, release the provisional half-open claim on that
normal return as well as on exception or cancellation. Do not synthesize
`on_admitted`, attempt observations or retry counts for a request the engine never
owned.

Temporary cooldown persistence and recovery bookkeeping are observational.
A failed write cannot destroy valid output or replace the actual upstream
failure. The same in-memory policy supplies effective shaped cooldown health,
deadline and reason even when disk still says `standby`. After verified success,
it retires only the exact old persisted cooldown observation for the same Source
identity while that observation remains on disk. Fresh reads must not import it
again, emit duplicate recovery, or retain its old failure streak. A different
persisted cooldown, observed on-disk retirement, identity replacement or removal
invalidates that retirement; action, configuration and inventory blockers still
win. This is not a permanent healthy override, another freshness generation or
a persistent recovery record. Canonical hop inspection supplies these private
effective facts to chain serialization and both terminal blocker projections;
public health/recovery enums and the public reason whitelist are unchanged.

For an all-temporary chain with Hub supply, runtime preflight prepares the Hub
launch immediately. The first model request owns the window; no pre-native wait
spends a second window or delays native acceptance. Connected inference remains
independent of this admission budget. The exhausted native wire response and
read-only request-correlation hooks are specified in `model-hub-contracts/api.md`;
neither changes historical provenance or authorizes an extra notification surface.

**Settlement freshness is owned by the attempt that started (round-7 audit, fixed
round-8).** Because health is source-global and every turn re-runs the algorithm, a
failure only describes the Source *as the failing attempt used it*. Each attempt
therefore takes a monotonic settlement generation **at attempt start**, with one explicit exception:
search-service **re-enable** also advances it, without interrupting work, so an older in-flight search cannot
restore the blocker that the user is recovering (`web-search-services.md` §4.2). No settlement mints one,
and a settlement whose generation is older than the newest attempt on that Source writes
no health. Two consequences are normative. A settlement that carries no generation cannot
prove it was not superseded, so it also writes no health — minting one at settlement time
would let any stale attempt certify itself as the newest, which is exactly how a restored
pre-restart failure cooled a standby Source. And because the generation ledger is
in-memory and restarts with the process, a persisted launch identity restores as
*pre-attempt*: older than every attempt this runtime can start, yet still able to settle a
Source this runtime has not attempted again. Refusing a health write is never punitive —
history, the terminal outcome, and the projection are unaffected.

**Takeover projection.** A configured route is in **takeover** exactly when its current
hop is not the first effective hop and that first hop is unavailable for a
self-healing quota/cooldown or live connection-backoff reason. This is computed from the resolved chain's current
hop and live runnability; it is never a stored boolean or a second routing field. A
chain with no runnable hop is not takeover: it reaches §4.5's truthful `exhausted`
terminal outcome and must not reuse takeover's visual semantics.

**Cross-vendor and conversion fidelity ruling (owner 2026-08-08).** Cross-vendor or
converted supply is functionally usable while its reasoning chain may degrade; that is
expected behavior, not a defect. A relay may itself fall back across models or vendors,
some upstreams omit reasoning, and Claude verifies official reasoning signatures, so a
relay may discard non-official reasoning content. The M0 survey measurements and their
go/no-go rows remain unchanged as recorded evidence. An official-API attribution
re-test is **owner-waived**, not still unverified. Compatibility copy is compact,
info-level, and never a conspicuous per-hop warning. Tool calls, streaming, and system
semantics remain the functional floor; the observed Messages-direction system/tuple
distortion stays recorded as relay behavior, does not block the product direction, and
creates no new acceptance criterion.

### 4.4 Configuration eligibility is server-authoritative (v3)

Which Sources may be written into a backend's configured chain follows the
channel-aware matrix:

| Source | claude | codex | opencode |
| --- | --- | --- | --- |
| `api_key` (any vendor) | ✅ | ✅ | ✅ |
| `subscription`, vendor `anthropic`, channel `native_cli` | ✅ | ✗ | ✗ |
| `subscription`, vendor `openai`, channel `native_cli` | ✗ | ✅ | ✗ |
| `subscription`, any vendor, channel `hub` | ✅ | ✅ | ✅ |

`allowed_origins` enforces **configuration-time channel semantics**, not a product-risk gate. For
`native_cli`, it contains only the sanctioned backend because the credential remains
inside that CLI. For `hub`, it may contain any supported backend selected by Gateway
configuration, including a cross-vendor consumer. No flag or consent record changes
either result. Runtime does not re-run this matrix to choose or reject a provider; a
validated effective hop is its authority.

The agents payload
now carries a per-source eligibility signal (`eligible` + `reason_key`) computed
once on the server. The UI stops deciding: the chokepoint `isSourceEligible`
(`ui/src/components/settings/models/menus/identifiers.ts`), which self-documents
as ESCALATED precisely because it hand-mirrors backend logic, becomes a pure
projection of server truth. This pays down a debt the v1 lanes escalated and never
closed — two independent implementations of one rule, free to drift silently.

`reason_key` is an i18n key, so the drawer can explain structural ineligibility.
The final vocabulary contains neither `consent_required` nor `opencode_api_key_only`;
Hub-held subscriptions are eligible for OpenCode, and risk copy is not eligibility. Native
wrong-client use retains `subscription_wrong_client`.

**Server-validated invariants** (07-29, review round 6; replaced for configured chains
by S-1 on 2026-08-09). These hold on every agents payload and each route that writes
configuration:

- **`routes`** — exactly one row per menu model; every row owns one ordered `hops`
  array. Exact `(source_id, model_id)` pairs are unique within a route, while one Source
  may intentionally appear again with another model. Every new/edited hop names an
  existing Source allowed by the matrix above and an exact callable model validated at
  write time. Runtime may annotate a later-invalid hop but cannot remove or replace it.
- **Source deletion** — the transaction removes every hop naming the deleted Source
  from every backend route, preserves survivor order, reports the resulting gaps, and
  leaves a configuration that passes the same canonical validator used on reload.
- **`model_supply`** — exactly **one row per menu model**: `model_id` values are
  unique, and the set covers that backend's whole menu. Duplicates are the dangerous
  direction: two rows for one model let `chain_length: 0` sit beside `chain_length: 2`
  for the same id, and since consumers read the first match, the 「无来源可供」 flag
  becomes a coin flip rather than a fact. A missing row is milder but still leaves the
  drawer unable to say anything about a model the menu offers. Neither half is
  expressible — `uniqueItems` compares whole items, so rows differing only in
  `chain_length` pass, and coverage is a relation to a different document.
- **`AgentChain.chain`** — preserves the exact effective-plan hop order and model ids. Its only
  additional fields are live annotations and current execution position; no consumer
  performs another Source/model walk.

### 4.5 State taxonomy — classified by "does it heal itself"

Three classes, because the action owed by the user differs in each.

**Source-level `state.status`:**

| Status | zh (UI) | Heals itself | Meaning |
| --- | --- | --- | --- |
| `active` | 正常 | — | healthy source; route use is shown by the persisted reference projection |
| `standby` | 正常 | — | healthy source; when `adopted_by` is non-empty it is shown as supplying the configured route |
| `cooldown` | 暂不可用 (gold) | **yes** | shaped quota/rate/server result; persisted `retry_at` known; recovers unattended |
| `needs_action` | 需处理 (rose) | **no** | OAuth expired, balance exhausted, key revoked/banned — dead until the user acts |
| `error` | 异常 | **no** | residual unclassified Source-level failure outside the request-scoped 4xx rule — no `retry_at`, so nothing clears it unattended; an unclassified in-stream error frame never sets it |

`needs_action`, introduced in v2 and retained by v3, carries a `detail_key` naming the cause, so the
row can offer **one tap to fix it** (re-auth, top up, replace key) instead of a
dead-end error string.

**Runtime dependency state matrix (authoritative and exhaustive; owner ruling
2026-08-11).** `host_platform` is detected on the Avibe server, never from the browser,
and installation is supported exactly when it equals one
`manifest.assets[].platform`. The install route and status reads mirror this closed
state set; prose cannot add another runtime health value. `RuntimeDependency.enabled`
is orthogonal persisted user intent. New configurations default it to true without an
enable-confirmation dialog. The additive persisted
`model_hub.runtime_default_applied: bool` marker defaults to true; a pre-marker disk
shape is upgraded once to `enabled: true` and the marker is then persisted by
service startup after acquiring the instance lock. Ordinary config reads only
project compatible shapes in memory and retain the pending marker as false;
unrelated settings or Memory writes do not consume it. Installing a newer CLI must not rewrite
the shared file ahead of an older running service (see
[migration ownership](model-hub-upgrade-config-compatibility.md)). Explicit
Start/Stop consume the marker together with their enabled intent, including an
already-disabled Stop; a refused/failed Stop leaves both unchanged.
Stop writes `enabled: false` and does not get re-enabled by that one-time
defaulting rule. Service startup starts the runtime only when the persisted intent is
true, and a transient process loss changes health, never this switch state.

| Decision | Meaning | Entry and exit rule | `status.error_key` |
| --- | --- | --- | --- |
| `ok` | verified runtime is listening and healthy | successful start or health recovery; a demanded loss exits to `down` | null |
| `degraded` | runtime is listening but its health check proves impaired service | current health evidence only; recovery exits to `ok`, loss exits to `down` | null |
| `down` | an installed runtime was demanded and failed or stopped | failed start or demanded process loss; a successful later start exits to `ok` | null |
| `not_installed` | no verified managed binary is installed | initial/unsupported state, or failed install; supported install enters `installing` | null initially/unsupported; `settings.models.install.fail.detail` after install failure |
| `installing` | one server-owned installation job is in progress | persisted before work begins with `installed_version: null`, `verified: false`, and `listening: null`; reload/repeat stays here; verified success exits to `not_started`, failure to `not_installed` | null |
| `not_started` | binary is installed and verified but intentionally idle | successful installation or pre-demand restart; explicit/runtime demand exits to `ok` or `down` | null |

`POST /api/models/runtime/install` is idempotent and owns the
`not_installed → installing → not_started | not_installed` transition. It fails before
download on an unsupported `host_platform`; a reload never translates `installing`
back to `not_installed`, and `/start` never performs installation. Calls from
`not_started`, `ok`, `degraded`, or `down` return the current RuntimeDependency as an
HTTP 200 no-op. They start no download, do not replace the verified binary, and never
start, stop, or restart the process; this installed-state no-op is evaluated before the
unsupported-host branch.

A service restart distinguishes persisted state from a live worker. Before runtime
endpoints become ready, an `installing` row with no worker in the reconstructed process
is reconciled atomically: a complete binary that verifies against the pinned manifest
settles at `not_started`; otherwise uncommitted staging is discarded and exactly one
fresh install job is claimed while health remains `installing`. If that recovery cannot
be claimed or scheduled, it settles at `not_installed` with
`settings.models.install.fail.detail`. A page reload therefore retains the live job,
while a process restart cannot preserve an ownerless transition forever.

**Runtime install refusal matrix (authoritative and exhaustive; owner ruling
2026-08-11).** Authentication and CSRF failures retain their shared HTTP contract; this
table owns the runtime-specific synchronous refusal branch.

| Decision | Entry condition | HTTP/API result | First consumer |
| --- | --- | --- | --- |
| `runtime_platform_unsupported` | exact `host_platform` has no equal `manifest.assets[].platform` | HTTP 422 normal failure envelope; no download; runtime remains `not_installed` with null `error_key` | install API client and boundary test |

**`error` is a blocker, not a third class** (07-29, review round 6). This table
first wrote its self-healing column as 「unknown」, and that word was the root of a
real gap: `error` carries no `retry_at`, so nothing will clear it unattended, and the
chain contract has always counted it WITH `needs_action` in the branch that makes a
chain `interrupted` (`agent-chain.schema.json`). What we could not classify is the
**cause**; that is never a promise about **recovery**. Read as 「unknown」 it left one
transition unrepresentable — the last runnable source of a chain landing in `error` —
which is an interruption the surfacing rule below owes the user an explanation for,
while the event vocabulary had no cause that could carry it. The emitter's only options were
to borrow a cause nobody had established or to stay silent about the state we
understand least. So the vocabulary gained a fifth non-self-healing cause rather than
the obligation being quietly dropped: that transition is announced as
`kind: needs_action` with `reason: unclassified_error`, which is the exact counterpart
of `state.detail_key: models.source.error.unclassified`. It is not a new event kind —
「a source went dead and stays dead until someone acts」 is what `needs_action` already
means, and *which* way it died is what `reason` is for — and not a widening of
`supply_interrupted`, which nulls both endpoints and would strip the feed row of the
one source it needs to open. The five non-self-healing source keys and the five
non-self-healing event causes are a bijection, checked mechanically rather than
promised (`api.md` → 「Mechanical guards the schemas cannot carry」).

Two of those three taps use routes frozen by the current contract:
`PUT /api/models/sources/<id>/credential` replaces an api_key in place and
`POST /api/models/sources/<id>/reauth` re-runs OAuth bound to the existing source
(`api.md`; the adapter already exposes `start_oauth(source_id)`). Both are
**replacement, not re-creation** — deliberately, because the existing Source identity is
referenced by configured hops and must remain stable during credential repair. `created_at` is
ordinary audit/display metadata and is not a routing guard. Recovery must preserve the Source
and every stored route position. (Top-up is the third tap
and needs no *replacement* route of ours — no credential of ours changes; it is a
link out to the vendor.)

**A normal turn never probes an action-blocked Source in hope that it recovered.**
Temporary eligibility admits the pending real request under the bounded policy
above; it does not launch an independent probe. The explicit
Source-details recovery path is `POST /api/models/sources/<id>/refresh`, the same saved
mutation defined in §4.1. It may test `needs_action` or `error` after a
user acts; a successful current observation clears the blocker without recreating or
reordering the Source. AC-3 and AC-11 use this one route and no parallel `/test` recovery
route.

**Agent-level derived `supply_status`** (computed, never stored):

Derived from the same question, so the agent level splits where the source level
splits — on whether the user owes an action:

| Value | zh (UI) | Heals itself | Meaning |
| --- | --- | --- | --- |
| `ok` | 正常 | — | serving from the intended head of the chain |
| `degraded` | 降级 | — | serving via a fallback, and/or some sources in the chain are down |
| `waiting` | 暂时全部在冷却 | **yes** | nothing runnable right now, but every blocker is an effective cooldown, live connection backoff, or an in-flight half-open owner — eligibility may return unattended; recovery still needs actual success |
| `interrupted` | 无可用来源 | **no** | nothing runnable and the effective chain is empty or at least one hop has a non-self-healing blocker: `needs_action`, `error`, `source_missing`, `model_unsupported`, or `native_cli_unavailable` |

These four values are the **only backend-level supply-health wording**. The Gateway
backend-group subtitle and the Usage page render this projection directly; neither
surface invents a parallel prose status. `takeover` is a separate display term for
§4.3's derived recoverable-fallback projection, not a fifth `supply_status` value or a
persisted field. A mechanical mirror/locale guard keeps the four status labels and the
takeover label synchronized across both locale sets.

AgentSupply also carries three orthogonal read facts. `cli_present` is the server-
authoritative per-backend executable-presence boolean; false on every backend is the
complete zero-installed-backend state, and the field proves neither login nor process
readiness. `backend_enabled` (2026-11-16, additive) says whether the backend is
switched on in Settings · Backends; the Models page draws an installed but switched-off
backend as one folded off row, without routes or wires. Every `model_supply` row
carries `has_runnable_hop`, computed with §4.3's
exact-chain live predicate. Thus `chain_length > 0 && !has_runnable_hop` is an all-stale
Route, while `chain_length == 0 && !has_runnable_hop` is structurally empty.

`interrupted` is the honest name for the state v1 could not express: the source
list or configured chain can look populated, yet *this* Agent has nothing left to call. The UI shows
「当前无可用来源」 with a cause breakdown and exactly two exits — fix the
classified items, or edit the route. `native_cli_unavailable` uses its own mirrored
detail/remedy copy for restoring the sanctioned local CLI; it is never presented as an
upstream Source cooldown.

`waiting` exists to keep the surfacing rule below consistent. An agent whose
sources are *all* in effective cooldown, live connection backoff, or half-open
ownership has nothing runnable,
but nothing is owed either —
automatic recovery can proceed without user action. Collapsing that into `interrupted` would tell the user to
repair a Source that may only need time. This does not promise that it will
recover or that a terminal request remains live. The Turn-outcome copy matrix
states when automatic recovery has ended; live progress and Source eligibility
are separate read projections. `current` is null in both states, so
neither ever renders a stale 使用中.

**Two grains, one taxonomy.** `supply_status` above is the **agent** rollup, and it
answers for that backend's *currently selected* model. The same three classes are
also evaluated per **(agent, model)** pair, as `supply_state` on the chain
(`agent-chain.schema.json`) — because the user routinely asks about a model that is
not the selected one: inspecting a chain, probing a menu item, reading why a turn
gave up. The rollup cannot answer those. A backend whose selected model is healthy
reports `ok` while some *other* menu model has nothing runnable at all, so anything
model-scoped that consults the rollup reports the wrong thing with confidence. Every
model-scoped consumer therefore reads the model-scoped field — the chain drill-in,
the probe's typed `supply` sibling, the turn record's `model_supply_state` — and the
rollup stays what its name says. One taxonomy, two grains, and only one definition of
「稍等即可」 vs 「需处理」 at each.

The predicate itself is stated **once, here**, and every contract that carries
either grain points back at this table rather than restating it: `interrupted` when
the chain is empty **or at least one blocker needs the user**, `waiting` only when
every blocker is an effective cooldown, live connection backoff, or half-open
ownership. The asymmetry is deliberate and load-bearing — `interrupted` is the
OR-branch, `waiting` the AND-branch, so a chain holding one cooling source and one
revoked key is `interrupted`. This answers what the user owes, not whether a pending
request may wait: recovery admission (§ bounded automatic recovery) waits for that
cooling source while the chain still reads `interrupted`. Reading it as "every
member needs the user" leaves that mixed chain matching neither value and, worse,
hides the action the user is owed for the revoked key behind the fact that something
else in the chain is merely cooling.

**Surfacing tiers** (the colleague test: ask for action only when action is owed):

| Class | Where the user meets it |
| --- | --- |
| self-healing (`cooldown`, `waiting`, recovery, in-turn switch) | 最近切换 feed, connector state, and the row's status pill on the Model Gateway and Usage pull surfaces. In-turn rendering is exclusively the Turn-outcome copy matrix below; this row adds no message branch |
| `needs_action`, `error`, `interrupted` | in-turn rendering comes exclusively from the Turn-outcome copy matrix; 需处理 remains on the Model Gateway and Usage pages until cleared. A blocker left behind by a turn that **succeeded** is page-and-feed only, by the row above |

`error` is named in the second row explicitly (07-29, review round 6). It was
implicitly there all along — it is a blocker, and blockers are what the row is about —
but leaving it unnamed while the status table called it 「unknown」 is how a reviewer
ends up asking, correctly, which tier an unclassified failure belongs to.

**No proactive or successful-takeover delivery** (owner rulings 2026-07-29 10:54 and
2026-08-08; the latter supersedes the 2026-08-07 afternoon notice and setting while
retaining the earlier push cut). **No resolution event is pushed anywhere, and a
successful switch produces no turn copy.** Avibe does not open or annotate a
conversation merely to report supply state. An interruption is surfaced **in the turn
that hit it**, and otherwise waits on the Model Gateway and Usage pages for a user who
chooses to inspect it. The rationale is deliberate invisibility: tokens should feel
like tap water or air, not a mechanism that competes with the user's current work. This
also aligns with the 2026-07-29 ruling that provenance is a debug affordance rather than
a conversation feature. It dissolves
the recipient problem the earlier rounds kept narrowing without closing (which scopes,
which grain of 「Agent」, what a zero-scope result means): with nothing delivered, there
is nobody to address.

What survives the cut, so the removed text is not read back in:

- resolution events are still **recorded**, unchanged in kind, cause and shape. They
  feed **the 最近切换 feed**; **source and agent status read live state, not events**
  (07-29, review round 4 — the earlier wording said the status UI reads events too,
  which contradicts the derivation rule below and would leave a recovered source marked
  affected until its event aged out of the bounded feed). A record answers 「what
  happened」; a status answers 「what is true now」, and only one of those changes when a
  source recovers silently. Recording was never the delivery mechanism; it is the record.
- `severity: info | action_required` survives as **feed/UI metadata only**: it sorts
  and styles the feed and decides whether a row reads 需处理. Nothing keys off it to
  send anything.
- the two tiers stay **cause-based, never count-based**: "zero runnable candidates" is
  not by itself a reason to put an error in front of anyone.
- **the record stays single-grained; per-backend impact is derived, not recorded**
  (orchestrator ruling, 07-29 — **supersedes** review round 8's 「expand every affected
  backend」 sentence, which existed to address a notification that no longer gets sent).
  A source-**STATE** kind — the source-health family, `cooldown` / `needs_action` /
  `skip`, and the availability form of `recover` — is recorded **once**, unattributed
  to backends: `agent` keeps its existing semantics — the discovering context, or
  `system` when nothing discovered it — and nothing in the record claims a set of
  affected backends. Source health is a property of the source, so the fan-out was
  never information the record held; it is a **live derivation** the consumers already
  have to do anyway, because configured per-model chains change after the event is written and a
  frozen set would go stale the moment one does. The feed renders those state lines
  unattributed (「relay.example 连续超时 → 暂停使用 1 小时」, as the V4/V6 frames already
  show them). **The TRAFFIC kinds are outside this rule and must not be swept into it**
  (corrected 07-29, review round 10): `switch`, `channel_switch` and the fallback-return
  form of `recover` are one backend's traffic moving, and the frozen schema states that
  two-family split itself (`resolution-event.schema.json` → `from_source`: 「TRAFFIC
  events say where the traffic went … STATE events name the one source they are
  about」). Naming the backend there is the event's own subject, not an impact claim
  about a source — which is why AC-18's frozen example legitimately opens 「Claude
  Code:」 while a shared source's failure line does not. The round-9 wording 「the feed
  renders source events as unattributed lines」 was too wide: read over the traffic
  family it contradicted a frozen example this PR does not touch.
  The status surfaces answer 「what is affected」 by asking the current question
  against current configured chains — **at two grains, which must not be collapsed** (corrected
  07-29, review round 9). The SOURCE grain: **a backend has affected supply when a
  source that is blocking *now* appears in the capability chain of at least one of its
  protected models** — the (backend, model) test `api.md`'s supply guard already
  computes from its four-fact union. The AGENT grain is narrower, and is what an agent
  status pill reads: **the chain it evaluates is the chain of the model that Agent
  effectively runs** — its explicit `agents.<name>.model`, or the
  `agents.<backend>.default_model` it inherits (ruling #4's effective-model rule) —
  never the protected union. **A grain says which chain to read; it never says which
  class comes out** (corrected 07-29, review round 10). The class is the taxonomy's,
  and this paragraph now says so **without restating it** (corrected again 07-29, review
  round 12 — the round-10 wording claimed not to restate the predicate and then restated
  it, as 「nothing runnable and at least one blocker needs the user」, which silently
  dropped the OR-branch's other half: a **structurally empty** chain has no blocker at
  all, so a forced deletion or an emptied chain would have fallen out of `interrupted`
  and lost the 需处理 state and the in-turn explanation the user is owed. The table and
  `agent-chain.schema.json` both carry the empty-chain case; a restatement that has to be
  kept in sync with two of them is the defect, not the wording). **Read the class off the
  table above** — that is the same 「point back rather than restate」 rule every contract
  carrying either grain already follows. Round 9 wrote blocking-source *membership* as the test,
  which reported `interrupted` for the ordinary fallback — source A revoked, source B
  still serving — where the table says `degraded` and the turn goes straight through.
  Membership is not exhaustion, and the one place the predicate lives is that table.
  The union is deliberately wider than the live selections, so evaluating it at the
  Agent grain would render an Agent affected over a ticked-but-unassigned menu model,
  which is exactly the case AC-9's Case A forbids (`model-hub-implementation.md`, AC-9). Both halves are
  current-state reads, and both are load-bearing
  (07-29, review round 3): chain membership alone folds a *historical* event against a
  *current* chain, and since a recovered source normally stays in the same configured
  chains while the failure event stays in the bounded feed, that predicate would pin the
  pill to 「affected」 for as long as the event is retained — a recovery could never
  clear it. The event is what the **feed** renders; it is not what the **pill** reads.
  The pill reads the source's live blocking state — the same **contracted** facts the
  configured-chain executor checks before invoking each effective hop: `state.status` and,
  for a cooling-down source, `state.retry_at` (`source.schema.json`), surfaced per chain entry as
  `runnable` (`agent-chain.schema.json`). **No `blocked_until` field exists anywhere in
  the contracts** (corrected 07-29, review round 9: the earlier
  `blocked_until` / disabled / credential-invalid wording named a field the frozen
  schemas never defined, and a source-level `disabled` the frozen source contract does
  not express at all — `state.status` admits only `active | standby | cooldown |
  needs_action | error`, of which `cooldown`, `needs_action` and `error` are the blocking
  ones, and `source.schema.json` carries no enablement field (corrected again 07-29,
  review round 15: the round-9 text named `disabled` as a `state.status` value, inviting a
  `status == "disabled"` predicate that never matches)) — so a source that has recovered
  stops contributing to any pill on the next render, with no event written to say so and
  none needed. That test is the
  consumer's, evaluated at render time; it is not a field.
  Note that the configured-chain grain is what makes it right: Source inventory alone
  does not mean a backend uses that Source. Only an exact effective hop creates impact, so
  an unrelated Source failure cannot mark a backend degraded. A **backend-scoped** kind
  (`supply_interrupted`, whose cause is that backend's configured route) still names
  exactly the one backend it is about, because
  there the backend *is* the subject of the event rather than a consequence of it.
  If some later consumer genuinely needs a recorded affected-set, it gets a field then,
  with the evidence that derivation was insufficient — not speculatively now.
- **which named Agents an interruption is about** is narrower still, and it is now a
  question the delete guard and the confirm dialogs ask rather than a delivery one:
  `SupplyGap.agents` resolves the Agents whose **effective** model is the one that
  loses supply — including the Agents that inherit the backend default, since those
  Agents do use the model — and it is **allowed to be empty**, because the protected
  set is deliberately wider than the live selections: it protects a model the user
  ticked and assigned to nobody, which is right for refusing a delete. An empty list is
  a correct answer, not a missing one.

The event carries no recipient, channel, platform, or audience field — it never did,
and after this ruling nothing would want one. The feed is a record of what happened to
supply; it is not an outbox.

**Turn-outcome copy matrix (authoritative and exhaustive; owner ruling 2026-08-09).**
In-turn copy is a
projection of the recorded terminal outcome plus only the discriminator named in this
table. Prose, emitters, and UI code may reference the selected row but cannot assert a
switch, remedy, or message branch absent from it.

| Decision | Terminal outcome | Exhaustive discriminator | Route/source fact | In-turn rendering |
| --- | --- | --- | --- | --- |
| `turn.served` | `served` | any, including a transparent fallback | the turn completed; any switch is only a pull-surface record | silent: no Error, warning, info notice, or appended action tail |
| `turn.exhausted` | `exhausted` | final model `supply_state` from the §4.5 taxonomy | fallback walked to the end; no attempt completed | `waiting` renders `models.launch.waiting`; `interrupted` renders `models.launch.interrupted` with the classified blockers. If every hop is a Hub Source whose saved state only the person clears, the answer is final (400 for Codex, 424 for the others); any other route answers 503, so the client comes again |
| `turn.model_unavailable` | `exhausted` | a model-specific refusal exhausted the route before output | no Source health change | name the actual rejected model and its Source when attributable, otherwise the model alone |
| `turn.refused` | `exhausted` | every attempted Source refused this request (unclassified 403), before output | no Source changed state | name the refusing Sources in attempt order; retry or choose another model |
| `turn.streamed_refusal` | `failed_terminal` | a Source refused the request after output | no replay or Source change | name the refusing Source |
| `turn.request_nonfallback` | `failed_terminal` | any non-fallback request-level failure, plus optional `upstream_detail`: the upstream error envelope's `message`, credential-redacted, whitespace-collapsed, and bounded to 400 characters by L1 | the attempted Source remains runnable and no switch occurred | without `upstream_detail`: `models.launch.request_incompatible`: this request is incompatible; switching Sources will not help. With it: `models.launch.request_incompatible_detail`, the same claim followed by the upstream text verbatim so the user can act on the real cause (for example a client-version floor) |
| `turn.engine_down` | `failed_terminal` | local `engine_down` at any request phase, including after an upstream attempt or streamed output | no Source is blamed or mutated; no replay or next-hop walk occurs | `models.errors.engine_down`; after output began it also states that this turn's output may be incomplete |
| `turn.engine_locked` | `failed_terminal` | local `engine_down` while the engine's journal says that it was given up, for a request that does not wait | as `turn.engine_down`; every other request waits (`engine_does_not_start`) while the engine is tried again ever more rarely, or a person's Retry starts it, so the answer here is final (400 for Codex, 424 for the others) and no client asks again | `models.launch.engine_locked`, with Models as the next step |
| `turn.streamed_fallback` | `failed_terminal` | streamed fallback-class Source failure, plus `source_transition_persisted: boolean` recording whether its cooldown or `needs_action` transition was committed | replay is forbidden. When `source_transition_persisted=true`, render `models.launch.retry` only when live inspection of the same effective chain makes a different hop current for the next turn; otherwise no switch exists. When `false`, attempt history remains committed, no switch/current change is claimed, and the existing config-recovery warning owns remediation | persisted with a different current hop: “The next turn has switched Sources; retry.” Persisted with no runnable hop: use the same `waiting`/`interrupted` rendering selected for `exhausted`. Not persisted: `modelHub.errors.stream_interrupted`, with no route-change or new-remedy claim |
| `turn.no_candidate.unconfigured` | `no_candidate` | configured chain is empty | no Source was attempted because no hop is configured; sending the same input again cannot succeed until a Route is configured, so it waits for an explicit retry instead of automatic startup retries | `models.launch.route_unconfigured`, naming the requested model and pointing to Models |
| `turn.no_candidate.set_aside` | `no_candidate` | configured chain is empty because the route's only Sources were set aside on downgrade | no Source was attempted because this version cannot use the set-aside Source(s); sending the same input again cannot succeed until Avibe is updated or another model is chosen, so it waits for an explicit retry instead of automatic startup retries | `models.launch.route_set_aside`, naming the requested model and set-aside Source(s) and pointing to Models |
| `turn.no_candidate.unlisted` | `no_candidate` | configured chain is empty because the requested model is not in the backend's model list and keeps no manual Route the backend can address (OpenCode addresses only listed rows) | no Source was attempted because the backend no longer offers this model; sending the same input again cannot succeed, so it waits for an explicit retry instead of automatic startup retries. The id is no model of this backend, so no `supply_interrupted` event is recorded | `models.launch.model_unlisted`, naming the requested model and the backend and asking the user to choose another model |
| `turn.no_candidate.blocked` | `no_candidate` | configured chain is nonempty and model `supply_state` is `waiting` or `interrupted` | no Source was attempted because every exact hop is currently blocked | derive copy from the exact blocker set and reuse `_launch_failure` remedies: reauthorize, replace the key, or top up; `waiting` uses `models.launch.waiting`, while `interrupted` uses `models.launch.interrupted`. A chain of Hub Sources that all need the person launches, and the gateway says it once with a status clients do not replay (400 for Codex, 424 for the others); a message from a topic is refused before the launch and given back there |
| `turn.canceled` | `canceled` | the turn FSM, never a transport inference, settled Stop/cancel | no Source failure or route switch is fabricated | no Model Hub supply copy; the existing turn-canceled surface owns the message |

The matrix supersedes the earlier unconditional 「下一回合已自动换线」 sentence. Its
outcome/discriminator → copy-key relation is closed in the final mirror registry and
checked mechanically against both `vibe/i18n` locale files. A new outcome, discriminator,
or supply message ships as one new matrix row plus its enum/key/mirror fixtures; none may
land as standalone prose.

**Unlisted-model summary (owner product review, 2026-11-12).** The
`turn.exhausted`, `turn.request_nonfallback`, `turn.streamed_fallback`, and
`turn.no_candidate.blocked` rows also accept display-only `passthrough_model`:
the hop that failed last sent a model id its Source's listed inventory did not
hold when that hop was admitted, whatever the Route origin (an explicit manual
hop is now the only way to forward such an id), and it received an upstream
HTTP refusal (not merely a connection failure). `{model}` names that hop's exact
target id, so a mapped target or a fallback hop is attributed exactly.
Their registered `passthrough_model_key` selects
`modelHub.launch.passthrough_model_unlisted` instead of the ordinary summary and
upstream suffix: “The provider doesn't list {model}; try another model.” Source
names, each attempted status, and safe upstream text remain in the existing
collapsed failure details. This is inventory context, not proof of why the
provider rejected the request. The summary itself changes no outcome, wire marker,
retry, recovery window, Source state, or input holding. Under the §4.3 unlisted-target
amendment, a 5xx `server_error` on such a hop already ends as
`turn.request_nonfallback`, so that is the row where this summary normally appears;
the other rows carry it only when the last failing unlisted hop fell back for another
classified reason, such as a rate limit.

`upstream_detail` is display-only text. It is never read by classification and
never written to resolution events or probes. Owner decision (2026-10-07): an upstream
refusal that only says "server error" cannot be diagnosed, so persisted provenance keeps
it per attempt (`failed_attempts[].upstream_detail`, `terminal_error.upstream_detail`),
each failed Hub attempt logs it once, and the `turn.exhausted`,
`turn.no_candidate.blocked`, and `turn.streamed_fallback` rows append the last
fallback-class failure of the pending request to their summary copy. A refusal with a
valid upstream HTTP status (300–599) renders
`modelHub.launch.last_upstream_failure` (Source, HTTP status, text). A protocol-level
refusal carried inside an HTTP 2xx SSE envelope renders
`modelHub.launch.last_upstream_failure_without_status` (Source, text); the envelope's
HTTP 2xx status is not presented as the upstream status. The engine's own transport
envelope (`network_failure.transport_before_first_byte`) carries no upstream status and
renders `modelHub.launch.last_connection_failure` (Source, text), and Failure details
labels that text as a connection error, never as what the upstream said. The text is the same projection in every place:
credential-redacted, C0/C1 and Unicode Bidi_Control characters removed,
whitespace-collapsed, and bounded to 400 characters.

For `turn.engine_down`, an optional `local_error_detail` carries the numeric OS
errno and its system message, such as `[Errno 28] No space left on device`.
It does not change summary copy or classification. The exact Turn retains it
in `terminal_error.local_error_detail` and the failure notification's metadata.
The existing collapsed notification details display it even when the provenance
read is unavailable. Only recognized OS errno values produce this field; paths,
arbitrary exception strings, request bodies, and credentials are excluded.
Existing provenance attribution and details authorization rules still apply.
Installation, installed-runtime inspection, and invocation preserve the code,
including process-record/health failures and local response-buffer errors.
Invocation outcomes carry optional numeric `os_errno` without changing the
existing completed-handle, stream settlement, or Source-health contracts.

`source_transition_persisted` is an optional backend projection fact whose presence is
required only for `turn.streamed_fallback`. UI consumers deliberately do not consume it:
the selected copy key already carries the complete user-visible truth, following the
same optional-consumer discipline as `AgentSupply.routes`. It does not change
`contract_version`, which is `9`.

One asymmetry has to be named, because it is easy to implement wrong: an Agent can enter
`interrupted` with **no Source changing state at all** — its route is unconfigured, a
configured Source was deleted, its exact model stopped being callable, or its native
CLI process is unavailable. Every other entry in the feed is keyed on a Source, so that
transition gets its own Agent-scoped event kind (`supply_interrupted`) with the exact
`route_unconfigured | source_missing | model_unsupported | native_cli_unavailable`
reason instead of borrowing a credential or quota reason. It fires once on the
transition, never once per starved turn. Its counterpart guard is on every explicit
route mutation: the response reports every selected model whose configured chain would
be emptied. Note the grain — per `(backend, model)`, not per backend. **"Selected" is
deliberately wider than 「已勾选」**: it is the union of an open menu's checked entries,
every menu model with a configured route, `agents.<backend>.default_model`, and each
enabled Vibe Agent's own `model`.
The protected identifier is always the **menu model**, never a hop's upstream
`model_id`, because the menu model is what an Agent can run and what the chain query
addresses. A configured chain that no Agent currently selects still represents deliberate
configuration and remains protected from a silent Source deletion; its
`SupplyGap.agents` list may correctly be empty. `api.md` → DELETE carries the full set
and the confirm copy names affected Agents when any exist.

Exact-hop referential integrity is a separate guard from the supply-gap calculation.
A non-forced Source DELETE refuses whenever any configured chain names that Source, even
when a later hop still supplies the menu model, and returns `source_in_route_chain`
plus ordered `would_remove_hops` entries naming each `(backend, menu_model,
source_id, model_id)` reference. `force=true` with that refusal's exact
`would_remove_hops` and `would_interrupt` arrays is an explicit cascade confirmation:
the same transaction deletes the Source and every exact hop that names it across every
backend route, while the identity and relative order of all surviving hops remain
unchanged. If pruning removes the final manual hop, remove that key and recompute the
inherited plan before calculating effective removals, supply gaps and transport targets.
Any resulting protected-model gap is reported through the existing
`would_interrupt` projection alongside `would_remove_hops`. Each `RouteHopRef` also
carries one-based `position` in that named Route before the attempted mutation;
reporting sorts by backend, menu model, then that position, and a forced success repeats
the same references and positions as its refusal. This explicit cascade is
not the silent side effect prohibited by §2; without the confirmation, neither the
Source nor any chain changes.

Every Source/inventory mutation compares the before and staged-after effective plans
under one commit lock. Inventory disappearance can change an automatic matching tier;
it never invalidates an explicit API-key manual invocation by itself. Subscription
model-membership admission remains unchanged. Explicit retirement
excludes the exact pair, while manual inventory deletion removes matching evidence
without deleting explicit API-key hops; subscription admission remains unchanged.
Learning inventory may add matching inherited hops to a previously empty plan,
without changing saved intent. Losing the final automatic inventory match removes
that hop; API-key manual admission is not an automatic fallback. This applies to
active Hub plans and dormant Direct plans alike.
Explicit manual-hop invalidations, disappearance of existing inventory matches, and
new protected-supply loss remain guarded. Other mutation guards, including Source
deletion, default membership and Restore, continue to compare all effective removals.
Refusals report complete destructive removals and protected supply loss in the
existing arrays. Forced success must match both echoed arrays and
preserves surviving nonempty manual intent; Source deletion removes its actual references.
Every final-hop removal, including catalog reconciliation, uses the same normalized
planner. Normal saves persist the canonical sparse map; pure reads/preview never write.
Automatic recomputation never persists a generated route or rewrites nonempty intent.

**Guard confirmation totality matrix (authoritative and exhaustive; owner subtraction
ruling 2026-08-11 20:35, with direct-Route scope corrected at 21:14).** The shared layer
recomputes under the atomic commit boundary. For Source, inventory, default-membership and Restore mutations, a
guarded-impact plan is nonempty when the staged mutation has at least one
`would_remove_hops` or `would_interrupt` item. For `mutation.route_replace`, only a
nonempty `would_interrupt` activates the plan for nonempty manual replacement; empty PUT
instead uses `mutation.route_restore` and its exact effective-removal/supply guards.
For nonempty replacement the refusal also reports its submitted
removals, but a visible noninterrupting removal is ordinary success and reports those
items only as `removed_hops`. Confirmation is only the client's unchanged echo of the
two refusal arrays; no token, digest, version receipt, or server-side confirmation state
exists.

| Decision | `force` | Recomputed plan | Echoed refusal plan | HTTP/API result |
| --- | --- | --- | --- | --- |
| `guard_decision.unforced_no_impact` | false | empty, including visible noninterrupting nonempty-manual `route_replace` removals | absent or supplied; echo is inert | ordinary mutation success |
| `guard_decision.unforced_confirmation` | false | nonempty | absent or supplied; echo is inert | HTTP 409 `GuardRefusal` with the current plan |
| `guard_decision.forced_no_impact` | true | empty | absent, exact, or stale | ordinary mutation success; `force` and any echo are inert because no guarded impact remains |
| `guard_decision.forced_confirmed` | true | nonempty | both arrays exactly equal the recomputed plan | commit once and return the matrix row's success envelope |
| `guard_decision.forced_unconfirmed` | true | nonempty | either array absent or either array differs | HTTP 409 `GuardRefusal` with the newly recomputed plan; remove nothing |

Every destructive guarded impact that commits therefore exactly matches the echoed plan. Every
409 carries a nonempty current plan and mutates no Route. A previously refused request
that now recomputes to an empty plan, including one carrying its old plan echo, follows the
ordinary success path without a fabricated guard error or request-validation variant.

**Guard error-plan relation (authoritative and exhaustive; owner ruling 2026-08-11
21:58).** The lead error always names a nonempty array that proves the refused impact;
the other array remains a complete projection and may independently be empty or nonempty.

| Decision | `error` | Required nonempty plan array | Other array |
| --- | --- | --- | --- |
| `guard_error.source_in_route_chain` | `source_in_route_chain` | `would_remove_hops` | `would_interrupt` remains complete |
| `guard_error.source_model_in_route_chain` | `source_model_in_route_chain` | `would_remove_hops` | `would_interrupt` remains complete |
| `guard_error.backend_model_in_route` | `backend_model_in_route` | `would_remove_hops` or `would_interrupt` | each array remains complete; a model-list save whose only impact is removing rows enabled Agents select carries only `would_interrupt` |
| `guard_error.source_last_supplier` | `source_last_supplier` | `would_interrupt` | `would_remove_hops` remains complete |

**Source-mutation envelope matrix (authoritative and exhaustive; owner rulings
2026-08-09, confirmation binding simplified 2026-08-11 20:35).** These are all Source/inventory mutations, including writes that cannot
remove supply. Prose may describe their guard rationale but cannot define a request or
success envelope outside this table. Omitted `force` is false; every reported array is
present even when empty.

| Decision | Mutation | Request | Guarded `409` | Success |
| --- | --- | --- | --- | --- |
| `mutation.source_metadata` | change Source metadata/Base URL | `PATCH /api/models/sources/<id>` with `{display_name?, base_url?, force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` | `{error, would_remove_hops: RouteHopRef[], would_interrupt: SupplyGap[]}` | `{source: Source, removed_hops: RouteHopRef[], interrupted: SupplyGap[]}` |
| `mutation.credential_replace` | replace API key | `PUT /api/models/sources/<id>/credential` with `{key, force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` | same guarded `409` | same Source success envelope |
| `mutation.source_refresh` | refresh/recover saved Source | `POST /api/models/sources/<id>/refresh` with `{force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` | same guarded `409` | same Source success envelope |
| `mutation.model_create` | create a user-authored model entry | `POST /api/models/sources/<source_id>/models` with `{model_id, display_name?, reasoning_efforts}` | not guarded: it creates one new exact `id` with `origin: "manual"` and changes no existing `id`, `origin`, or Route | `{source: Source}` |
| `mutation.model_efforts` | replace one model entry's capability list | `PATCH /api/models/sources/<source_id>/models/<model_id>` with `{reasoning_efforts}` | not guarded: it changes no `id`, `origin`, or Route | `{source: Source}` |
| `mutation.model_delete` | retire a discovered pair or remove manual matching evidence | `DELETE /api/models/sources/<source_id>/models/<model_id>` with `{force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` | same guarded `409`; recompute effective impact after retirement or evidence removal; manual deletion preserves explicit hops | same Source success envelope; discovered success preserves the row with `retired: true`, manual success removes it |
| `mutation.source_delete` | delete Source | `DELETE /api/models/sources/<id>?force=<bool>` with body `{would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` | same guarded `409`; a nonempty recomputed plan commits only when both arrays exactly match | `{removed_hops: RouteHopRef[], interrupted: SupplyGap[]}` after atomically pruning the Source from every backend Source order and every Route chain while preserving each survivor order; the deleted Source is not returned and legacy `{ok}` is invalid |
| `mutation.route_replace` | save one model's nonempty manual override | `PUT /api/models/agents/<backend>/chain?model=<id>` with `{hops: RouteHop[], force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}` and nonempty `hops`; accepted empty input instead uses `mutation.route_restore` | only for this nonempty manual write, when `would_interrupt` is nonempty: `source_last_supplier` in the same guarded `409`, including all submitted removals; noninterrupting removal is ordinary success because it is the user's visible direct edit | `{chain: AgentChain, removed_hops: RouteHopRef[], interrupted: SupplyGap[]}`; noninterrupting removal needs no wire confirmation, and survivor order is the submitted nonempty order |
| `mutation.route_restore` | restore inherited routing for one model | `DELETE /api/models/agents/<backend>/chain?model=<id>` with optional `{force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}`; an accepted empty-hop PUT on that same route is equivalent | same guarded `409` for actual effective removal or protected-supply loss, identically for DELETE and empty PUT | `{chain: AgentChain, removed_hops: RouteHopRef[], interrupted: SupplyGap[]}`; normalized absent key is idempotent; admission, leases and rollback are shared |
| `mutation.default_sources` | replace backend default membership/order | `PUT /api/models/agents/<backend>/sources` with `{order: string[], force?: boolean, would_remove_hops?: RouteHopRef[], would_interrupt?: SupplyGap[]}`; compatibility `POST .../chains/reorder` accepts optional order and the same guards | same guarded `409` for effective removal or protected-supply loss; pure reorder needs none | `{agent: AgentSupply}`; preserve manual arrays; omitted reorder order returns current projection |

The request carrier shown in each row is the only one. The final `api.md`, server/client
envelopes, confirmation UI, and route tests mirror this matrix row-for-row.
The default-sources and restore rows use the same exact-plan confirmation protocol.
Generated before/after hops determine reported positions and losses; `AgentSupply.routes`
continues to carry only manual intent. Background inventory changes recompute automatic
routes and keep explicit pairs callable unless explicitly retired or otherwise blocked.

Native and Hub OAuth re-authentication retain acknowledgement before irreversible login.
After authentication, credential and available inventory commit without rollback.
Report resulting effective supply gaps. Missing API-key inventory does not itself make an
explicit model unsupported; subscription targets retain existing membership checks; credential, Source, retirement and channel blockers retain
their existing reasons and health taxonomy.

**Turn provenance.** Each turn whose attribution is **exact** records the model@source
that served it — the write rule below is what 「exact」 means, and it is the promise's
scope, not a caveat on it — and that record is readable through a contracted route.
**It has no chat surface** (owner
ruling 2026-07-29 14:03, superseding the earlier 「per-turn detail in the conversation
surface」 phrasing): users should be unaware of supply machinery, so provenance
inspection remains a **debug affordance** and appears neither in the Web transcript
nor on any IM platform. The Recorded Error Detail Closure (`0de3d2f47`/`9cb9ebb53`)
authorizes the route dialog's Latest recorded turn panel, superseding the earlier
post-v3-only placement. It shows the latest retained exact turn's terminal error,
not every request and not an error inferred from today's chain.
Mid-stream failure rendering comes only from §4.5's Turn-outcome copy matrix; this
provenance section does not infer or announce a switch. A Source left needing repair
still surfaces as 需处理 on the Models page, not as an appended turn message.

This promise needs an interface, not just a paragraph, so the frozen contract carries one:
`turn-provenance.schema.json`, existing GET `/api/models/turns/<turn_id>/provenance`,
and on-demand GET `/api/models/agents/<backend>/provenance?model=<id>`.
The latter uses the standard v10 envelope and returns the latest persisted retained
record matching backend/requested model, regardless of outcome, or null. It never
starts/syncs the engine or adds history to AgentChain. The existing
`BoundedProvenanceStore` remains the sole owner, with atomic writes and 500-record
retention. Provenance is written when the turn resolves and stays readable after the
process exits while retained, because "which source paid for
this turn" is a billing question the user asks days later, not just live. A turn
that switched sources mid-flight lists every attempt in order, so the record
explains the switch rather than merely naming the winner.

Turn resolution joins FSM completion with settlement of its already-attributed
gateway requests. Receiving a terminal protocol frame is not proof that the
gateway has finished recording the transport result. Closing a turn therefore
closes new attribution admission but retains owned request identities until
their terminalizers finish. Finalization is exactly once, bounded by existing
teardown policy, and preserves cancellation/failure precedence and subsequent
turn ordering without blocking unrelated Sessions. The existing service outcome
remains the only Hub success authority; see `model-hub-routing-modes.md`,
Joined Turn Finalization. No Session-text inference or new history store is used.

**Recorded-error diagnostic selection (authoritative and exhaustive).**
New terminal-error records may retain observed `http_status` (100-599 or null) and
`upstream_error_code` (recognized upstream code or null). Historical records may omit
both without rewriting. The diagnostic selection below does not change classification,
fallback, specificity ranks or Source health. Arbitrary upstream strings, messages,
bodies, headers and credentials are never persisted for the panel.

| Decision | Condition | Recorded upstream_error_code |
| --- | --- | --- |
| `recorded_error.specific_model_not_found` | model_not_found was observed and the classified result is upstream_request_invalid | model_not_found, including when a generic invalid_request_error type was also observed |
| `recorded_error.known_code` | the preceding row does not apply and at least one observed code belongs to UPSTREAM_MACHINE_ERROR_CODES | first recognized observed code in the existing machine-code specificity order |
| `recorded_error.no_safe_code` | neither preceding row applies | null; never reconstruct a code from a reason or the current route |

D28 mirrors this decision table. Enum membership is separately enforced by the backend
consuming test `tests/test_model_hub_provenance.py::test_terminal_diagnostic_schema_uses_the_production_machine_code_authority`,
which compares the schema code enum minus null with production
`classification.UPSTREAM_MACHINE_ERROR_CODES`. Null is allowed separately, not added
to the production vocabulary. A later retained turn without terminal_error clears the
panel's older error. The panel and its details use the same record's timestamp and exact
historical Source/model, including deleted Source ids; missing codes use generic reason
copy. The dialog invalidates pending reads on close or model change and exposes retry
after read failure. Cancel/Restore/Save never rewrite history.

**The write rule is: record only when the attribution is exact** (07-29 15:07 ruling,
guarded 16:35). The gateway credential is minted per **process scope**, and the turn is
resolved from that scope through the turn FSM. When the scope holds exactly one active
turn **and no untracked caller is sharing it**, the attribution is a determination and the
record is written; concurrent turns — or any use of that scope the FSM cannot see, which a
shared transport makes possible — mean **no provenance record is written at all**. One
tracked turn is not the same as one user, and a rule that conflated them would license
exactly the misattribution this design exists to remove. Absence is honest, and it is all
that remains — a healthy attempt emits no transition event either. `turn_id` therefore
stays required, and nothing in this interface marks a degraded grain, because no record
has one. **The correlation mechanism itself — scope keys, token registry, the FSM
lookup — is designed and owned by L3** (07-29 16:20 ruling): see L3's design note,
bounded by the invariants in `model-hub-implementation.md` §3. This spec fixes what must
be true of the record, not how the attempt is tied to the turn.

**The same rule bounds which turns v3 records at all: no FSM truth → no record**
(07-29 15:42 ruling). Exactness is resolved through the turn FSM, so a turn the FSM
does not track cannot be recorded exactly — and v3 does not record it approximately.
**IM and CLI turns write no provenance in v3**, and this spec states that limitation
rather than implying a coverage it does not have. The loss is debug-marginal because
the *other* half of the trace is channel-independent: the source-grained
resolution-event feed covers every channel, so an IM turn's failures and switches still
appear in the feed even though its per-turn attempt list does not exist. **Post-v3
candidate**: extend FSM registration to the IM and CLI dispatch paths — provenance then
follows for free, because the write rule above is path-agnostic and needs no change when
coverage widens.

**That interface covers Gateway-mode turns** (07-29, review round 8): a `served` record
requires a `source_id` matching `^src_`, and a Direct-mode turn runs from native
configuration with no `Source` row to name — so 「每个回合都有记录」 is satisfiable
inside Gateway mode and unsatisfiable outside it without fabricating a source. Existing
installations with no Model Hub state start in Direct until the user explicitly switches
that backend (§6), which makes this a first-class onboarding case rather than an edge
case left to the implementer to discover.
Whether a Direct turn gets a no-source provenance representation or the route answers
「此回合无网关记录」 is an implementation requirement recorded as **AC-1** — a question
about the record and the route only, since 14:03 left no affordance to render it.
**Neither branch licenses silence** (07-29, review round 8): the every-turn promise above
is scoped to Gateway-mode turns by the paragraph that opens this one, and a Direct turn must
still answer the contracted route with a documented payload or a documented error — what
it may not do is come back indistinguishable from a turn whose provenance was never
written. The current contract chooses and tests the representation; v3 does not reopen
it. Cancellation remains FSM truth rather than transport inference.

The five recorded outcomes and their exhaustive discriminators are defined only by
§4.5's Turn-outcome copy matrix. Provenance mirrors that closed outcome set rather than
reclassifying it. `no_candidate` carries an empty attempt list; `canceled` may retain an
unambiguously attributed interrupted-at-cancel attempt but never fabricates a Source
failure. Attribution-ambiguous attempts remain absent under AC-4's control fixture.
The terminating attempt is recorded in exactly one place — failed
attempts in an ordered list, the served attempt in its own field, the terminal error
in a third, at most one of the latter two ever populated, the full sequence
reconstructible by appending. That is a shape decision rather than a validation one:
it makes 「两个成功者」, 「成功者不在最后」 and 「摘要指向列表里没有的来源」 impossible to
write down, instead of invariants prose asks every implementer to respect.

### 4.6 Route intent storage and mutation

The canonical sparse `routes` map stores only nonempty manual overrides:

```json
{
  "sources": {"order": ["src_default01", "src_default02"]},
  "routes": {
    "explicit-model": {"hops": [{"source_id": "src_default02", "model_id": "upstream-id"}]}
  }
}
```

Other model ids have no key and follow §4.2. Manual sources may be eligible Sources
outside the default subset. Preserve every nonempty override and exact array, including
stale and dormant OpenCode entries. A legacy input such as `{"hops": []}` remains valid
but normalizes to key absence, never a disabled model. Validate the original supported
shape and identifiers before normalization; malformed values must not become automatic.
Older shapes use the safe loader and explicit historical intent where available, never
inference from Source order. Preserve catalog identities and unrelated config on load/save.
The same pure planner treats valid empty values as absent even in directly built config.

GET chain and chains return effective hops with `manual_override` and `route_origin`.
PUT chain persists only a nonempty submitted override; an accepted empty array uses
the same operation as DELETE, including exact guards, idempotency, admission, leases
and synchronization rollback. DELETE removes the key and recomputes defaults.
POST chain/preview requires
`{manual_override: null | {hops: RouteHop[]}}` and returns the same AgentChain read
envelope without persistence, events, engine startup/sync, credentials or upstream
egress, even with runtime stopped. Empty draft input is accepted and normalized to null.
Output `manual_override` is nonempty or null; output `AgentSupply.routes` omits empty
values. An actually empty inherited plan alone has null origin. Output-only `minItems: 1`
must not reject empty PUT/preview inputs or supported old config before normalization.
Reads are pure; the next ordinary save writes the normalized sparse map.

Restore automatic or removing the final manual hop changes the draft to inherited and
previews its actual target/origin. Undo restores the previous unsaved draft and intent.
The dialog opens directly editable without pinning inheritance. Actual edits or
explicit Pin current route stage manual intent. Cancel changes writes nothing,
keeps the dialog mounted and rereads saved authority; Close dismisses. Unchanged
normalized intent cannot Save. Save sends DELETE for inherited intent or PUT for nonempty manual,
consumes the authoritative mutation envelope, retains failed drafts and follows the
existing exact-plan guard/reconciliation protocol. Sources PUT and compatibility
chains/reorder update defaults only, preserving manual arrays and using effective
removal/supply guards. §4.5 fixes the exact request and response fields.

The full-list model PUT keeps its three-way merge. Caller additions are the ids in the
desired list but not its baseline; only one still absent from the latest stored list is
added without a route key, so a concurrently added row and its manual intent survive untouched. For caller additions,
the optional `expected_suppliers` map echoes the picker's ordered `(source_id, model_id)`
projection. The server recomputes every listed projection before staging the mutation. Any
difference refuses the whole write with `candidate_suppliers_changed` and a `changed` map
containing the current projections for the differing ids.

Backend catalogs also persist `removed_model_ids: string[]`. Removing any row adds its id
to the set; explicitly adding that id removes it. A catalog written without this field
loads with an empty set and reconciles normally. The controller re-reads the bundled
catalog, remote cache file, and installed CLI cache before every Model Hub agent read or
mutation and at startup. CLI cache participation follows the controller's executable
presence probe independently of backend enablement. It records the content-hash generation
it last reconciled, so a changed generation is applied within that request without any
notification from the UI process. A partial snapshot only exposes fewer built-ins at that
moment; it never infers a removal or tombstone. Each snapshot change adds, but never
removes, missing built-ins not in the set, in snapshot order among built-ins already present
(or at the menu tail when none remain), seeds snapshot label and reasoning efforts, and
leaves each new row automatic without seeding route keys. Remote-catalog payload, validators, success, failure,
and backoff state are keyed by the configured catalog source. Model catalogs contain
explicit models only; backend-native default selections are not projected. See
`avibe-owned-model-selection.md` for the model-selection contract.

A write validates every newly introduced or changed exact pair before commit. An exact
pair already present in the persisted array may be retained or reordered even when a
later inventory or process change currently annotates it non-runnable; retaining or
moving that unchanged pair does not reclassify it as a new mapping. Its live reason
remains visible until the Source recovers, the user removes or changes the pair, or a
guarded cascade removes it. Source deletion follows §4.5's transaction: a non-forced
delete refuses while any route names the Source; a confirmed delete removes all such
hops across all backends and preserves survivor order.

There is no separate `mappings` field or second persisted policy discriminator.
A manual hop's differing model id is the mapping itself. Automatic Claude alias
matching is confined to §4.2's existing parser; manual API-key forwarding preserves the target id.
All read and write wrappers expose the same GET/PUT/DELETE/preview operations and
server-authored fields. Historical TurnProvenance keeps its exact attempts and remains
readable for released versions through 10 without requiring new route fields.

### 4.7 Downstream — Agents

| Agent | Menu | Notes |
| --- | --- | --- |
| Claude Code | fixed (built-in model IDs) | each built-in menu model owns one exact configured route chain; adding new menu entries belongs to the deferred Configure Agents module |
| Codex | fixed | same |
| OpenCode + future in-house agents | open | uses exact configured route chains; supports user-defined model entries |

### 4.8 OpenCode identifier scheme (v4, owner-approved 2026-09-04; supersedes the 07-23 lock)

An OpenCode menu id is the **bare canonical model id** — the same identity rule Codex uses
(`canonical_model_id`), unique per backend, slashes allowed when the upstream id carries them
(`moonshotai/kimi-k2`). The `provider/model` scheme of 07-23 (standard vendor segment, single
`custom/` fallback) is retired: it existed to keep ids stable across Gateway/Direct switches,
and under v4 the two modes no longer share a namespace at all (§4.8.3).

1. **Native protocol is a field, not a prefix.** Every OpenCode `BackendModel` row carries
   `native_protocol ∈ {openai_responses, anthropic}` (`gemini` is a reserved future value and is
   not admissible until `avibe-gemini` ships). The server derives it from the model id's
   vendor family through the repo-owned vendor map, looked up on the id's last `/`-separated
   segment so a namespaced id (`anthropic/claude-sonnet-4-6`) finds its family (`anthropic`
   family → `anthropic`, everything else → `openai_responses`), and proposes it with every
   picker candidate and models.dev match; a typed id defaults to `openai_responses`; the save
   stores what the client sends. It is editable only in the model editor, as its last
   field, shown for OpenCode rows only. It is never shown in a list, picker, row, chip, or
   badge: it is a mechanism of the product, not information the user acts on.
2. **Canonical OpenCode reference = `<overlay provider id>/<menu id>`.** The overlay provider
   id is a fixed function of `native_protocol`: `avibe-openai` for `openai_responses`,
   `avibe-anthropic` for `anthropic` (`avibe-gemini` reserved). This composite is how Avibe
   addresses OpenCode (its `providerID`/`modelID` split on the first `/`, its config `model`
   field, its session records). Avibe's own surfaces show the menu id; the composite appears
   only where a user needs to reference the model outside Avibe.
3. **Two modes, two worlds.** In Gateway mode OpenCode runs with Avibe's overlay and
   `enabled_providers` naming exactly Avibe's providers, so the user's own providers are not
   loaded (opencode-overlay.md). In Direct mode Avibe injects nothing and OpenCode reads its own
   configuration — OpenCode's behaviour, not Avibe's. Avibe never writes the user's
   `opencode.json`, so switching modes leaves nothing to clean up.
4. **Stability.** A menu id changes only when the user renames the row. Its overlay provider
   changes only when the user edits `native_protocol`. Neither depends on Sources, Source order,
   route chains, health, failover, or engine restarts.
5. **Users never assemble a prefixed string.** The picker adds candidates by bare id; the
   custom-model editor's `Model` field takes an id as typed (typeahead proposals included) and
   applies the Codex admission rule; the retired "three buckets" repair of `custom/` prefixes
   does not exist. Two different vendors' models that share an id cannot coexist in one
   OpenCode menu — the same rule Codex already has.
6. **Agent selections cross the switch** (amendment,
   `model-hub-gateway-switch-agent-models.md`). Menu ids stay bare and are never
   repaired. An Agent's selection is not a menu id: in Gateway mode it names the row
   equal to the whole selection, otherwise the row equal to its OpenCode model part, so
   a Direct-era `openai/gpt-5.6-sol` runs the row `gpt-5.6-sol`. Entering Gateway mode
   adds a row for each Agent selection that a Source in default routing lists.

History: 07-23 locked `provider/model` with a standard-vendor segment and no `avibe-`
namespace so ids read like native OpenCode and survived Gateway⇄Direct switches. 09-04 the
owner ruled that Gateway mode owns the whole OpenCode model list, that downstream Chat
Completions is retired in favour of one provider per downstream protocol, and that the
native protocol is recorded per model rather than inferred from a Source's API.

## 5. Surfaces — two modules, one understandable handoff

Concrete first-run example: the user adds Claude Pro with the recommended “Use Claude
Code login” choice, then adds an Anthropic API key. The Gateway module shows one
continuous route for Claude Code: `Claude Pro (native) → Anthropic API Key (Gateway)`.
If Claude Pro cools down, the first hop dims, the second becomes current, and the
status says it will return to native automatically. The user does not have to infer
that “native” means Direct mode: this route is still **Gateway mode**, because Avibe
owns the handoff. Direct is the separate backend-wide mode and never labels one hop.

The Models page has exactly two top-level product modules:

| Module | Owns | Does not own |
| --- | --- | --- |
| **Sources** | Add/edit subscription and API-key Sources; credential location; discovered/manual model inventory; usage and source-global health | Route-chain order or model mapping |
| **Gateway** | Backend mode; exact per-menu-model configured chains; Source + model pairing; runnability, current hop, retry/failover/recovery state; probe and diagnostics entry | Credential entry, Agent-definition settings |

The visual connection between a Source and Gateway answers only current facts: configured
in N routes, serving now, cooling, or needs action. It has no id, CRUD route,
drag handle, or persisted policy. Configuration lives at one of the two real owners:
the Source or the Gateway chain.

A Source card's “Supplying …” line consumes the existing
`adopted_by: [{backend, menu_model}]` projection for Hub-mode backends: group its
configured rows by backend, de-duplicate backend names, and combine them with the current §4.3
runnability projection. No parallel “supplying backends” field is stored. If this
projection proves insufficient in implementation, the lane reports the exact missing
fact for a targeted expansion of `adopted_by`; it does not add a sibling field.

Required interaction rules:

- Sources remains an unordered asset inventory; there is no reorder affordance in that
  module.
- Gateway is the primary editing surface. Each model row shows the exact effective order
  and mapping that runtime will execute; blocked hops remain in place and dim.
- Add Source commits §4.2 default placement and reports effective adoption positions
  immediately. Manual overrides remain unchanged; defaults remain user-editable.
  The UI never uses position to mean “new”: it has no bottom-only new section or other
  ordering-dependent newness. If temporary differentiation is needed, it uses a
  dismissible/transient marker derived from the add result, not a route field.
- Each Gateway backend group renders §4.5's exact `supply_status` value in its subtitle.
  This is the sole backend-health line; explanatory prose cannot compete with it.
- Adding Claude selects `native_cli` by default and presents Gateway custody as the
  optional path. Adding ChatGPT recommends and selects `hub` by default; native Codex
  login remains an available secondary choice without default guidance. Only the
  Claude + Gateway branch shows §4.1's one-sentence warning; it is informational, not
  a consent flow. When a backend already has its singleton native Source, its native
  choice is disabled rather than creating an alias for the same CLI login.
- Add Source exposes §4.1's combined connectivity/protocol observation and compatible
  model discovery with Auto detect plus a manual three-protocol selector. Source details exposes only the
  separately named mutating “Refresh models” / 「重新拉取」 action against the stored
  protocol; it has no “Test connectivity” button or second discovery mutation. Results
  stay in the current flow and use compact status plus an
  info affordance for explanation; the page does not grow permanent instructional
  paragraphs. Every inventory model exposes an editable per-model `reasoning_efforts`
  list beside the exact id. The list has no default item or selected state; the control
  form follows the owner-approved `design.pen` baseline and is not prescribed here. A
  selection constrains the first observation and every retry but still requires a
  successful response before Save. Source freshness may say only “Model list
  updated at …” / 「型号列表更新于…」 from `last_discovered_at`; latency and “last
  checked” copy are absent.
- Compatibility detail for converted or cross-vendor supply stays behind a compact
  info affordance: functionality is supported while reasoning content may degrade.
  There is no per-hop warning or alert treatment.
- Recently switched, connector state, source/route status, and usage remain pull
  surfaces. A successful fallback adds no turn copy. If every source is unavailable,
  the existing failure path still reports the error honestly.

The existing V6 frames remain a visual baseline for row density, health states, and
mobile treatment, but their Agent-card grouping and mapping drawer are not v3 product
authority. The owner-approved v3 interaction draft is the implementation baseline for
the two modules, native → Gateway takeover → native recovery, configured model chains,
and the Claude hub-add warning. The design lane adds production-complete
desktop/mobile states without reopening the approved information
architecture.

**Deferred third module: Configure Agents.** The intent is to let users add models,
reasoning effort, and related model preferences to Agent definitions from this product
area. v3 does not define its information architecture, data contract, controls, or
delivery lane. It must not appear as a placeholder third module in the v3 UI.

## 6. Modes & onboarding

- **Gateway (wire value `hub`, default)**: every backend on a fresh installation starts
  in Gateway mode. An existing installation with no backend-mode state remains in
  Direct; each backend moves to Gateway only after the user explicitly switches it in
  the Models page. Runtime availability is default-on independently of this per-backend
  mode choice and never asks the user to confirm enablement. Avibe injects runtime-only
  configuration into processes
  it launches (env vars for Claude Code; `-c` overrides for Codex app-server;
  `OPENCODE_CONFIG` overlay for OpenCode, gateway-config hash tracked for
  long-lived `opencode serve`). Native user configs are never written.
- **Availability is default-on.** Absence of `VIBE_MODEL_HUB_ENABLED` cannot disable
  the controller, `/api/models/` routes, or Models UI. The shared capability resolver
  defaults to enabled when the variable is absent. Explicit `1`, `true`, `yes`, or
  `on` enables it (case-insensitive, surrounding whitespace ignored); explicit `0`,
  `false`, `no`, or `off` disables it for development/emergency use. Explicit empty
  or unrecognized values remain disabled. No fresh user depends on an environment
  variable to receive the product default. Availability does not change saved backend
  modes, model selections, Sources, routes, native configuration, or engine-install consent.
- **Direct (supported diagnostic/self-managed path)**: current behavior —
  per-backend native config editing (auth tabs, API key + base URL, writes to
  `settings.json` etc.), useful for diagnostics and self-managed setups. On an existing
  installation's first Models-page visit, each Direct backend remains visible as a
  backend group labelled **Direct**, shows its current self-managed configuration
  summary, renders no Gateway chain, and offers one explicit **Switch to Gateway**
  action in that group. Gateway mode offers the inverse **Switch to Direct** action.
  The switch is per backend and reversible: it changes mode without deleting saved
  Sources or route configuration, and never rewrites the user's native config.
- Backends can differ in mode; the Gateway module surfaces the mode per backend.
  A `native_cli` hop inside Gateway mode is labelled **Native**, not Direct: Avibe still
  owns the pre-stream same-turn fallback and recovery policy. Product copy reserves
  “Direct” for `mode: direct` and does not explain either path as “not through Gateway.”
- **Native-config import** is a custody-takeover flow, not a copy-only compatibility
  path. Consent is grouped by backend and CLI account, with one consequence sentence
  and one Start migration action. Its action comes only from the authoritative matrix
  below; prose, scan code, and contract examples cannot add another value or infer a
  different default. Runtime enablement never substitutes for this consent.

**Native-config import action matrix (authoritative and exhaustive; owner ruling
2026-09-19).** The server owns one transaction for Source custody, default Route
placement, backend mode, and native cleanup. Before the transaction is exposed,
failure or dismissal can leave the native snapshot unchanged. Once exposed, recovery
is forward-only: it retains the current owner, blocks the affected backend, and
finishes cleanup and projection rather than restoring a stale native grant.

| Decision | Action | Eligible detected item | Default / apply behavior |
| --- | --- | --- | --- |
| `import.copy_key` | `import` | Claude or Codex OAuth with a complete refresh-capable grant (Codex also requires `account_id`), or an API key plus optional Base URL including an OpenCode provider key | API-key rows are selected by default when the backend has no blocker; OAuth rows are selected only after grouped CLI consent. Stage and validate the Hub credential, then expose custody, convert or create the Source, place its Routes, switch the selected backend to Hub, and remove only the replaced native material |
| `import.keep_native` | `keep_native` | access-only, unsupported, malformed, or otherwise non-exportable native credential | visible and unselected as an action-required blocker; it is never silently skipped and cannot be submitted as a successful takeover. The affected backend remains blocked until re-authentication or repair |
| `import.reauth` | `reauth` | explicitly invalid grant or credential shape requiring a new authentication flow | visible and unselected; it cannot be applied as an import and routes the user to the existing explicit authentication path |
| `import.controlled` | `controlled_import` | future engine-owned OAuth-import capability that can preserve refresh semantics | reserved and not selectable/applicable in v3; explicit OAuth add is the only hub-held subscription path |

The final mirror registry compares this exact action enum with
`models.migration.action.<value>` in both UI locale files, following AC-19's closed-enum
guard; deferred still has explanatory copy even though it is not selectable.

`keep_native` and `reauth` are blocker presentations, not successful outcomes. A
compatible refresh-capable grant does not require a new browser login. If a matching
native Source already exists, takeover upgrades that Source in place: its Source ID,
user-owned default membership, and Route identities remain intact while custody changes
from `native_cli` to `hub`. If a reused API-key or native Source is absent from both
the consenting backend's defaults and explicit Routes, append it to that backend's
defaults before cleanup; preserve all other memberships and Routes. A duplicate
Source is never created. Shared OpenCode credentials resolving to the same vendor,
protocol and target across config layers produce one candidate with the union of
manual model IDs; consent still binds every contributing layer and cleanup journals
every physical path, including no-op snapshots for model-only and absent OpenCode
layers so asynchronous provisioning cannot hide a changed credential or model. The import entry
points are the setup wizard, the backend-page migration dialog, and One-click migration
for existing Hub users.
- **Add-source closing loop (v3).** Creating a Source returns
  `added_to: [{backend, menu_model, source_id, model_id, position}]` for every exact hop
selected by the effective planner after commit. `adopted_by: [{backend, menu_model}]` is the stable
Source-card projection of those effective Hub-mode references; transient health and process
  availability do not change it. A Source with no effective adoption reports an empty
  `added_to` and remains available for an explicit route edit, without a separate “not
  enabled” state.

## Transport registration and delivery evidence

The committed Engine Registration Amendment (`f8d14358a`) separates truthful
`SourceBinding.model_ids` inventory from default-empty `route_model_ids` transport
targets. The service derives sorted unique effective Hub targets across backend catalogs
and retained resolver-selectable route keys, including dormant OpenCode overrides,
independent of health and backend mode; the compiler registers their union for transport.
Targets never enter Source.models, discovery, matching evidence or reasoning capabilities.
Load and config synchronization use the existing owner and preserve active requests.

For picker and Models-page reads, only a complete current listing can narrow a
bound Hub Source's discovered inventory. Manual Source rows stay visible. An
empty set hides its discovered choices; a missing binding or unavailable listing
leaves its inventory unchanged. Reads neither start the engine nor cache listings.
A catalog save returns the same picker projection as a read. Typed and models.dev
catalog entries remain choices. Provider and built-in origins can also be written
by a seed or sync, so they remain saved but are selected only if offered.

The owner scope decision `c1d398d5f` limits unknown-target transport registration to
Hub API-key Sources. Subscription OAuth/native admission and registration remain unchanged;
no engine expansion, OAuth alias substitution or alternate transport ships in this feature.

Registration retains the existing supervised restart transaction. Adapter invocation
leases drain active buffered/streaming operations before configuration restart; new
invocations wait behind the same barrier. Release follows transport completion, early
close or cancellation independently of service settlement and its mutation lock.
Sync cancellation/failure must release barriers and leases. Pure reorders with unchanged
registration never restart, ordinary requests never register targets, and no unrelated
active request is canceled to save configuration. Tests cover completion, early close,
cancellation, rollback and concurrent Save without deadlock or partial-output loss.

The Atomic Invocation Admission amendment (`c50bc43a5`) closes the gap between
resolving a candidate and acquiring its transport lease. Ordinary resolution/fallback,
bounded credential-refresh retry and selected-model probing share service admission.
Under the existing mutation lock, revalidate the current effective candidate, exact
Source configuration and synchronized engine projection. The adapter then acquires its
routing lock and transport lease and calls optional `on_admitted` exactly once before
any network wait; that handoff releases mutation exclusion and records the real attempt.
Lock order remains service mutation then adapter routing. Network, first-token waits
and stream consumption never hold the service mutation lock. Failure/cancellation before
admission releases exclusion without a fabricated attempt; callback failure and every
post-admission terminal path release the lease. Recompute unattempted candidates while
preserving failed-Source exclusions; refresh retries only the still-valid exact pair.
No per-request registration, synthetic model-not-found or persistent generation store
is introduced. The internal callback adds no UI wire field.

## 7. Security boundaries

- Three credential rings, never mixed: management key (Avibe→engine admin
  API), local gateway token (the only thing backends receive), upstream
  credentials (API keys and explicitly hub-held subscription OAuth tokens;
  engine-held in a restricted local runtime directory, not `~/.cli-proxy-api`).
  Claude defaults to the official CLI store through `native_cli`; ChatGPT defaults
  to the engine-held Gateway path. A native credential is never copied into engine
  custody implicitly: even for ChatGPT, moving from an existing native login to the
  recommended Hub path requires an explicit OAuth add flow.
- Credentials never enter Avibe Cloud, IM messages or logs. Static keys may
  integrate with Avibe Vault; no duplicate key entry across surfaces.
- Gateway failure is fail-closed; Direct mode is the explicit escape hatch.
- The contracted dry-run probe inherits the redaction invariant of resolution
  events: it reports classified outcomes, never raw upstream error bodies.

## 8. Data plane

The Gateway data plane is a **replaceable, Avibe-managed, versioned runtime
dependency** (current candidate: CLIProxyAPI ~14 MiB download / ~41 MiB
binary): pinned version + SHA256, 127.0.0.1-only listener, random management
key and gateway token, lifecycle owned by Avibe. Its YAML/auth files/manage
UI are **not** product surface.

An explicit start has one bounded 30-second readiness budget; it succeeds only
after both the gateway model endpoint and management config endpoint respond.
The operational budget is based on local live evidence: the first process was
still alive when the former 10-second window ended, while the next start reached
both health surfaces in 7.4 seconds. It adds bounded cold-start margin without
claiming an unobserved internal engine phase or introducing a retry loop. If
readiness is not established, Avibe terminates the child and preserves the
existing runtime failure contract.
The engine answers before its file watcher has registered the auth directory's
OAuth grants, and until then lists each grant with no model and routes none of
them (#2756). So after the health check a start also waits, for at most the
full 5-second config reload bound, until every grant the engine loaded (except a
disabled one) lists a model. The wait has two outcomes. A listing the engine
refuses as a credential or route it does not hold (401/403/404), an engine that
stops listening after its health check answered, or one that exited, fails the
start. Anything else is ready once every grant lists a model or the bound
expires; grants still unlisted and failed or malformed listings are logged as a
degraded listing. API-key Sources are registered before the engine answers.
CLIProxyAPI stdout and stderr are directed to the operating system's null sink
when the process is created. Child bytes therefore never enter Avibe's Python
memory or service logs and cannot create pipe backpressure. Startup diagnostics
contain only bounded supervisor-owned structured fields: outcome, managed
version, exit code when applicable, elapsed time, readiness budget, and the
existing error contract. Avibe does not retain, inspect, redact, or publish child
output.

**v3 routing requires no new engine policy.** Failover is ours, not the engine's: the engine
runs as a single global instance with its own cooling and request-retry disabled
(`vibe/model_hub_runtime/config.py`), model prefixes pin the source, and Python
owns configured-hop walking and error classification. That boundary was chosen because
the engine's blind switching is broader than our signed error taxonomy
(`model-hub-engine-survey.md`, P0). Per-model configured chains sit above that line:
Python walks exact `(source_id, model_id)` hops; the engine executes the
one pinned hop it receives.

## 9. Explicit non-goals (v3)

- **No product-global priority list.** The backend-scoped Source order is explicitly in
  scope, and execution ordering remains configurable inside each `(backend, menu model)`
  Route chain.
- **Per-model ordering is explicitly in scope.** Owner ruling 2026-08-07
  supersedes v2's “No per-model ordering” non-goal. The scope is exactly §4.3 and
  §4.6's sparse manual intent and §4.2's effective plan;
  there is no session-level or request-level editor.
- **No native CLI account selector or multiple native slots.** A backend has one
  `native_cli` Source because its official CLI has one current local login. Additional
  accounts are Gateway-held Sources. Selectable native profiles are deferred until an
  official CLI exposes a stable account-selection contract.
- **No health-scoring or smart auto-reordering.** No latency ranking, no learned
  preference, no cost optimizer. This is the §2.4 predictability promise — a
  product decision, not a missing feature.
- **No session-level source pinning.** "Run just this turn on that source" is a
  diagnostic need, served by Direct mode plus the dry-run probe — not by a
  per-session override that would make spending unpredictable.
- **No automatic model substitution.** The system never changes a configured hop's
  `model_id`. A user-configured mapping to another model or vendor is legal and is
  executed exactly; that hop may use an API key or a hub-held subscription and requires
  no additional warning.
- **No protocol guessing or post-save backfill.** A stored protocol comes from one rung
  of the pre-save ownership ladder, never a vendor/Base-URL string heuristic. Auto detect and
  manual selection choose which adapter path to verify; Auto still requires matching
  response proof, while a shipped catalog pin or a concrete `custom` declaration may
  persist after authenticated generic evidence on that path. No later operation changes
  the stored value.
- No billing-grade accounting, multi-tenant pools, or operator consoles.
- No third source category ("relay" merged into API Key).
- No v3 Configure Agents module (§5), runtime plugin UI, or GA scope beyond the
  three directions recorded in §10. Source-inventory `reasoning_efforts` capability
  lists are in scope and do not create Agent-definition configuration.

## 10. Open items and GA research directions

These items do not enlarge the owner-approved GA scope. They turn the three accepted
directions into questions that later lanes must answer before writing mechanical gates.

1. **Conversion fidelity (parallel K2 lane).** Keep the M0 measurements and go/no-go
   rows unchanged. The owner accepts relay-attributed reasoning loss and waives an
   official-API attribution re-test; this item is evidence, not an unresolved product
   blocker. Continue to record tool calls, streaming, system prompts, reasoning, cache,
   and terminal semantics without exposing plugins or per-hop warnings. Tool,
   streaming, and system behavior remain the functional floor; the recorded
   Messages-direction system/tuple distortion is non-blocking relay behavior.
2. **Release gate: engine asset mirror.** Research the exact Avibe-owned mirror,
   provenance, manifest publication order, availability monitor, restore behavior,
   and immutable-SHA evidence required before the pinned engine is a GA dependency.
   Do not change the pin or claim the gate complete in this specification.
3. **Release gate: platform matrix.** Re-verify install, startup, upgrade, rollback,
   and smoke evidence for every platform the current runtime contract lists. Decide
   the minimum repeatable evidence and unsupported-host behavior. Do not add platforms
   or platform-specific product promises here.
4. **Configure Agents — deferred.** First-class user-added menu models, reasoning
   effort, and Agent-definition configuration belong to the deferred third module.
   Its architecture and contract are intentionally absent from v3.
5. **Later diagnostics and accounting.** Request-log UI, fallback spend attribution,
   and quota projection remain post-v3 candidates. Each needs evidence from existing
   provenance/usage data before it becomes a product promise.
6. **Remaining UI evidence.** The approved v3 interaction draft is the implementation
   baseline. The design lane still owes complete desktop/mobile frames, empty and
   failure states, Dark variants, and English copy;
   a product re-review is required only if those artifacts change the approved
   information architecture. Rejected V5 explorations remain history until separately
   deleted.
7. **Engine-owned OAuth file import.** The §6 Native-config import action matrix is the
   sole authority for `controlled_import`; this research item adds no action branch.

## 11. Owner acceptance checklist (~10 min)

- [ ] §0 and §2 say “default local model Gateway,” recommend Claude native and
      ChatGPT hub-held custody, and point all channel behavior to §4.3.
- [ ] §3 makes Gateway a first-class noun and the owner-vetoable banned-term table
      matches the intended UI language.
- [ ] §4.1 defaults Claude to `native_cli` and ChatGPT to `hub`; explicit hub-held
      Claude is the only branch with a warning, no flag or consent remains, and each
      backend has at most one native Source.
- [ ] §4.1 defines manual connectivity testing, model discovery, manual model
      add/remove, and editable `reasoning_efforts` lists for every inventory entry;
      every saved protocol is established before Save by a named owner (catalog pin,
      `custom` declaration, or matching response proof) and immutable afterward, with
      no persistent provenance marker or protocol-level unverified value.
- [ ] §4.1 exposes exactly `anthropic | openai_responses | openai_chat`, retains Chat
      Completions, and shows Auto detect plus those three protocol choices before
      observation; an ambiguous Auto result requires one concrete choice to retry.
- [ ] §4.2 alone owns effective planning. Manual arrays survive unrelated changes;
      automatic routes follow current default membership/order and matching evidence,
      with an empty unsupplied result when no inventory match exists;
      unmatched subscription-only defaults remain Unconfigured.
- [ ] §4.4 allows every hub-held subscription to serve every backend while retaining
      native CLI's sanctioned-backend binding.
- [ ] §4.3 executes the shared effective plan without changing its tier or membership;
      live annotations and the non-persisted takeover view remain independent of origin.
- [ ] Sparse manual intent distinguishes key absence, equal-to-automatic explicit saves,
      and valid empty input normalized to inherited intent. Final-hop removal uses the
      existing Restore/Preview/Undo/Cancel/Save/guard/Done flow and never saves empty Manual.
- [ ] §4.5 keeps state source-global, status live-derived, and every successful
      takeover silent; `supply_status` is the sole backend-health line, and a no-runnable-
      hop exhaustion never borrows takeover semantics; terminal in-turn errors plus
      Model Gateway/Usage pull state remain available.
- [ ] §5 has exactly Sources + Gateway modules; the connector is state-only and
      Configure Agents is deferred without a placeholder design. Source-card supply
      attribution reuses `adopted_by`, and saved Source details has only guarded
      「重新拉取」 with no latency or “last checked” copy.
- [ ] §6 reports the exact effective hops after Source creation through `added_to`, and Source-card
      `adopted_by` reflects effective Hub-mode route references.
- [ ] §6 reserves Direct for `mode: direct`, labels a `native_cli` Gateway hop Native,
      and defines a visible, reversible Direct ↔ Gateway action for every backend.
- [ ] §9 explicitly supersedes the old no-per-model-ordering non-goal and states that
      only users configure model substitution.
- [ ] §10 records the owner-waived official-API fidelity re-test, preserves M0 evidence,
      and does not expand GA scope.
- [ ] The implementation plan appends AC-22 onward and gives I1 an exhaustive final
      contract handoff with a 13-file same-tested-head closure; every remaining consumer
      and test lands before release under the I1–I5 file split.
