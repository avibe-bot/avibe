// Model Hub — TypeScript mirror of the FROZEN interface contracts
// (`avibe/docs/plans/model-hub-contracts/*`). Field names are exact
// (case included); the UI consumes these types and never edits the schemas.
//
// Contract versions are PER OBJECT, not per file. `_model_hub_success` stamps
// the envelope and nests the payload, so one response carries both numbers.
// Mirror the backend's own constant names so a bump is greppable across the
// boundary; never bump one object to cover another. When a frozen contract PR
// is staged ahead of this UI's merge base, optional members stay presence-gated
// and the PR records the server implementation and feature-flag activation
// edge. The client never synthesizes a fallback payload shape.

export const CONTRACT_VERSION = 23 as const;
export const PERSISTED_TURN_CONTRACT_VERSIONS = [5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23] as const;
export const AGENT_CHAIN_CONTRACT_VERSION = CONTRACT_VERSION;
export const PROBE_RESULT_CONTRACT_VERSION = CONTRACT_VERSION;

// ── source.schema.json ──────────────────────────────────────────────────
export type SourceKind = 'subscription' | 'api_key';
export const MODEL_PROTOCOLS = [
  'anthropic',
  'openai_responses',
  'openai_chat',
  'google',
] as const;
export type ModelProtocol = (typeof MODEL_PROTOCOLS)[number];
export const SOURCE_PROTOCOLS = [...MODEL_PROTOCOLS, 'search'] as const;
export type SourceProtocol = (typeof SOURCE_PROTOCOLS)[number];
// Google is API/config-only until its picker frame is approved.
export const SELECTABLE_SOURCE_PROTOCOLS = ['anthropic', 'openai_responses', 'openai_chat'] as const;
export const SOURCE_DISPLAY_NAME_MAX_LENGTH = 64 as const;
export type SupplyChannel = 'native_cli' | 'hub';
/** v3 (§4.5): classified by whether the state heals itself. cooldown carries a
 *  `retry_at` and clears on its own; needs_action never recovers unattended;
 *  error is an unclassified failure and equally a blocker. */
export const SOURCE_STATUSES = ['active', 'standby', 'cooldown', 'needs_action', 'error'] as const;
export type SourceStatus = (typeof SOURCE_STATUSES)[number];
export type ModelOrigin = 'discovered' | 'manual';

/** Optional cause of a self-healing cooldown. A closed vocabulary, not a
 *  prefix: the key is rendered through i18n, never as raw upstream text. */
export const COOLDOWN_DETAIL_KEYS = [
  'models.source.cooldown.rate_limited',
  'models.source.cooldown.quota_exhausted',
  'models.source.cooldown.server_error',
] as const;
export type CooldownDetailKey = (typeof COOLDOWN_DETAIL_KEYS)[number];

/** Required on `needs_action`: the state's whole point is that the user must
 *  act, which is unrenderable without naming the action. */
export const NEEDS_ACTION_DETAIL_KEYS = [
  'models.source.needs_action.oauth_expired',
  'models.source.needs_action.balance_exhausted',
  'models.source.needs_action.credential_revoked',
  'models.source.needs_action.credential_unreadable',
  'models.source.needs_action.account_banned',
  'models.source.needs_action.plan_excludes_product',
  'models.source.needs_action.spend_limit_reached',
] as const;
export type NeedsActionDetailKey = (typeof NEEDS_ACTION_DETAIL_KEYS)[number];

export const ERROR_DETAIL_KEYS = ['models.source.error.unclassified'] as const;
export type ErrorDetailKey = (typeof ERROR_DETAIL_KEYS)[number];

/** The complete set `state.detail_key` (and `ProbeResult.error`) can hold. */
export type SourceDetailKey = CooldownDetailKey | NeedsActionDetailKey | ErrorDetailKey;

export type SourceState = {
  status: SourceStatus;
  /** ISO-8601; required on `cooldown`, null on every other status. Rendered as
   *  the retry ETA in the row's mono sub-line. */
  retry_at?: string | null;
  /** i18n key, never raw upstream error text. Optional on cooldown, required on
   *  needs_action and error, null on the two healthy statuses. */
  detail_key?: SourceDetailKey | null;
};

/**
 * The 額度 block of `source.schema.json`, mirrored so the contract stays typed.
 *
 * Nothing renders it: `cycle_used_pct` and `month_spend_cents` have one writer
 * each (`migration.py`, both `None`), so every value the UI could receive is
 * absent. The tab that used to promise 額度 reports metered tokens instead — see
 * `UsageTab.tsx`. Kept as a mirror rather than deleted because the contract file
 * still declares the fields; drop it when the contract does.
 */
export type SourceUsage = {
  cycle_used_pct?: number | null;
  month_spend_cents?: number | null;
  /** ISO 4217, e.g. USD / CNY. Absent means USD. */
  currency?: string | null;
  /** v3, subscription sources only: when the current cycle is projected to run
   *  out at the observed burn rate. null when unknown or not projectable. */
  projected_exhaust_at?: string | null;
};

/**
 * Which rung of the provenance ladder produced `reasoning_efforts`.
 *
 * `upstream` (discovery carried a reasoning capability signal) and `catalog`
 * (the model id matches a builtin catalog entry) are auto-provided and
 * read-only. `user` is a list the user typed; `null` means no rung applies.
 *
 * Required here because `SuppliedModel` is the v8 API wire shape. The server
 * normalizes older persisted rows before serialization; compatibility with a
 * pre-v8 server belongs at the UI parsing boundary.
 */
export type ReasoningEffortsSource = 'upstream' | 'catalog' | 'user';

export type SuppliedModel = {
  /** Bare model id (no provider prefix). */
  id: string;
  display_name?: string | null;
  origin: ModelOrigin;
  reasoning_efforts: string[];
  reasoning_efforts_source: ReasoningEffortsSource | null;
  /** Server-derived, read-only: display-only declared model family ID. Never an
   *  action value and never written back. */
  family_id?: string | null;
  /** Server-derived, read-only: verified reasoning efforts for an explicitly
   *  declared model family row. Present only on a projected declared family;
   *  never inferred from spelling and never written back. */
  family_efforts?: string[];
  /** Server-derived, read-only: true only when this exact registered member is
   *  the eligible declared default of its family. */
  family_default?: boolean;
  /** Server-derived, read-only: `'no'` for a declared non-selectable member
   *  hidden from automatic offers; absent otherwise. */
  selectable?: 'no';
  /** Persistent retirement tombstone; retired entries stay readable but are not callable. */
  retired?: boolean;
  discovered_at?: string | null;
  /** Server-derived, read-only: the reasoning efforts this Source model currently
   *  refuses (capability evidence). Absent when none; never written back. */
  refused_efforts?: RefusedEffort[];
};

/** One reasoning effort a Source model refused, as capability evidence records it.
 *  It stays until the user clears it or the Source's wire stamp changes. */
export type RefusedEffort = {
  effort: string;
  basis: 'observed';
  observed_at: string;
  /** The HTTP status and upstream code, never provider prose. */
  detail: string | null;
};

export type Source = {
  id: string;
  /** Exact optional create correlation used only for lost-response recovery. */
  client_nonce?: string | null;
  /** Source creation time; ordinary audit/display metadata only. */
  created_at?: string | null;
  /** Latest successful full model discovery for this source. null means the
   *  source predates the field or has no known successful discovery. */
  last_discovered_at: string | null;
  kind: SourceKind;
  /** Standard vendor id (anthropic|openai|zhipuai|kimi|xai|…) or 'custom'. */
  vendor: string;
  display_name: string;
  protocol: SourceProtocol;
  /** api_key kind only. null = vendor official default. */
  base_url?: string | null;
  supply_channel: SupplyChannel;
  billing: 'monthly' | 'metered';
  state: SourceState;
  /** Opaque pending-verification identity; presence means no successful model call yet. */
  verification_pending?: string | null;
  /** Opaque identity of the latest credential or endpoint change; kept after verification. Not for display. */
  credential_generation?: string | null;
  /** Response-only search recovery state; never persisted. */
  trial_pending?: boolean;
  usage?: SourceUsage;
  /** Subscription identity for the row's mono sub-line (e.g. "me@gmail.com").
   *  Never secret material; may be null. */
  account_label?: string | null;
  /** api_key display mask, computed server-side once at provisioning
   *  (≤7-char prefix + "…" + last 4, e.g. "sk-ant-…8f2A"). Non-reversible;
   *  never secret material; may be null. */
  masked_credential?: string | null;
  models: SuppliedModel[];
  /** Opaque handle. Secret material NEVER appears here. */
  credential_ref?: string | null;
  /** Server-derived persisted Route-reference projection. */
  adopted_by?: AdoptedBy[];
};

// `priority.schema.json` does not exist in v3: there is no global source order,
// and no replacement for the removed `PUT /api/models/priority`. Order is a
// per-backend subset, carried by `AgentSupply.sources` below.

// ── agent-supply.schema.json ────────────────────────────────────────────
import type { AgentBackendId, NativeCliBackend as AllNativeCliBackend } from '@/lib/agentBackends';
export type AgentBackend = Exclude<AgentBackendId, 'antigravity'>;
export type NativeCliBackend = Exclude<AllNativeCliBackend, 'antigravity'>;
export const isModelHubBackend = (backend: AgentBackendId): backend is AgentBackend => backend !== 'antigravity';
export type AgentMode = 'hub' | 'direct';
export type MenuKind = 'fixed' | 'open';

export type AgentMenu = {
  view: 'featured' | 'full';
  /** Bare canonical model identifiers, stored exactly as emitted. */
  checked: string[];
};

// ── backend-model.schema.json ───────────────────────────────────────────
/** How the row was first created. User edits stay authoritative afterwards,
 *  which is why this never gates editability — only `locked` does. */
export type BackendModelOrigin = 'builtin' | 'provider' | 'models_dev' | 'manual';
export const BACKEND_MODEL_INPUT_MODALITIES = ['text', 'image', 'audio', 'video', 'pdf'] as const;
export type BackendModelInputModality = (typeof BACKEND_MODEL_INPUT_MODALITIES)[number];
/** One member shorter than the input vocabulary: the schema declares no `pdf`
 *  output. Mirrored as two lists rather than one filtered at the call site, so a
 *  future divergence is a contract edit and not a UI condition. */
export const BACKEND_MODEL_OUTPUT_MODALITIES = ['text', 'image', 'audio', 'video'] as const;
export type BackendModelOutputModality = (typeof BACKEND_MODEL_OUTPUT_MODALITIES)[number];
export const BACKEND_MODEL_EFFORT_MAX_LENGTH = 64 as const;
export const NATIVE_PROTOCOLS = ['openai_responses', 'anthropic'] as const;
export type NativeProtocol = (typeof NATIVE_PROTOCOLS)[number];

/** One model a backend Agent exposes: backend menu metadata, never upstream
 *  inventory and never a Route. The catalog deliberately holds no Source id,
 *  upstream model id, priority or fallback — those stay with the Route. */
export type BackendModel = {
  /** The exact identifier the backend Agent emits. OpenCode stores a bare id. */
  id: string;
  display_name: string | null;
  origin: BackendModelOrigin;
  /** The provider/model identity chosen on models.dev, null for a manual row. */
  models_dev_id: string | null;
  context_window: number | null;
  max_output_tokens: number | null;
  input_modalities: BackendModelInputModality[];
  output_modalities: BackendModelOutputModality[];
  /** Tri-state. `null` is not `false`: the server omits the capability from the
   *  backend projection entirely, leaving the backend's own default in force.
   *  Every shipped builtin row starts here, so the editor must never state a
   *  value the user did not. */
  supports_tools: boolean | null;
  supports_reasoning: boolean | null;
  /** Sent verbatim upstream. `[]` means the backend omits the effort parameter,
   *  which is a decision — not an absence the UI may fill in. */
  reasoning_efforts: string[];
  /** Required for OpenCode rows and absent for Claude/Codex rows. */
  native_protocol?: NativeProtocol;
  /** Server-derived: visible, but not editable, removable or reorderable. */
  locked: boolean;
  /** Server-derived: false only for a backend-owned selector such as Claude
   *  Code's `Default`, which never names a Route key. */
  routeable: boolean;
  /** Server-derived, read-only display metadata on catalog reads; stripped before PUT. */
  family_id?: string | null;
  family_efforts?: string[];
  family_default?: boolean;
  selectable?: 'no';
};

/**
 * What routing would do with each of a model's efforts right now, in menu
 * vocabulary (`model-hub-capability-model.md` §3.4). Response-only, on the model
 * picker's catalog read: `omitted` efforts would end in `effort_unsupported` on
 * every hop the route would try or wait for; `not_on` names, by Source id, the
 * hops that refuse an effort the others still serve; optional `aliases` maps
 * redundant effort spellings to the declared representative that sends the same
 * wire token (e.g. `xhigh -> high`, `none -> minimal`). Never written back.
 */
export type EffortMenu = {
  omitted: string[];
  not_on: Record<string, string[]>;
  aliases?: Record<string, string>;
};

/** A catalog row as the model picker reads it. */
export type PickerCatalogModel = BackendModel & {
  effort_menu?: EffortMenu;
  /** Whether a fast turn on this model asks for its vendor's fast tier on the hop that normally serves it. */
  fast_mode?: boolean;
  /** What that hop's last fast response reported: true ran fast, false did not
   *  confirm it (a relay may drop the field), null not seen yet. */
  fast_mode_confirmed?: boolean | null;
};

/** One model row from a Direct-mode custom assistant's persisted trial catalog. */
export type DirectTrialCatalogModel = {
  id: string;
  display_name?: string | null;
  reasoning_efforts?: string[];
  supports_reasoning?: boolean | null;
  routeable: boolean;
};

/** The model picker's read of one backend's catalog (`GET /api/models/agents/<backend>/models`). */
export type PickerAgentCatalog = Pick<AgentSupply, 'backend' | 'mode'> & {
  source?: string | null;
  catalog_models?: readonly (PickerCatalogModel | DirectTrialCatalogModel)[] | null;
};

/** `baseline` is the last full list this caller observed; `models` is its
 *  desired replacement. The server applies the difference to the latest saved
 *  list, so a concurrent editor's unrelated row survives.
 *
 *  The guarded tail (v2 C3) is the same echo-the-plan protocol every other
 *  destructive supply mutation uses: a removal that would take route hops with
 *  it is refused once with the plan, and only a retry carrying that exact plan
 *  back executes. Absent on a save that removes nothing. */
export type BackendModelsPut = {
  baseline: BackendModel[];
  /** Baseline ID to desired ID; distinct non-overlapping pairs, not removals. */
  renames?: Record<string, string>;
  models: BackendModel[];
  force?: true;
  would_remove_hops?: RouteHopRef[];
  would_interrupt?: SupplyGap[];
  /** What the picker SHOWED as each added id's suppliers, keyed by that id (v2
   *  C1). The server matches an addition once, at commit time, against inventory
   *  that may have moved since the candidates read; this states which projection
   *  the user actually agreed to, so a changed one is refused (`409
   *  candidate_suppliers_changed`, nothing committed) instead of seeding a route
   *  the picker never displayed. Only ids added along a path that displayed
   *  chips carry an entry — a hand-written custom row promised nothing. */
  expected_suppliers?: Record<string, RouteHop[]>;
};

/** One provider that supplies a candidate's id, as the server's own
 *  `matching-v1` projection names it — so a Claude alias hop reads here exactly
 *  as it will be seeded. `model_id` is the upstream id, which may differ from
 *  the candidate id it answers for. */
export type ModelCandidateSupplier = {
  source_id: string;
  source_name: string;
  model_id: string;
};

/** One model the picker can add, projected by the server (v2 C4).
 *
 *  Every rule that used to be re-derived in the browser — identity dedupe,
 *  eligibility, Source order, alias matching, built-in snapshot merging — is
 *  already applied here. The client renders the groups it is given, filters them
 *  by the query, and copies `display_name` / `reasoning_efforts` / `origin` into
 *  the catalog draft on selection (C2). */
export type ModelCandidate = {
  id: string;
  /** Server-derived for OpenCode candidates; absent for other backends. */
  native_protocol?: NativeProtocol;
  display_name: string | null;
  reasoning_efforts: string[];
  /** Server-derived, read-only: display-only declared model family ID. Never an
   *  action value and never written back. */
  family_id?: string | null;
  /** Server-derived, read-only: verified reasoning efforts for an explicitly
   *  declared model family candidate. Present only on a projected declared
   *  family; rendered as separate effort chips without grouping or parsing. */
  family_efforts?: string[];
  /** Server-derived, read-only: true only when this exact registered member is
   *  the eligible declared default of its family. */
  family_default?: boolean;
  /** Server-derived, read-only: `'no'` for a declared non-selectable member;
   *  absent otherwise. */
  selectable?: 'no';
  /** In the backend's Source order. Empty is meaningful: nothing supplies this
   *  id yet, so adding it starts with an empty route. */
  suppliers: ModelCandidateSupplier[];
  /** The creation path a pick records (C2). */
  origin: BackendModelOrigin;
  /** Where the server would offer this id if it left the menu (C4). Set on
   *  `in_list` candidates only, because they are the only ones already in it —
   *  `null` means nowhere, which is a real answer. It exists because `origin`
   *  cannot answer this: `origin` is the path a row was created by, not what
   *  supplies it now.
   *
   *  Optional because the schema leaves it optional: an `in_list` candidate may
   *  omit it, and the reading of an absent answer is the same as a `null` one —
   *  nowhere, reachable through `Add custom model…`. Never inferred from
   *  anything else on the row. */
  group_if_removed?: 'builtin' | 'providers' | null;
} & Partial<ModelCandidateModelsDev>;

export type ModelsDevMatchKind = 'exact' | 'closest';

/** What a models.dev match states about a provider candidate (C2).
 *  All or none: the server sends these together, keyed by `models_dev_id`, and
 *  only when the catalog describes this ID. */
export type ModelCandidateModelsDev = {
  match_kind?: ModelsDevMatchKind; // Absent on older servers.
  models_dev_id: string;
  context_window: number | null;
  max_output_tokens: number | null;
  input_modalities: BackendModelInputModality[];
  output_modalities: BackendModelOutputModality[];
  supports_tools: boolean | null;
  supports_reasoning: boolean | null;
};

/** The picker's one read. Groups are rendered in this order and a candidate id
 *  appears in exactly one of them. `builtin` is empty for a backend with no
 *  built-in list of its own (OpenCode).
 *
 *  `in_list` is the same projection over the rows the menu ALREADY holds, and it
 *  is what makes the search-only 「Already in the list」 group answerable: the
 *  catalog row on its own knows neither which Sources supply it nor under what
 *  upstream id, so a search for a provider's name could not find a model that
 *  provider serves once it had been added, and its disabled row could only show
 *  chips this client had guessed. */
export type BackendModelCandidates = {
  builtin: ModelCandidate[];
  providers: ModelCandidate[];
  in_list: ModelCandidate[];
  /** Vibey-only: provider candidates newly listed by the user's Sources since
   *  the baseline, already suppressed for this owner after 3 views or a dismiss.
   *  Absent on older servers and other backends. */
  new_model_ids?: string[];
};

/** One normalized models.dev candidate. Metadata only: choosing it fills the
 *  editor's fields and persists nothing until the catalog itself is saved. */
export type ModelsDevMatch = {
  match_kind?: ModelsDevMatchKind; // Absent on older servers.
  provider_id: string;
  provider_name: string;
  model_id: string;
  models_dev_id: string;
  display_name: string | null;
  context_window: number | null;
  max_output_tokens: number | null;
  input_modalities: BackendModelInputModality[];
  output_modalities: BackendModelOutputModality[];
  /** Null when models.dev does not state the capability, which a fill carries
   *  through rather than resolving to `false` on the model's behalf. */
  supports_tools: boolean | null;
  supports_reasoning: boolean | null;
  reasoning_efforts: string[];
  native_protocol: NativeProtocol;
  /** Whether this provider is the model's own vendor rather than an aggregator
   *  reselling it (v2 C7). Optional because it postdates the shipped shape: a
   *  server that does not state it leaves the ranking to the order it served. */
  first_party?: boolean;
};

/** Why a source cannot serve this backend at all. A closed vocabulary — a new
 *  cause ships its enum member and its locale copy in the same change. */
export type EligibilityReasonKey =
  'models.eligibility.subscription_wrong_client';

/** Why a source that MAY serve this backend still cannot be launched on this
 *  machine. Independent of eligibility and of the source's own health: the
 *  credential is fine, the CLI process is not there. A `hub` source is always
 *  null — nothing local to run. */
export type ProcessAvailabilityReason = 'native_cli_unavailable';

/** Server-computed per (source, backend). The UI renders this and never
 *  re-derives eligibility from source kind/vendor. */
export type SourceEligibility = {
  source_id: string;
  eligible: boolean;
  /** Required (and non-null) when `eligible` is false; null when it is true. */
  reason_key?: EligibilityReasonKey | null;
  /** Whether this source can serve the CURRENT selection — true/false while
   *  `selected_model_id` is non-null, null when no selection exists. Membership
   *  in the model chain, which is a narrower question than being in `order`. */
  in_current_model_chain?: boolean | null;
  /** Non-null when the source is enabled and healthy and still cannot run here. */
  process_availability_reason?: ProcessAvailabilityReason | null;
};

export type SetAsideSource = {
  id: string | null;
  display_name: string | null;
  reason: 'set_aside';
};

export type AgentSources = {
  /** Enabled source ids for THIS backend, position 0 = tried first. A subset:
   *  ids absent from it are not enabled here, not merely lower-priority. */
  order: string[];
  /** Every source the hub holds, eligible or not — the drawer's 不适用 section
   *  reads its `reason_key` from here. */
  eligibility?: SourceEligibility[] | null;
  /** Disk sources this version cannot interpret, preserved verbatim for upgrade. */
  set_aside_sources?: SetAsideSource[];
  /** Set-aside source ids retained in this backend's default order. */
  set_aside_order?: string[];
};

export type RouteHop = {
  source_id: string;
  model_id: string;
};

export type RouteHopRef = RouteHop & {
  backend: AgentBackend;
  menu_model: string;
  /** One-based position in the Route before the guarded mutation. */
  position: number;
};

export type CacheTtl = '5m' | '30m' | '1h' | '12h';
export type AgentRoute = {
  hops: RouteHop[];
  cache_ttl?: CacheTtl | null;
  set_aside_source_ids?: string[];
};
export type ManualRouteOverride = AgentRoute;
export type RouteOrigin = 'automatic' | 'manual' | 'passthrough' | null;
export type RouteReason = 'route_unconfigured' | 'set_aside';

/** Agent-level supply rollup (§4.5). `waiting` = every enabled source is
 *  cooling and one will come back; `interrupted` = nothing can serve the
 *  selection without the user acting. */
export type SupplyStatus = 'ok' | 'degraded' | 'waiting' | 'interrupted';

/** AC-9's per-Agent read projection: the ENABLED named Agents on this backend,
 *  each with its explicitly configured model and its own rollup. Empty for
 *  direct-mode backends. */
export type NamedAgentSupply = {
  name: string;
  effective_model_id: string | null;
  /** null exactly when `effective_model_id` is null — no model, no capability
   *  to report. */
  supply_status: SupplyStatus | null;
  /** A configuration gap is distinct from a configured Route whose Sources
   *  are unavailable. */
  route_reason?: RouteReason | null;
};

/** How many sources can currently serve a selectable model. `chain_length: 0`
 *  is the honest 「ticked but nothing supplies it」 state. */
export type ModelSupply = {
  model_id: string;
  route_origin: RouteOrigin;
  route_reason?: 'set_aside';
  chain_length: number;
  has_runnable_hop: boolean;
};

export type AgentSupply = {
  backend: AgentBackend;
  /** Server-authoritative CLI installation fact for this backend. */
  cli_present: boolean;
  /** Switched on in Settings · Backends. Absent reads as on; Vibey is always on. */
  backend_enabled?: boolean;
  mode: AgentMode;
  menu_kind: MenuKind;
  /** The named Agent whose explicit selection `selected_model_id` came from.
   *  null whenever `selected_model_id` is null. */
  selected_by_agent?: string | null;
  /** The model the next turn would ask for. null in direct mode and when no
   *  selection resolves — an honest null, never a guessed default. */
  selected_model_id?: string | null;
  /** TRUE iff `selected_model_id` originates from the Agent's explicit
   *  configuration. FALSE covers a resolver-picked value. */
  selected_model_explicit?: boolean;
  /** Per-backend enabled subset + order. null when mode=direct. */
  sources?: AgentSources | null;
  /** Sparse persisted manual overrides. Missing keys follow default routing. */
  routes?: Record<string, AgentRoute> | null;
  /** Rollup over `sources.order` for the current selection. null in direct mode
   *  and whenever `selected_model_id` is null. This is not a backend-wide
   *  rollup; gateway coverage derives from the catalog's `model_supply`. */
  supply_status?: SupplyStatus | null;
  /** Supply depth per selectable model. null when mode=direct. */
  model_supply?: ModelSupply[] | null;
  /** AC-9 attribution source. Always present; every entry's `supply_status` is
   *  null in direct mode. */
  named_agents?: NamedAgentSupply[];
  /** The one editable model catalog for this backend. Its ORDER is the Agent
   *  menu order. Presence-gated: a server that predates backend model catalogs
   *  omits it, and the UI then falls back to `builtin_models`/`menu` for the
   *  rolling-upgrade window rather than synthesizing a payload shape. */
  catalog_models?: BackendModel[] | null;
  menu?: AgentMenu | null;
  /** v1.2 read-only projection: fixed-menu backends only — the backend's real
   *  built-in model ids (from vibe/backend_model_catalog.py). null for open-menu
   *  backends. The route editor renders these; the UI never hardcodes menus. */
  builtin_models?: string[] | null;
};

// ── migration-scan.schema.json ──────────────────────────────────────────
export type MigrationKind = 'api_key' | 'oauth_native' | 'opencode_provider';
/** Native OAuth remains native; controlled_import is reserved and not
 *  applicable in v3. Keys and base URLs may be imported. */
export type MigrationAction = 'import' | 'controlled_import' | 'keep_native' | 'reauth';

export type MigrationItem = {
  id: string;
  backend: NativeCliBackend;
  kind: MigrationKind;
  /** e.g. "sk-…dd3c + 自定义 Base URL"; never full secrets. */
  masked_detail: string;
  proposed_action: MigrationAction;
  selected: boolean;
  /** i18n key for the row's secondary line. */
  notes_key?: string | null;
  /** Provider slug the row's credential belongs to — the join key to the shipped
   *  vendor catalog. Optional: an older server omits it, and a row without it
   *  falls back to `masked_detail` and a generic mark rather than guessing an
   *  identity from `backend`. */
  vendor?: string;
  /** Server-side label for the provider. For OpenCode rows this is the raw
   *  provider id, so `providerIdentity` upgrades known ids to a brand label. */
  display_name?: string;
  /** The already-masked credential that also appears inside `masked_detail`,
   *  carried separately so provider and key can render as two elements. */
  masked_credential?: string | null;
  /** Display-safe persisted source file locators, never credential content.
   *  Older servers omit this metadata. */
  source_paths?: string[];
  /** Server-computed transitive closure of backends sharing persisted shell
   *  assignments. They must migrate together. Missing/empty means this backend. */
  required_backends?: NativeCliBackend[];
  /** The backend's native config cannot be parsed, so Hub mode would fail every
   *  launch: the row blocks its whole consent group. Optional for older servers. */
  config_blocker?: boolean;
  /** Whether applying this row may copy a native API key, including an
   *  opaque credential store that resolves only after consent. Older servers
   *  omit it; then only non-subscription rows hold keys. */
  may_hold_api_key?: boolean;
};

export type MigrationScan = {
  items: MigrationItem[];
  /** Names of projects whose folder did not answer this scan. Other rows can still be imported. */
  silent_projects?: string[];
};

// ── resolution-event.schema.json ────────────────────────────────────────
export type ResolutionEventKind =
  | 'switch'
  | 'cooldown'
  | 'recover'
  | 'skip'
  | 'channel_switch'
  /** v3: a source stopped in a way that will never heal unattended. */
  | 'needs_action'
  /** v3: the chain emptied — both endpoints are null by contract. */
  | 'supply_interrupted';
export type ResolutionReason =
  | 'quota_exhausted'
  | 'rate_limited'
  | 'server_error'
  | 'network'
  | 'recovery'
  | 'manual'
  // Non-self-healing causes mirror the source-state detail vocabulary.
  | 'credential_expired'
  | 'request_refused'
  | 'model_unavailable'
  | 'credential_revoked'
  | 'credential_unreadable'
  | 'balance_exhausted'
  | 'account_banned'
  | 'plan_excludes_product'
  | 'spend_limit_reached'
  | 'permission_denied'
  | 'unclassified_error'
  | 'no_enabled_source'
  | 'no_eligible_source'
  | 'route_unconfigured'
  | 'set_aside'
  | 'source_missing'
  | 'model_unsupported';
export type BillingNote = null | 'entered_metered' | 'left_metered';
/** v3: `action_required` on needs_action / supply_interrupted, `info` on the six
 *  traffic kinds. */
export type EventSeverity = 'info' | 'action_required';

export type ResolutionEvent = {
  id: string;
  ts: string;
  agent: AgentBackend | 'system';
  kind: ResolutionEventKind;
  /** v3: nullable — a supply interruption is about a backend, not a model. */
  model_id: string | null;
  /** v3: canonical `src_*` id or null. The feed derives 「已删除」 at render time
   *  from this failing to resolve against live sources. */
  from_source?: string | null;
  to_source?: string | null;
  reason: ResolutionReason;
  /** drives the gold dot in the 最近切换 list. */
  billing_note?: BillingNote;
  severity?: EventSeverity | null;
  human_zh: string;
  human_en: string;
};

// ── agent-chain.schema.json ─────────────────────────────────────────────
export const CHAIN_HEALTHS = ['healthy', 'cooldown', 'backoff', 'needs_action', 'error'] as const;
export type ChainHealth = (typeof CHAIN_HEALTHS)[number];

/** Closed runtime-unavailability vocabulary shared by chain and probe results. */
export const CHAIN_UNAVAILABLE_REASONS = [
  'native_cli_unavailable',
  'models.source.backoff.connection_failed',
  'source_missing',
  'model_unsupported',
  ...NEEDS_ACTION_DETAIL_KEYS,
  ...ERROR_DETAIL_KEYS,
] as const;
export type ChainUnavailableReason = (typeof CHAIN_UNAVAILABLE_REASONS)[number];

export type AgentChainLink = {
  source_id: string;
  model_id: string;
  /** v4: the source's serving channel, mirroring `Source.supply_channel`. `hub`
   *  is definitionally process-available; `native_cli` is additionally gated by
   *  whether this process can launch the sanctioned CLI under its own login. */
  channel: SupplyChannel;
  health: ChainHealth;
  /** Health permits the turn AND this process can serve the channel. Always
   *  false for needs_action / error, and whenever `reason` is non-null; true for
   *  healthy, and for a cooldown whose `retry_at` has already passed. */
  runnable: boolean;
  /** v4: process availability, orthogonal to the source-global `health`.
   *  Non-null exactly when this process cannot launch the native_cli source — at
   *  ANY health — and it forces `runnable: false`. Hub is always null. */
  reason: ChainUnavailableReason | null;
  /** Non-null only on `cooldown`. Retained once the stamp has passed, so a
   *  non-null `retry_at` does not imply `runnable: false`. */
  retry_at: string | null;
};

/** GET /api/models/agents/<backend>/chain?model=<id> — hub mode only. Direct
 *  mode answers with the `direct_mode` error instead of an empty chain, because
 *  `chain: []` would be a false Hub-starvation alarm about a backend whose
 *  native CLI runs the model fine (AC-7). */
export type AgentChain = {
  contract_version: typeof AGENT_CHAIN_CONTRACT_VERSION;
  backend: AgentBackend;
  model_id: string;
  manual_override: ManualRouteOverride | null;
  route_origin: RouteOrigin;
  route_reason?: 'set_aside';
  current: RouteHop | null;
  chain: AgentChainLink[];
  /** v4 pins this to the array it summarises: `ok` iff some member is runnable,
   *  the two blocked values iff none is. */
  supply_state: 'ok' | 'waiting' | 'interrupted';
  /** Server-derived, read-only: eligible relay Sources where `model_id` is a
   *  bare relay effort family base, mapped to their suffixed member IDs.
   *  Omitted when empty; never written back. */
  relay_family_members?: Record<string, string[]>;
};

export type ResponseCorrelationHeader = 'request-id' | 'x-request-id';
export type ResponseCorrelationId = {
  /** Canonical response header name; values are bounded and sanitized server-side. */
  header: ResponseCorrelationHeader;
  value: string;
};

export type RecordedAttempt = {
  source_id: string;
  configured_model_id: string;
  channel: SupplyChannel;
  stripped_reasoning_efforts?: string[];
  declared_reasoning_efforts?: string[];
  origin?: { provider: string; api: ModelProtocol; model: string };
  response_correlation_ids?: ResponseCorrelationId[];
};
export type CanceledAttempt = Omit<RecordedAttempt, 'response_correlation_ids'>;
export type TurnProvenance = {
  contract_version: (typeof PERSISTED_TURN_CONTRACT_VERSIONS)[number];
  turn_id: string;
  ts: string;
  agent: AgentBackend;
  requested_model_id: string;
  outcome: 'served' | 'exhausted' | 'failed_terminal' | 'no_candidate' | 'canceled';
  failed_attempts: Array<RecordedAttempt & { reason: ResolutionReason; http_status?: number | null; upstream_detail?: string }>;
  served: RecordedAttempt | null;
  canceled_attempt: CanceledAttempt | null;
  terminal_error: {
    source_id: string | null;
    configured_model_id: string | null;
    channel: SupplyChannel | null;
    local_error_detail?: string;
    origin?: { provider: string; api: ModelProtocol; model: string };
    stripped_reasoning_efforts?: string[];
    declared_reasoning_efforts?: string[];
  } & ({
    reason: 'invalid_parameter' | 'protocol_error' | 'tool_incompatible' | 'stream_interrupted' | 'engine_down';
    stream_started: boolean;
    http_status?: number | null;
    upstream_error_code?: string | null;
    upstream_detail?: string;
    response_correlation_ids?: ResponseCorrelationId[];
    error_kind?: never;
    backend_error_detail?: never;
  } | {
    reason: 'backend_error';
    /** The reporter has no failing-request phase evidence or upstream API verdict. */
    stream_started: null;
    http_status?: never;
    upstream_error_code?: never;
    upstream_detail?: never;
    /** The backend's typed failure kind, a machine identifier such as `stalled`. */
    error_kind?: string;
    /** The backend's own redacted diagnostic, never an upstream answer. */
    backend_error_detail?: string;
  }) | null;
  model_supply_state: 'waiting' | 'interrupted' | null;
  blockers: Array<RouteHop & { reason: ChainUnavailableReason; retry_at?: string | null }>;
};

// ── probe-result.schema.json ────────────────────────────────────────────
/** v4 widened this beyond `state.detail_key`: the native_cli branch reports
 *  process unavailability, which no source-state key can express. */
export type ProbeErrorKey =
  | SourceDetailKey
  | 'models.source.backoff.connection_failed'
  | 'models.probe.native_cli_unavailable'
  | 'models.probe.request_refused';

/** POST /api/models/agents/<backend>/probe — hub mode only, same reason as the
 *  chain route: there is no `src_*` identity to report in direct mode. */
export type ProbeResult = {
  contract_version: typeof PROBE_RESULT_CONTRACT_VERSION;
  backend: AgentBackend;
  /** v4: which channel's truth this result reports. The two halves are not
   *  comparable — see `reachable` and `latency_ms`. */
  channel: SupplyChannel;
  /** Channel-scoped usability right now. hub: the upstream request succeeded.
   *  native_cli: process READINESS only — this process can launch the CLI under
   *  its own login — which is never completion evidence. */
  reachable: boolean;
  source_id: string;
  model_id: string;
  /** Hub round trip of the minimal upstream request; null there means the attempt
   *  never completed. ALWAYS null for native_cli, in both readiness outcomes,
   *  because nothing upstream is timed — a local number would impersonate
   *  completion evidence. */
  latency_ms: number | null;
  /** Closed vocabulary, null on every reachable result. hub: the ten
   *  `state.detail_key` values. native_cli: only the unavailability key. */
  error: ProbeErrorKey | null;
};

/** api.md — the exact Route hops materialized by Add Source. */
export type AddedTo = {
  backend: AgentBackend;
  menu_model: string;
  source_id: string;
  model_id: string;
  /** One-based position in the persisted Route chain. */
  position: number;
};

/** api.md — stable Source-card projection of persisted Route references. */
export type AdoptedBy = {
  backend: AgentBackend;
  menu_model: string;
};

// ── oauth-flow.schema.json ──────────────────────────────────────────────
export type OAuthFlowState =
  | 'starting'
  | 'awaiting_action'
  | 'verifying'
  | 'success'
  | 'failed'
  | 'cancelled';
/** What the UI must collect back from the user. */
export type OAuthExpects = 'none' | 'paste_code' | 'paste_callback_url';

export type OAuthPresentation = {
  auth_url?: string | null;
  device_code?: string | null;
  expects: OAuthExpects;
  /** i18n key for the step-2 helper line. */
  instructions_key?: string | null;
};

export type OAuthFlow = {
  flow_id: string;
  /** Exact client correlation echoed by nonce-backed OAuth starts. */
  client_nonce?: string | null;
  /**
   * What the flow is FOR, and therefore what its terminal success response
   * carries: `create` → `{flow, source, adopted_by}`, `reauth` →
   * `{flow, source, recovered, interrupted_pairs}`.
   *
   * Read from the payload, never from which button the client pressed — a poll
   * that lands after a page reload has no memory of the button. Optional here
   * because the schema keeps it optional for payloads that predate it; a flow
   * without it is a `create` flow, which is the only kind this UI starts.
   */
  intent?: 'create' | 'reauth';
  /** Pending Source this flow binds to (deterministic association; hub-channel
   *  flows always set it). The server derives the created source's id from it. */
  source_id?: string | null;
  vendor: string;
  channel: SupplyChannel;
  state: OAuthFlowState;
  presentation: OAuthPresentation;
  /** Closed i18n key for the user-facing sentence. */
  error_key?: string | null;
  /** A failed flow's own reason (provider, engine, or CLI), verbatim on one
   *  bounded line; shown behind the copyable details control. */
  error_detail?: string;
  /** Native authorization committed, but its runtime-application attempt failed. */
  application_failed?: boolean;
  expires_at?: string | null;
};

// ── runtime-dependency.schema.json ──────────────────────────────────────
export type RuntimeHealth = 'ok' | 'degraded' | 'down' | 'not_started' | 'not_installed' | 'installing';

type RuntimeManifestAsset = {
  platform: 'darwin-arm64' | 'darwin-x64' | 'linux-amd64' | 'linux-arm64' | 'windows-amd64' | 'windows-arm64';
  url: string;
  size_bytes: number;
  sha256: string;
};

export type RuntimeManifest = {
  name: 'cliproxyapi';
  resolution: 'unresolved';
  assets: [];
} | {
  name: 'cliproxyapi';
  resolution: 'resolved' | 'unsupported';
  version: string;
  source_sha: string;
  assets: RuntimeManifestAsset[];
};

export type RuntimeDownloadFailureCause = 'offline' | 'disk_full' | 'other';

export type RuntimeDownloadProgress = {
  downloaded_bytes: number;
  total_bytes?: number;
};

export type RuntimeDependency = {
  contract_version: typeof CONTRACT_VERSION;
  /** Persisted user intent. Older runtime payloads omit it. */
  enabled?: boolean;
  /** Server host platform, never the browser platform. */
  host_platform?: string;
  /** Shared engine lifecycle owner snapshot, when lifecycle is enabled. */
  engine_lifecycle?: Record<string, unknown> | null;
  manifest: RuntimeManifest;
  status: {
    installed_version?: string | null;
    verified: boolean;
    listening?: { host: '127.0.0.1'; port: number } | null;
    health: RuntimeHealth;
    last_check?: string | null;
    error_key?: 'settings.models.install.fail.detail' | null;
    error_reason?: string | null;
    download_failure_cause?: RuntimeDownloadFailureCause | null;
    download_progress?: RuntimeDownloadProgress | null;
  };
};

// ── usage-summary.schema.json ───────────────────────────────────────────
/**
 * Metered token usage over a trailing local-day window. A REPORT ONLY: the
 * schema forbids any consumer feeding it back into resolution, admission, or
 * cooldown, and the UI honours that by never reading it outside the usage tab.
 *
 * FIELD names are the schema's exactly, as everywhere in this file. The three
 * per-dimension TYPE names are `UsageBy*` rather than the schema's `SourceUsage`
 * / `ModelUsage` / `DayUsage`: `SourceUsage` is already taken above by
 * source.schema.json's cycle-quota-and-spend projection, which is a different
 * concept on a different document, and shadowing it would make「用量」ambiguous
 * in exactly the file that exists to remove ambiguity.
 */
export type UsageCounters = {
  /** Self-measured upstream calls that reached the model. One turn contributes
   *  more than one when it failed over. Always available. */
  requests: number;
  /** Metered calls whose upstream response carried a token report. Never
   *  greater than `requests`; a shortfall means MISSING REPORTS, not zero
   *  usage, so no view may present the difference as unused capacity. */
  token_reports: number;
  /** Vendor-reported input tokens composed per protocol, cache included. */
  input_tokens: number;
  /** Subset of `input_tokens` served from cache. */
  cached_input_tokens: number;
  output_tokens: number;
  /** Subset of `input_tokens` written to the prompt cache, disjoint from cached
   *  input. Codex reports none. Absent on a server that predates the field. */
  cache_write_input_tokens?: number;
  /** Subset of `cache_write_input_tokens` written with the one-hour lifetime. */
  cache_write_1h_input_tokens?: number;
  /** OpenAI Responses cache-write tokens written with the 30-minute lifetime. */
  cache_write_30m_input_tokens?: number;
  /** OpenAI Responses cache-write tokens written with the 12-hour lifetime. */
  cache_write_12h_input_tokens?: number;
  /** OpenAI Responses reports whose total or lifetime write breakdown was missing or invalid. */
  cache_write_ttl_uncaptured_reports?: number;
  /** Token reports that could not carry cache writes (metered before they were
   *  captured, or on a protocol without them). */
  cache_write_uncaptured_reports?: number;
} & Partial<PricedUsage>;

/** API-price valuation of one span: what it would have cost at list API
 *  prices. A valuation, never an amount charged. */
export type PricedUsage = {
  api_cost_usd: number;
  /** input + output tokens of models with no known price, left out of the cost. */
  excluded_tokens: number;
  /** True when part of the cost predates cache-write capture on a model that
   *  charges for it, so the figure understates. */
  api_cost_lower_bound: boolean;
};

export type UsagePricing = {
  currency: 'USD';
  /** Local date the price table was fetched; null when only overrides priced. */
  price_table_date: string | null;
  /** No price table yet and a first fetch is running; re-read soon, and say
   *  prices are being fetched rather than that there are none. */
  pending?: true;
  /** When the oldest catalog price that valued `services` was verified; absent
   *  when no service was valued. */
  service_price_date?: string;
};

/** What a model total adds for search services (`web-search-services.md` §4.3):
 *  `totals` and `days` keep counting model calls, and only their `api_cost_usd`
 *  includes the services' list valuation. Present exactly when the report is priced. */
export type ServiceCostTotals = {
  /** The vendors' own reported search costs, beside `api_cost_usd` and never added to it. */
  service_reported_usd: number;
  /** Billable search requests the current catalog no longer prices, left out of `api_cost_usd`. */
  excluded_service_requests: number;
};

export type UsageTotals = UsageCounters & Partial<ServiceCostTotals>;

/** Sent search-service requests. A request reaches no model, so no model
 *  counter ever includes one. */
export type ServiceCounters = {
  requests: number;
  /** The subset the catalog's billing rule charges, each valued at its list price. */
  billable_requests: number;
  /** The subset whose billing is unknown: never billable, and a floor on the cost. */
  uncertain_requests: number;
  /** The subset of `billable_requests` the vendor priced itself. */
  reported_requests: number;
} & Partial<ServicePricedUsage>;

/** Present exactly when the report is priced. */
export type ServicePricedUsage = {
  /** `billable_requests` at the current catalog's list price. */
  api_cost_usd: number;
  /** The vendors' figures for `reported_requests`, never added to `api_cost_usd`. */
  reported_usd: number;
  /** The valuation is only a floor: billing unknown, a repaired row, or a price
   *  the catalog no longer has. */
  api_cost_lower_bound: boolean;
};

/** One Source's search service over the window. A tool-only Source appears
 *  only here, never in `sources`. */
export type ServiceUsage = ServiceCounters & {
  source_id: string;
  /** The catalog's service ID, such as `tavily/search`. */
  service_id: string;
  /** Missing historical attribution means web_search; Exa keeps one shared service id. */
  tool?: 'web_search' | 'web_fetch';
  /** Joined from current Source config; null exactly when config no longer
   *  holds the Source, which then folds into the removed-Sources identity. */
  label: string | null;
  /** The current catalog's name for the service; null once the catalog no
   *  longer lists it, and views show `service_id`. */
  service_label: string | null;
  last_metered_at: string | null;
  /** False when the current catalog no longer prices the service, so its
   *  billable requests are left out of `api_cost_usd`. Present exactly when
   *  the report is priced. */
  priced?: boolean;
};

export type UsageByModel = UsageCounters & {
  /** False when no price is known for the model: its tokens are in
   *  `excluded_tokens`. Present exactly when the report is priced. */
  priced?: boolean;
  /** Ledger key: the metered model identifier verbatim up to 200 characters,
   *  otherwise a head plus a digest — a string nobody typed. Display `label`;
   *  without one, `usageProjection.usageModelName` shows this key only while
   *  it is verbatim. */
  model_id: string;
  /** The model identity this row was metered under, joined from current Source
   *  config; null once the Source no longer lists the model. */
  label: string | null;
};

export type UsageBySource = UsageCounters & {
  source_id: string;
  /** Joined from current Source config; null exactly when config no longer
   *  holds the Source. The UI folds all such Sources into one identity. */
  label: string | null;
  /** When this Source last had a call metered, served or billed-and-failed. */
  last_metered_at: string | null;
  /** Never empty. A model's identity is the (source, model) pair, so this
   *  nesting is the contract's own answer to a flat model map. */
  models: UsageByModel[];
};

export type UsageByDay = UsageTotals & { day: string };

export type UsageSummary = {
  /** The window the server actually served, after clamping to retention. Views
   *  render THIS, never the number they asked for. */
  window_days: number;
  /** First local day of the window, present even when it carries no turn. */
  from_day: string;
  /** Last local day of the window, which is the host's today. */
  to_day: string;
  totals: UsageTotals;
  /** One entry per Source with at least one metered turn, busiest first. */
  sources: UsageBySource[];
  /** One entry per Source and search service with a sent request, busiest first. */
  services: ServiceUsage[];
  /** One entry per local day carrying a metered turn, oldest first — a trend
   *  series, so a day with no turn is ABSENT rather than reported as zero. */
  days: UsageByDay[];
  /** Present when the server priced the report. */
  pricing?: UsagePricing;
};

export type UsageWindowKey = '24h' | '7d' | '30d' | '60d';

/** A model row, the released shape, which never carries `kind`. */
export type UsageBucketRow = UsageCounters & {
  kind?: never;
  source_id: string;
  model_id: string;
};

/** A search-service row: its own counters, never dressed as a model. */
export type UsageServiceBucketRow = ServiceCounters & {
  kind: 'service';
  source_id: string;
  service_id: string;
  /** Missing historical attribution means web_search; Exa keeps one shared service id. */
  tool?: 'web_search' | 'web_fetch';
};

export type UsageBucketEntry = UsageBucketRow | UsageServiceBucketRow;

export type UsageBucket = {
  key: string;
  start_at: string;
  end_at: string;
  history_complete: boolean;
  rows: UsageBucketEntry[];
};

/** The modern temporal report consumed by the Model Hub analytics surface. */
export type UsageReport = UsageSummary & {
  window_key: UsageWindowKey;
  granularity: 'hour' | 'day';
  from_at: string;
  to_at: string;
  buckets: UsageBucket[];
};

/** `window_days` bounds from the schema. The offered options live in
 *  `usageProjection` and are gated against these. */
export const USAGE_WINDOW_MIN_DAYS = 1 as const;
export const USAGE_WINDOW_MAX_DAYS = 62 as const;
export const USAGE_DEFAULT_WINDOW_DAYS = 30 as const;
export const USAGE_DEFAULT_WINDOW: UsageWindowKey = '24h';

/** `quota-summary.schema.json` — a subscription's own rate-limit windows, and
 *  what its metered usage would have cost at API prices. A report, like usage:
 *  nothing in routing reads it. */
/** `session`, `weekly` and `monthly` are the account's own; the `model_*` kinds
 *  count only the model (or model group) `scope_model` names. */
export type QuotaWindowKind = 'session' | 'weekly' | 'monthly' | 'model_session' | 'model_weekly' | 'other';

export type QuotaWindow = {
  id: string;
  kind: QuotaWindowKind;
  /** The upstream name. Views compose their own copy for every kind but `other`. */
  label: string;
  /** Present on `model_session` and `model_weekly`: the model or model group the window alone counts. */
  scope_model?: string;
  /** Present when `label` (and `scope_model`) is an upstream id, not display text. */
  label_is_key?: true;
  used_pct: number;
  window_seconds: number | null;
  resets_at: string | null;
};

export type QuotaSourceState = 'ok' | 'stale' | 'auth_expired' | 'unsupported' | 'error';

export type SourceQuota = {
  source_id: string;
  vendor: string;
  display_name: string;
  account_label: string | null;
  /** Plan the vendor last named, with or without a built-in fee (Claude's
   *  `team` and `enterprise` have none); null until a read names one. */
  plan: string | null;
  fetched_at: string | null;
  state: QuotaSourceState;
  error_key?: string;
  windows: QuotaWindow[];
  /** Absent means "not reported", never zero. */
  value?: SourceQuotaValue;
  /** Absent for a vendor without reset cards. */
  reset_cards?: ResetCards;
};

/** `balance-summary.schema.json` — what is left on API-key sources whose host
 *  tells an ordinary key. A report: it lifts no pause and routes nothing. */
export type BalanceState = 'ok' | 'stale' | 'error';

export type AccountBalance = {
  currency: string;
  /** May be negative. Never added to another entry: they can be one wallet's. */
  amount: number;
  topped_up: number | null;
  granted: number | null;
  /** From the balance's own falls over at most seven days; null before a day of readings. */
  daily_fall: number | null;
  days_left: number | null;
  /** How many days of readings the two above rest on; absent from an older server. */
  pace_days?: number | null;
  state: 'ok' | 'stale';
  fetched_at: string;
  source_ids: string[];
};

export type BalanceLimit = {
  period: '5h' | '1d' | '7d' | '30d' | 'total';
  /** Null without such a limit, or when the host tells only the share used. */
  limit: number | null;
  used: number | null;
  remaining: number | null;
  /** Null means unlimited. */
  used_pct: number | null;
  resets_at: string | null;
};

export type BalanceSource = {
  source_id: string;
  display_name: string;
  vendor: string;
  state: BalanceState;
  error_key: string | null;
  fetched_at: string | null;
  /** What the key was told. One with limits is told nothing of the wallet behind it. */
  basis: 'balance' | 'key_limit' | 'plan' | null;
  limits: BalanceLimit[];
  expires_at: string | null;
  /** False when the host does not say whether the key expires. */
  expiry_known: boolean;
  currency: string | null;
  /** What the host really deducted for this key. */
  today_spend: number | null;
  month_spend: number | null;
};

export type BalanceAccount = {
  id: string;
  kind: 'relay' | 'direct';
  host: string;
  display_name: string | null;
  state: BalanceState;
  error_key: string | null;
  fetched_at: string | null;
  balances: AccountBalance[];
  sources: BalanceSource[];
};

export type BalanceSummary = {
  refresh_interval_seconds: number;
  accounts: BalanceAccount[];
  /** Sources whose host tells an ordinary key no balance. */
  unsupported: string[];
  /** Accounts still being read; absent when none is. */
  pending?: string[];
};

/** What a card resets. `all`, `fable`, `session` and `weekly` are Anthropic's
 *  kinds; `account` is ChatGPT's one kind. */
export type ResetCardKind = 'all' | 'fable' | 'session' | 'weekly' | 'account';

/** Why no card of a kind can be used now. */
export type ResetCardBlock = 'needs_limit' | 'cooldown' | 'unavailable';

export type ResetCard = {
  kind: ResetCardKind;
  /** Positive: a kind the account holds none of is not listed. */
  count: number;
  /** The first of these to expire (UTC), or null when the vendor names none. */
  expires_at: string | null;
  /** Whether the vendor's own statement of what this kind does applies. */
  stated: boolean;
  usable: boolean;
  blocked: ResetCardBlock | null;
  /** When a cooldown ends (UTC); null otherwise or when unknown. */
  blocked_until: string | null;
};

/** One use in flight per account, held by the server so every open page agrees.
 *  `unconfirmed`: the vendor's answer never arrived, so the card may be spent;
 *  it holds until the account is read again. */
export type ResetCardLock = {
  reason: 'in_flight' | 'unconfirmed';
  kind: ResetCardKind;
  since: string;
};

/** `{state:'ok', cards:[]}` holds none; `unread` could not read them. */
export type ResetCards = {
  state: 'ok' | 'unread';
  lock: ResetCardLock | null;
  cards: ResetCard[];
};

export type ResetCardOutcome = 'used' | 'not_used' | 'unconfirmed';
export type ResetCardRefusal = 'not_limited' | 'cooldown' | 'refused' | 'unavailable';

/** `POST /api/models/sources/{id}/reset-cards/use`: what happened, beside the
 *  account's reading taken after it. */
export type ResetCardUse = {
  kind: ResetCardKind;
  outcome: ResetCardOutcome;
  reason: ResetCardRefusal | null;
  cleared: string[];
};
export type ResetCardUseResult = { quota: QuotaSummary; use: ResetCardUse };

export type QuotaValuePeriod = PricedUsage & {
  /** billing_cycle from a configured renewal day, else the trailing 30 days. */
  basis: 'billing_cycle' | 'rolling_30d';
  from_day: string;
  to_day: string;
  renews_on: string | null;
};

export type SourceQuotaValue = UsagePricing & {
  /** Fee-table key; null when the plan is unknown, and then no payback shows. */
  plan_key: string | null;
  fee_usd: number | null;
  /** period.api_cost_usd / fee_usd; null exactly when the fee is unknown. */
  multiple: number | null;
  week: PricedUsage;
  period: QuotaValuePeriod;
};

export type QuotaValueTotals = UsagePricing & {
  week: PricedUsage;
  /** Only the Sources with a known fee; null when none has one. */
  period: (PricedUsage & { sources: number; fee_usd: number; multiple: number }) | null;
};

export type QuotaSummary = {
  refresh_interval_seconds: number;
  sources: SourceQuota[];
  /** Sources whose read is still running past the page deadline; re-read soon. */
  pending?: string[];
  value?: QuotaValueTotals;
};

// ── hosted-tools-status.schema.json ─────────────────────────────────────
/** The catalog's tools, in catalog order (`vibey-hosted-tools.md` §2). */
export const HOSTED_TOOL_NAMES = ['web_search', 'x_search', 'image_generate', 'web_fetch'] as const;
export type HostedToolName = (typeof HOSTED_TOOL_NAMES)[number];
export type HostedSearchToolName = Exclude<HostedToolName, 'image_generate' | 'web_fetch'>;

/** How a call ran: natively in the model's request, through a search executor, or on an image endpoint. */
export type HostedExecutionMode = 'native' | 'executor' | 'service' | 'direct';

/** A positive record: a real response ran the tool on this (Source, model). Display only. */
export type HostedSuccess = { source_id: string; model_id: string; mode: HostedExecutionMode; at: string };

/** A current negative record: routing state until the user clears it or the wire stamp changes. */
export type HostedRefusal = {
  source_id: string;
  model_id: string;
  /** `call`: the tool itself; `replay`: earlier results sent back to it. */
  aspect: 'call' | 'replay';
  at: string;
  /** The HTTP status and upstream code, never provider prose. */
  reason: string;
};

/** What real use learned: the latest success, every pair's positive record, and the current refusals. */
export type HostedToolRunStatus = {
  latest_ok: HostedSuccess | null;
  verified: HostedSuccess[];
  refused: HostedRefusal[];
};

/** The overlay's list price for one hosted tool on a provider (`usd_per_1k` per `unit`). */
export type HostedToolPriceUnit = 'call' | 'search' | 'post' | 'profile' | 'fetch';
export type HostedToolListPrice = {
  unit: HostedToolPriceUnit;
  usd_per_1k: number;
  extra: { unit: HostedToolPriceUnit; usd_per_1k: number }[];
  as_of: string;
  url: string;
};

/** A Source that can execute a search for models that cannot run it natively, with the vendor's executor model. */
export type HostedModelExecutorCandidate = {
  kind: 'model';
  source_id: string;
  model_id: string;
  billing: 'monthly' | 'metered';
  /** A non-official endpoint: its price is the vendor's API price, which it may not bill. */
  relay: boolean;
  /** Null when no list price is known, never zero. */
  price: HostedToolListPrice | null;
  /** Web search only: the executor's switch. Off ends the order and is never tried. Absent (X search) is on. */
  settings?: { enabled: boolean };
};

/** A search service's catalog list price, in searches rather than model calls. */
export type HostedServiceListPrice = HostedToolListPrice & { unit: 'search' };

/** Effective settings. Saved settings and PUT patches keep omitted fields absent instead. */
export type HostedSearchServiceSettings = { results: number; enabled: boolean };

/** A search-service candidate in the active mixed search chain. */
export type HostedServiceExecutorCandidate = {
  kind: 'service';
  source_id: string;
  /** Catalog service id, e.g. exa/search, never a model name. */
  model_id: string;
  billing: 'metered';
  relay: false;
  price: HostedServiceListPrice;
  settings: HostedSearchServiceSettings;
  state: SourceState;
  trial_pending: boolean;
  cooldown_until: string | null;
};
export type HostedExecutorCandidate = HostedModelExecutorCandidate | HostedServiceExecutorCandidate;

/** Optional catalog-declared data-policy provider name and policy link. */
export type HostedSearchServicePrivacy = {
  provider: string;
  url: string;
};

export type HostedSearchServiceVendor = {
  id: string;
  name: string;
  price: HostedServiceListPrice;
  /** Catalog-verified description; null means unknown, not no free tier. */
  free_tier: string | null;
  facts: {
    tool_only: boolean; auto_enroll: boolean; free_check: boolean; built_in?: boolean; requires_setup?: boolean;
    /** Whether the service is on before the user chooses; always sent for built-ins. */
    default_enabled?: boolean;
  };
  /** Host a keyless built-in sends queries to; always sent for built-ins. */
  endpoint?: string;
  /** Optional catalog-declared data-policy disclosure rendered quietly beside the vendor. */
  privacy?: HostedSearchServicePrivacy;
  results_max: number;
  /** Includes opted-out Sources, so a disabled DeepSeek still reads as already added. */
  source_ids: string[];
};

export type HostedModelRef = { source_id: string; model_id: string };

/** One image's price: the vendor's list price, or an estimate from token pricing. */
export type HostedImagePrice = { usd: number; basis: 'list' | 'estimated' };

/** An image model `image_generate` offers now, with its serving Source's billing (a subscription's images are included). */
export type HostedImageModel = HostedModelRef & { description: string; billing: 'monthly' | 'metered'; price: HostedImagePrice | null };

type HostedToolBase = { enabled: boolean; status: HostedToolRunStatus };

type HostedSearchToolBase = HostedToolBase & {
  /** The saved order; null when automatic. */
  executor_order: string[] | null;
  /** The order the gateway would try now. */
  effective_order: string[];
};

export type HostedWebSearchToolStatus = HostedSearchToolBase & {
  name: 'web_search';
  prefer_native: boolean;
  /** Saved partial overrides, never effective defaults. PUT merges only supplied fields. */
  services: Record<string, Partial<HostedSearchServiceSettings>>;
  /** Server-owned creation order; clients never write this back. */
  service_order: string[];
  executor_candidates: HostedExecutorCandidate[];
  /** Present on the active web-search read; older server reads may omit it. */
  service_vendors?: HostedSearchServiceVendor[];
};

export type HostedXSearchToolStatus = HostedSearchToolBase & {
  name: 'x_search';
  executor_candidates: HostedModelExecutorCandidate[];
};

export type HostedSearchToolStatus = HostedWebSearchToolStatus | HostedXSearchToolStatus;

export type HostedImageToolStatus = HostedToolBase & {
  name: 'image_generate';
  /** The saved default; null when default. A saved model no longer available stays, flagged. */
  default_model: (HostedModelRef & { available: boolean }) | null;
  effective_default: HostedModelRef | null;
  /** Exactly the pairs `image_generate` offers now. */
  models: HostedImageModel[];
  /** A catalog fact, not the user's Sources: the vendors whose bundled overlay lists image models. */
  image_offered_by: string[];
};

export type HostedToolStatus = HostedSearchToolStatus | HostedImageToolStatus | HostedWebFetchToolStatus;

export type HostedFetchExecutorCandidate = Omit<HostedServiceExecutorCandidate, 'kind' | 'price' | 'settings'> & {
  kind: 'local' | 'service';
  price: HostedToolListPrice;
  settings: { enabled: boolean };
};

export type HostedWebFetchToolStatus = HostedSearchToolBase & {
  name: 'web_fetch';
  services: Record<string, { enabled?: boolean }>;
  executor_candidates: HostedFetchExecutorCandidate[];
  service_vendors: {
    id: string; name: string; price: HostedToolListPrice; capabilities: ['web_fetch'];
    content_types: string[]; source_ids: string[];
    facts: { built_in: boolean; requires_setup: boolean; auto_enroll: boolean };
  }[];
};

export type HostedToolsStatus = { tools: HostedToolStatus[] };

/** PUT /api/models/hosted-tools/<tool>, per field: an absent field is unchanged, `null` resets it. */
export type HostedToolPut = {
  enabled?: boolean;
  /** web_search only; a boolean, never null. */
  prefer_native?: boolean;
  /** web_search only; null removes a Source override or one of its saved fields. */
  services?: Record<string, { [K in keyof HostedSearchServiceSettings]?: HostedSearchServiceSettings[K] | null } | null>;
  /** web_search only: a model executor's switch; null (or on) restores the default, on. */
  executors?: Record<string, { enabled: boolean } | null>;
  executor_order?: string[] | null;
  default_model?: HostedModelRef | null;
};

/** POST /api/models/hosted-tools/<tool>/clear: one Source (one of its models), or `{}` for every Source. */
export type HostedToolClear = { source_id: string; model_id?: string } | Record<string, never>;

// ── API envelope + request shapes (api.md) ──────────────────────────────
export type ApiOk<T> = { ok: true; contract_version: typeof CONTRACT_VERSION } & T;
export type ApiErr = {
  ok: false;
  contract_version: typeof CONTRACT_VERSION;
  error: string;
  detail?: string;
  /** Present on `source_last_supplier`: the (backend, model) pairs the refused
   *  write would have left with no source, and the named Agents that run them. */
  would_interrupt?: SupplyGap[];
};

/** api.md supply guard — one (backend, model) pair the write would strand, plus
 *  the named Agents affected. `agents` is what the confirm copy names, because
 *  「删除后 pm 将没有可用来源」 is actionable where a bare pair is not. */
export type SupplyGap = {
  backend: AgentBackend;
  model_id: string;
  agents: string[];
};

// ── observation-result.schema.json ─────────────────────────────────────
export type ObservationOutcome =
  | 'observed'
  | 'ambiguous'
  | 'unreachable'
  | 'authentication_failed'
  | 'adapter_error'
  | 'timeout';

export type ObservationAuthentication = 'authenticated' | 'rejected' | 'unknown';
export type ObservationDiscovery = 'succeeded' | 'failed' | 'not_attempted';

export type SourceObservation = {
  contract_version: typeof CONTRACT_VERSION;
  outcome: ObservationOutcome;
  reachable: boolean | null;
  authenticated: ObservationAuthentication;
  protocol: ModelProtocol | null;
  discovery: ObservationDiscovery;
  models: string[];
};

/** POST /api/models/sources/observe — never persists a Source. */
export type ApiKeySourceObservation = {
  vendor: string;
  base_url?: string | null;
  key: string;
  /** Omission auto-detects; a value restricts observation to this protocol. */
  protocol?: ModelProtocol;
};

export type SourceProbeStage = 'success' | 'credential' | 'network' | 'timeout' | 'provider' | 'parse' | 'engine';

export type SourceProbeBodyFormat = 'json' | 'text';

export type SourceProbeProviderResponse = {
  /** Whether an upstream model HTTP response was observed (not the legacy `reachable` pass flag). */
  reached: boolean;
  /** Observed upstream HTTP status, or null when no provider response was observed. */
  http_status: number | null;
  stage: SourceProbeStage;
  /** Bounded, sanitized provider error type, or null. */
  error_type: string | null;
  /** Bounded, sanitized provider error message, or null. */
  error_message: string | null;
  /** Bounded first line of visible reply on success, or null. */
  reply_excerpt: string | null;
  /** Safe low-level diagnostic when no provider result is available, or null. */
  local_error: string | null;
  elapsed_ms: number;
  /** Redacted, backend-pretty-printed response body (capped at 256 KiB), or null when not reached / absent. */
  body?: string | null;
  body_format?: SourceProbeBodyFormat | null;
  /** True only if the backend's 256 KiB runaway safety cap was hit. */
  truncated?: boolean;
};

export type ResponsesContinuationState = 'ws_verified' | 'http_full_history' | 'not_verified';

export type SourceProbeResult = {
  source_id: string;
  model_id: string;
  protocol: ModelProtocol;
  reachable: boolean;
  latency_ms: number;
  error: string | null;
  /** Additive provider-response block; absent on older servers. */
  provider_response?: SourceProbeProviderResponse | null;
  /** Additive OpenAI Responses continuation verdict; absent on older servers and non-Responses Sources. */
  responses_continuation?: ResponsesContinuationState | null;
};

/** POST /api/models/sources — the UI always uses save-first configuration. */
export type ApiKeySourceCreate = {
  kind: 'api_key';
  vendor: string;
  display_name?: string;
  base_url?: string | null;
  key: string;
  /** Stable across a create retry; persisted only when the Source commits. */
  client_nonce?: string;
  /** Omission auto-detects; a value is persisted only after response proof. */
  protocol?: SourceProtocol;
  /** Explicit consent for a repeated, protocol-proven inventory failure. */
  accept_unavailable_inventory?: boolean;
  /** Save independently of verification; inventory discovery is best-effort. */
  save_unverified?: boolean;
};

/**
 * POST /api/models/sources with an `oauth_flow_ref` — the explicit-finalize arm
 * of the create route.
 *
 * NOT used by this UI, on purpose. A terminal `create` flow is already
 * materialized by the status/submit response that reports its success, and the
 * flow binding is consumed with it: posting here afterwards is rejected as
 * `flow_not_found`. The shape stays because the route does; the client's job is
 * to consume the terminal result, not to re-create from it.
 */
export type OAuthSourceCreate = {
  kind: 'subscription';
  vendor: string;
  oauth_flow_ref: string;
  supply_channel: SupplyChannel;
  display_name?: string;
};

/** PATCH /api/models/sources/<id> — display_name and/or base_url only
 *  (contract: never accepts credential material). */
export type SourcePatch = {
  display_name?: string;
  base_url?: string | null;
  force?: boolean;
  would_remove_hops?: RouteHopRef[];
  would_interrupt?: SupplyGap[];
};

/** PUT /api/models/agents/<backend>/sources — replaces the complete order. */
export type AgentSourcesPut = {
  order: string[];
  force?: boolean;
  would_remove_hops?: RouteHopRef[];
  would_interrupt?: SupplyGap[];
};

/** PUT /api/models/agents/<backend>/chain?model=<id> — replaces exact hops. */
export type AgentChainPut = {
  hops: RouteHop[];
  cache_ttl?: CacheTtl | null;
  force?: boolean;
  would_remove_hops?: RouteHopRef[];
  would_interrupt?: SupplyGap[];
};

export type AgentChainMutation = {
  chain: AgentChain;
  removed_hops: RouteHopRef[];
  interrupted: SupplyGap[];
};

/**
 * PUT /api/models/sources/<id>/credential — hub-channel api_key sources only.
 * Also a TOTAL body that rejects unknown keys (`contract_version` included), so
 * `force` is omitted rather than sent false on the unguarded first attempt.
 */
export type CredentialReplace = {
  key: string;
  force?: boolean;
  would_remove_hops?: RouteHopRef[];
  would_interrupt?: SupplyGap[];
};

/**
 * POST /api/models/sources/<id>/reauth. The acknowledgement is server-enforced
 * and unconditional for native sources — pre-login, before anything is
 * destroyed — so the client always confirms and always sends it. Same
 * closed-body rule: nothing else may appear.
 */
export type ReauthRequest = { acknowledge_irreversible: true };

/**
 * The shared tail of both repair routes (api.md "recovery symmetry"), and of a
 * terminal `reauth` OAuth flow.
 *
 * `recovered` is the server's own judgement that the prior state was
 * needs_action/error — the client never re-derives it, and it is also the reason
 * a repair is exempt from the supply guard: `interrupted_pairs` on a recovering
 * write is a report of what is still stranded, not a refusal.
 */
export type SourceRepaired = {
  source: Source;
  recovered: boolean;
  interrupted_pairs: SupplyGap[];
};

/** POST /api/models/sources/<source_id>/models — appends a user-authored model
 *  entry to a Source inventory. */
export type CustomModelCreate = {
  model_id: string;
  display_name?: string | null;
  reasoning_efforts: string[];
};

/** POST /api/models/migration/apply response. */
export type MigrationApplyResult = {
  applied: number;
  sources: Source[];
  /** Projects this import left out because their folder did not answer. */
  silent_projects?: string[];
  /** True when API-key cleanup was requested and a shell startup line stayed in place for a silent project. */
  shell_kept?: boolean;
};
