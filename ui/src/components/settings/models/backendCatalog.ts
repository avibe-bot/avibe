// The backend model catalog: what a backend Agent's menu holds, and how an edit
// to it settles.
//
// One concept for all three backends. Their runtime adapters still differ —
// Claude Code reads the Gateway's Anthropic projection, Codex gets a written
// `model_catalog_json`, OpenCode gets a provider overlay — but those are derived
// artifacts. The catalog is the state, and this module owns its editing. The
// shared read-only ID projection lives in backendCatalogIds.
//
// It deliberately knows nothing about Sources or Routes. A catalog row names a
// model the Agent may select; which supplier serves it stays with the Route, and
// mixing the two here is what the contract's 「no Source id, no upstream model
// id, no priority, no fallback」 rule exists to prevent.
import { routeableCatalogModelIds } from './backendCatalogIds';
import { readFamilyEfforts, readFamilyId } from './familyDisplay';
import type { ModelsApi } from './modelsApi';
import type {
  AgentBackend,
  AgentSupply,
  BackendModel,
  BackendModelCandidates,
  BackendModelOrigin,
  ModelCandidate,
  ModelsDevMatch,
  RouteHop,
} from './types';

/**
 * The model list the server says this backend exposes, derived from the
 * pre-catalog projections.
 *
 * Kept for the rolling-upgrade window only: a server that predates
 * `catalog_models` still answers with `builtin_models`/`menu`, and an Agent card
 * that rendered nothing there would report 「no models」 about a backend that has
 * them. The extras are the same rule the server's own migration applies — a
 * configured Route never becomes invisible just because it postdates the menu.
 */
export function listedModelIds(agent: AgentSupply): string[] {
  const primary = agent.menu_kind === 'fixed' ? agent.builtin_models ?? [] : agent.menu?.checked ?? [];
  const extras = [
    ...(agent.selected_model_id ? [agent.selected_model_id] : []),
    ...(agent.model_supply ?? []).map((model) => model.model_id),
    ...Object.keys(agent.routes ?? {}),
  ];
  const seen = new Set<string>();
  return [...primary, ...extras].filter((modelId) => {
    if (!modelId || seen.has(modelId)) return false;
    seen.add(modelId);
    return true;
  });
}

/** The canonical catalog, or null when this server predates it. Null is the
 *  whole compatibility signal: nothing downstream invents rows to stand in for
 *  a payload the server never sent. */
export const catalogModels = (agent: AgentSupply): BackendModel[] | null => agent.catalog_models ?? null;

/**
 * The model ids an Agent card enumerates, in catalog order.
 *
 * `routeable` is the filter, not `locked`: Claude Code's `Default` is a backend
 * selector that never names a Route key, so a Route row for it would open an
 * editor with nothing to configure. Pre-catalog servers fall back to the legacy
 * projection — OpenCode to its saved menu (dormant routes left behind by an
 * earlier selection are not menu entries), everything else to `listedModelIds`.
 */
export function catalogModelIds(agent: AgentSupply): string[] {
  const catalog = catalogModels(agent);
  if (catalog) {
    return routeableCatalogModelIds(catalog);
  }
  if (agent.menu_kind !== 'open') return listedModelIds(agent);
  return [...new Set(agent.menu?.checked ?? [])].filter(Boolean);
}

/**
 * A row that states nothing — the floor under every other floor here.
 *
 * It is the server's own default for a row it is told nothing about: no
 * modality, and no capability, where `null` is not `false` but 「the projection
 * omits this, so the backend's own default stands」.
 *
 * Every floor below is built from this one so that the direction of the default
 * is 「unstated unless stated」: a field added to `BackendModel` starts unstated
 * in every producer, and a value one of them wants has to be written down to
 * exist. Building the other way round is what put `supports_reasoning: false`
 * into rows nobody had opened — the runtime projection reads that as 「this model
 * does not reason」 and drops the very efforts the row was created with.
 */
const unstatedBackendModel = (): BackendModel => ({
  id: '',
  display_name: null,
  origin: 'manual',
  models_dev_id: null,
  context_window: null,
  max_output_tokens: null,
  input_modalities: [],
  output_modalities: [],
  supports_tools: null,
  supports_reasoning: null,
  reasoning_efforts: [],
  locked: false,
  routeable: true,
});

/** A row the user is about to WRITE BY HAND: text in, text out, tools on — the
 *  floor for any model a coding-agent backend can actually drive. These four are
 *  stated rather than unstated because the editor renders them before it saves
 *  anything, so they are on screen to be changed; a row created without the
 *  editor ever opening starts from `unstatedBackendModel` instead. Reasoning
 *  stays off because an empty `reasoning_efforts` is a decision (「omit the
 *  effort parameter」), not a gap the UI may pre-fill on the user's behalf. */
export const blankBackendModel = (): BackendModel => ({
  ...unstatedBackendModel(),
  input_modalities: ['text'],
  output_modalities: ['text'],
  supports_tools: true,
  supports_reasoning: false,
});

/**
 * A picked candidate, poured into a draft row.
 *
 * Copies exactly the values the server proposed (C2) and leaves every other
 * field unstated. That asymmetry is the contract: the proposal covers what the
 * product already knows about the model — its label, the efforts its suppliers
 * accept, and the exact models.dev description when one names this id — and the
 * rest stays empty until the user fills it, because `PUT` stores the request
 * literally and an invented context window would persist as if the user had
 * stated it.
 *
 * Unstated, NOT the blank floor. The blank floor's `text`/`text`/tools-on/
 * reasoning-off belong to a row the editor is about to show, where they are on
 * screen to be corrected. This row is created by clicking a checkbox in the
 * picker: no editor opens, so anything the floor asserts is a claim the user
 * never saw and the server never made. `supports_reasoning: false` was the
 * expensive one — the runtime projection suppresses `reasoning_efforts`
 * entirely for a row that says it, so a reasoning-capable candidate picked from
 * the list arrived with its tiers and lost them on the way to the Route editor.
 *
 * `origin` comes from the candidate rather than from the group the row was
 * rendered in: the server names the creation path, and reading it back off the
 * group would be this client re-deriving something it was told.
 */
export const candidateBackendModel = (candidate: ModelCandidate): BackendModel => {
  const familyId = readFamilyId(candidate);
  const familyEfforts = readFamilyEfforts(candidate);
  return {
    ...unstatedBackendModel(),
    id: candidate.id,
    display_name: candidate.display_name,
    origin: candidate.origin,
    reasoning_efforts: [...candidate.reasoning_efforts],
    ...(candidate.native_protocol ? { native_protocol: candidate.native_protocol } : {}),
    ...(familyId ? { family_id: familyId } : {}),
    ...(familyEfforts.length > 0 ? { family_efforts: familyEfforts } : {}),
    ...(candidate.models_dev_id
      ? {
          models_dev_id: candidate.models_dev_id,
          context_window: candidate.context_window ?? null,
          max_output_tokens: candidate.max_output_tokens ?? null,
          input_modalities: [...(candidate.input_modalities ?? [])],
          output_modalities: [...(candidate.output_modalities ?? [])],
          supports_tools: candidate.supports_tools ?? null,
          supports_reasoning: candidate.supports_reasoning ?? null,
        }
      : {}),
  };
};

/**
 * Which row an id already names — the single place that decides it.
 *
 * A row the draft or the baseline holds is this user's own description of that
 * model, carrying the context limits, modalities, capabilities and
 * `models_dev_id` they stated. Anything that produces a row for an id has to ask
 * this before building one, because the answer is 「theirs」 far more often than
 * the producer can see: the draft is what is on screen, but the baseline still
 * holds a row the user removed a moment ago and may be re-adding right now.
 * Building over one is how 「remove it, change my mind, re-add it」 came to clear
 * those fields — the baseline still held the full row, so the PUT's three-way
 * merge read the fresh blank one as an edit that emptied them and persisted the
 * emptying.
 *
 * `draftWithId` above owns which id a produced row carries; this owns which row
 * an id names. Both are one function rather than a rule each producer remembers,
 * for the same reason: the producer that is missing from the list is exactly the
 * one nobody checked.
 */
export const heldRowFor = (
  id: string,
  held: readonly BackendModel[],
  saved: readonly BackendModel[],
): BackendModel | null => (
  held.find((model) => model.id === id)
  ?? saved.find((model) => model.id === id)
  ?? null
);

/**
 * The row a draft write lands for one candidate.
 *
 * A candidate is the server's proposal ABOUT a model (C2): a label, and the
 * efforts its suppliers accept. It is not a description of the row, so it is
 * only ever what a row is built from when no description exists yet.
 * `candidateBackendModel` is therefore this function's last branch and is
 * reached through nothing else outside this module, which the boundary test
 * beside it is what keeps true.
 */
export const draftRowFor = (
  pick: ChosenCandidate,
  held: readonly BackendModel[],
  saved: readonly BackendModel[],
): BackendModel => heldRowFor(pick.candidate.id, held, saved) ?? pick.row ?? candidateBackendModel(pick.candidate);

/**
 * One picked candidate, and the projection it was picked against.
 *
 * This is the agreement `expected_suppliers` states (C1): the id the user chose
 * and the suppliers the picker displayed for it. One object, because two records
 * of one agreement can disagree — a set of picked ids beside a map of
 * expectations lets an id leave the set while its promise stays behind, and the
 * next save then sends a projection nobody agreed to. Here, dropping a pick
 * drops its promise with it, and there is no second place for a stale
 * expectation to survive in.
 */
export type ChosenCandidate = {
  candidate: ModelCandidate;
  /** The suppliers on screen, in the shape the write sends them. Absent for a
   *  pick the server did not propose: no supplier was shown, so the write states
   *  no expectation — as a row written in the custom-model editor does — and the
   *  server's own matching (a dated provider ID for an undated one) decides. */
  expected_suppliers?: RouteHop[];
  /** The row a pick the server did not propose lands as: a model the catalog knows
   *  but no provider lists, described by the catalog, or an ID the user typed, on
   *  the editor's defaults. A server candidate has none, so its row is built from
   *  the proposal alone (`candidateBackendModel`). */
  row?: BackendModel;
};

/**
 * A model the catalog knows that no provider lists, as a pick: the row is the
 * catalog's description under the model's own ID — the same fill the custom-model
 * editor's lookup applies. No supplier was shown for it, so it promises none. If
 * the provider does not serve the ID, the chat says so on use.
 */
export const catalogPick = (match: ModelsDevMatch, backend: AgentBackend): ChosenCandidate => {
  const row = applyModelsDevMatch(blankBackendModel(), match, 'models_dev', backend);
  return {
    candidate: {
      id: row.id,
      display_name: row.display_name,
      reasoning_efforts: [...row.reasoning_efforts],
      suppliers: [],
      origin: 'models_dev',
      ...(row.native_protocol ? { native_protocol: row.native_protocol } : {}),
    },
    row,
  };
};

/** An ID the user typed, as a pick: the row the custom-model editor would save
 *  had it been confirmed untouched — its defaults, under the resolved ID. */
export const typedPick = (typed: string, backend: AgentBackend): ChosenCandidate => {
  const row = draftWithId(blankBackendModel(), typed, backend);
  return {
    candidate: {
      id: row.id,
      display_name: null,
      reasoning_efforts: [],
      suppliers: [],
      origin: 'manual',
      ...(row.native_protocol ? { native_protocol: row.native_protocol } : {}),
    },
    row,
  };
};

/** A candidate paired with the suppliers displayed for it — the agreement, taken
 *  from exactly what the row shows. */
export const chosenCandidate = (candidate: ModelCandidate): ChosenCandidate => ({
  candidate,
  expected_suppliers: candidate.suppliers.map((supplier) => ({
    source_id: supplier.source_id,
    model_id: supplier.model_id,
  })),
});

/**
 * The Vibey new-model hint rows, joined strictly to `candidates.providers`.
 *
 * `new_model_ids` arrives in `providers` order; an id that no longer joins to a
 * row in `providers` is dropped rather than manufactured, so every hint carries
 * the server's real display name, efforts, and `suppliers` projection.
 */
export const hintedCandidates = (
  candidates: BackendModelCandidates,
): ModelCandidate[] => {
  const ids = candidates.new_model_ids;
  if (!ids || ids.length === 0) return [];
  const byId = new Map<string, ModelCandidate>();
  for (const candidate of candidates.providers) {
    if (candidate.id && !byId.has(candidate.id)) byId.set(candidate.id, candidate);
  }
  const seen = new Set<string>();
  const rows: ModelCandidate[] = [];
  for (const id of ids) {
    if (!id || seen.has(id)) continue;
    const match = byId.get(id);
    if (!match) continue;
    seen.add(id);
    rows.push(match);
  }
  return rows;
};

/**
 * Every id this read OFFERS, and the candidate it offers for it.
 *
 * Withdrawal has one definition (C1) and this is its only evidence: an id is
 * withdrawn when the server stops offering it. A supplier list that came back
 * empty does not say so — `ModelCandidate.suppliers` is explicit that empty is
 * meaningful, an offered id nothing supplies yet, whose route starts empty — and
 * `origin` cannot say it either, because `origin` records the path a row was
 * created by (C2), not what supplies it now.
 *
 * Only the pickable groups count, in the order and with the first-wins dedupe
 * `pickerGroups` files them by, so 「offered」 means 「a row the picker would put
 * in front of the user」 rather than 「named somewhere in the response」. That
 * makes the answer here and the answer the picker reaches one answer. `in_list`
 * is not an offer: it names what the saved menu already holds.
 */
export const offeredCandidates = (
  candidates: BackendModelCandidates,
): Map<string, ModelCandidate> => {
  const offered = new Map<string, ModelCandidate>();
  for (const candidate of [...hintedCandidates(candidates), ...candidates.builtin, ...candidates.providers]) {
    if (!candidate.id || offered.has(candidate.id)) continue;
    offered.set(candidate.id, candidate);
  }
  return offered;
};

export type PickerGroups = {
  /** Vibey-only newly listed provider models offered first until added, dismissed, or seen 3 times. */
  fresh: ModelCandidate[];
  builtin: ModelCandidate[];
  providers: ModelCandidate[];
  /** Search-only, and never pickable. */
  listed: ModelCandidate[];
};

export const EMPTY_PICKER_GROUPS: PickerGroups = { fresh: [], builtin: [], providers: [], listed: [] };

/**
 * The groups the picker renders, reconciled against the draft the catalog
 * dialog holds.
 *
 * The read projects the SAVED menu, and the list behind that dialog is a draft,
 * so `in_list` on its own would call a row the user just removed 「already in the
 * list」 and offer a row the user just added as though it were new. The draft
 * decides membership; the server still decides what a candidate is, which group
 * serves it, and which suppliers it has.
 *
 * A draft-removed row re-enters wherever `group_if_removed` says, which is the
 * server's own reading of what supplies the id right now (C4) — `null` and
 * absent alike meaning nowhere. Nothing else on the row is consulted for it, and
 * `origin` least of all: `origin` records the path a row was created by (C2), so
 * reading current availability out of it offers a model whose provider was
 * deleted months ago under 「From your providers」. Nor could the client derive
 * the answer if it wanted to — `builtin` is served 「minus menu ids」, so a row
 * still in the menu is by construction absent from it.
 *
 * `Add custom model…` is the way back for anything that ends up nowhere, so
 * being absent costs the user nothing — while being present under a heading that
 * claims a supplier costs them a row nothing can serve.
 *
 * Filing each id once, in group order, is what makes 「every candidate appears
 * exactly once」 a property of the code rather than of the response.
 */
export const pickerGroups = (
  candidates: BackendModelCandidates,
  listedIds: ReadonlySet<string>,
): PickerGroups => {
  const groups: PickerGroups = { fresh: [], builtin: [], providers: [], listed: [] };
  const filed = new Set<string>();
  const file = (candidate: ModelCandidate, group: 'fresh' | 'builtin' | 'providers' | null) => {
    if (!candidate.id || filed.has(candidate.id)) return;
    filed.add(candidate.id);
    if (listedIds.has(candidate.id)) {
      groups.listed.push(candidate);
      return;
    }
    const target = group ?? candidate.group_if_removed ?? null;
    if (target) groups[target].push(candidate);
  };
  for (const candidate of candidates.in_list) file(candidate, null);
  for (const candidate of hintedCandidates(candidates)) file(candidate, 'fresh');
  for (const candidate of candidates.builtin) file(candidate, 'builtin');
  for (const candidate of candidates.providers) file(candidate, 'providers');
  return groups;
};

/** Canonicalize one user-proposed model identity without adding transport state. */
export const backendModelId = (id: string): string => id.trim();

/**
 * The one write that gives a draft row its id.
 *
 * Every id this UI produces lands through here — a catalog model added from the
 * picker, the picker's 「add as a custom model」 seed, and the row the editor
 * finally commits. One chokepoint rather than a rule each producer
 * remembers: a producer that skipped the resolver used to be a defect nobody
 * could see until the backend refused the saved id, and the answer to 「which
 * producers apply it?」 has to be 「there is no other way in」, not a list that a
 * later producer falls off.
 *
 * The id field's own keystrokes are the one thing that does not come through
 * here, and deliberately: while the user is typing, the value is theirs to
 * finish. What they typed is resolved once, when `commit` turns it into a row —
 * so the exemption cannot outlive the dialog.
 */
export const draftWithId = (
  draft: BackendModel,
  id: string,
  backend: AgentBackend,
): BackendModel => ({
  ...draft,
  id: backendModelId(id),
  ...(backend === 'opencode'
    ? { native_protocol: draft.native_protocol ?? 'openai_responses' }
    : {}),
});

/**
 * A models.dev match, poured into a draft — the id included.
 *
 * Adding a catalog model from the picker is choosing a model, not decorating
 * one: the row it creates is the model that was picked, so it carries that
 * model's own id (`model_id`, the id a backend accepts — not the catalog key
 * `models_dev_id`), resolved through `backendModelId` against the provider that
 * offered it. The editor never comes here: there the id is the user's, and the
 * catalog only describes it (`applyModelsDevParameters`).
 *
 * `origin` is passed in rather than derived because the schema defines it as how
 * the row was FIRST created — an existing row keeps its own answer no matter how
 * often it is later re-filled.
 */
export const applyModelsDevMatch = (
  draft: BackendModel,
  match: ModelsDevMatch,
  origin: BackendModelOrigin,
  backend: AgentBackend,
): BackendModel => draftWithId(
  {
    ...draft,
    display_name: match.display_name,
    origin,
    models_dev_id: match.models_dev_id,
    context_window: match.context_window,
    max_output_tokens: match.max_output_tokens,
    input_modalities: [...match.input_modalities],
    output_modalities: [...match.output_modalities],
    supports_tools: match.supports_tools,
    supports_reasoning: match.supports_reasoning,
    reasoning_efforts: [...match.reasoning_efforts],
    ...(backend === 'opencode' ? { native_protocol: match.native_protocol } : {}),
  },
  match.model_id,
  backend,
);

/** The registered model a catalog key names: its last path segment. The same
 *  cut reads a provider-prefixed model ID as the registry would know it. */
export const modelsDevBaseId = (id: string): string => id.slice(id.lastIndexOf('/') + 1);

/**
 * A models.dev answer's parameters, poured into a draft that keeps its own ID
 * and display name.
 *
 * This is describing a model, not choosing one: the row stays the model the
 * user named — a relay's name for it, a variant the catalog files under its
 * base — and takes what the catalog knows about the model it answers to.
 *
 * `origin` is passed in for the reason `applyModelsDevMatch` takes it. `backend`
 * is passed only for a row being added: the API an OpenCode model is answered
 * on comes with the description then, and a saved row keeps the one it has.
 */
export const applyModelsDevParameters = (
  draft: BackendModel,
  match: ModelsDevMatch,
  origin: BackendModelOrigin,
  backend: AgentBackend | null,
): BackendModel => ({
  ...draft,
  origin,
  models_dev_id: match.models_dev_id,
  context_window: match.context_window,
  max_output_tokens: match.max_output_tokens,
  input_modalities: [...match.input_modalities],
  output_modalities: [...match.output_modalities],
  supports_tools: match.supports_tools,
  supports_reasoning: match.supports_reasoning,
  reasoning_efforts: [...match.reasoning_efforts],
  ...(backend === 'opencode' ? { native_protocol: match.native_protocol } : {}),
});

const sameList = (left: readonly unknown[], right: readonly unknown[]): boolean =>
  left.length === right.length && left.every((value, index) => value === right[index]);

/** The fields a models.dev answer decides. Stated once, beside the function that
 *  writes them, and checked against it by a test that applies a match differing
 *  from blank in every field — so a field added to `applyModelsDevMatch` is
 *  cleared by the same change that fills it, or the test says so. */
export const MODELS_DEV_FIELDS = [
  'display_name',
  'origin',
  'models_dev_id',
  'context_window',
  'max_output_tokens',
  'input_modalities',
  'output_modalities',
  'supports_tools',
  'supports_reasoning',
  'reasoning_efforts',
  'native_protocol',
] as const satisfies readonly (keyof BackendModel)[];

/**
 * Take a models.dev answer back out of a draft, because the user said its
 * parameters are not this model's (「清空参数」).
 *
 * Every field the answer decides goes back to the blank floor, the user's later
 * edits to them included: the action is 「start these from empty」, not 「undo
 * the catalog's half」. The id and the display name stay — the id is the model
 * being written, and the name sits with it under 「basic」, not with the
 * parameters the action names. The provenance goes with the parameters, so the
 * row no longer claims a models.dev source it now owes nothing to.
 *
 * Editing the id never comes here: the parameters on screen stay while the id
 * changes, and what the new id answers to is only offered.
 */
export const clearModelsDevParameters = (draft: BackendModel): BackendModel => {
  const blank = blankBackendModel();
  const next: BackendModel = { ...draft };
  for (const field of MODELS_DEV_FIELDS) {
    if (field === 'display_name') continue;
    if (blank[field] === undefined) delete (next as Partial<BackendModel>)[field];
    else Object.assign(next, { [field]: blank[field] });
  }
  return next;
};

/** Equality over the fields a user owns. `locked` and `routeable` are server
 *  projections, so a server that recomputed them has not made the row a user
 *  edit — comparing them would turn every reconnect into a spurious write. */
export const sameBackendModel = (left: BackendModel, right: BackendModel): boolean =>
  left.id === right.id
  && left.display_name === right.display_name
  && left.origin === right.origin
  && left.models_dev_id === right.models_dev_id
  && left.context_window === right.context_window
  && left.max_output_tokens === right.max_output_tokens
  && sameList(left.input_modalities, right.input_modalities)
  && sameList(left.output_modalities, right.output_modalities)
  && left.supports_tools === right.supports_tools
  && left.supports_reasoning === right.supports_reasoning
  && sameList(left.reasoning_efforts, right.reasoning_efforts)
  && left.native_protocol === right.native_protocol;

export const sameCatalog = (left: readonly BackendModel[], right: readonly BackendModel[]): boolean =>
  left.length === right.length && left.every((model, index) => sameBackendModel(model, right[index]));

export type BackendCatalogIntent = {
  removed: ReadonlySet<string>;
  /** Rows this caller added or changed, keyed by id. */
  upserts: BackendModel[];
  /** The caller's complete desired order. */
  order: string[];
};

/** What the user actually did, expressed as ids rather than a whole list — so a
 *  rebase onto a newer server catalog can apply exactly those changes and leave
 *  a concurrent editor's untouched row alone. */
export const backendCatalogIntent = (
  baseline: readonly BackendModel[],
  draft: readonly BackendModel[],
): BackendCatalogIntent => {
  const before = new Map(baseline.map((model) => [model.id, model]));
  const drafted = new Set(draft.map((model) => model.id));
  return {
    removed: new Set(baseline.filter((model) => !drafted.has(model.id)).map((model) => model.id)),
    upserts: draft.filter((model) => {
      const previous = before.get(model.id);
      return !previous || !sameBackendModel(previous, model);
    }),
    order: draft.map((model) => model.id),
  };
};

/**
 * The user's edits, replayed onto a newer catalog.
 *
 * A locked row survives every branch: it cannot be removed and it cannot be
 * edited, so a draft that appears to do either is describing a row the server
 * changed underneath it, not a user decision to honor. Rows the caller never
 * named keep their server order at the end, which is what makes a concurrent
 * addition visible instead of silently dropped.
 */
export const applyBackendCatalogIntent = (
  current: readonly BackendModel[],
  intent: BackendCatalogIntent,
): BackendModel[] => {
  const kept = current.filter((model) => model.locked || !intent.removed.has(model.id));
  const byId = new Map(kept.map((model) => [model.id, model]));
  for (const upsert of intent.upserts) {
    const existing = byId.get(upsert.id);
    if (existing?.locked) continue;
    byId.set(
      upsert.id,
      existing ? { ...upsert, locked: existing.locked, routeable: existing.routeable } : upsert,
    );
  }
  const ordered: BackendModel[] = [];
  const placed = new Set<string>();
  for (const id of intent.order) {
    const model = byId.get(id);
    if (!model || placed.has(id)) continue;
    ordered.push(model);
    placed.add(id);
  }
  for (const model of kept) {
    if (placed.has(model.id)) continue;
    ordered.push(byId.get(model.id) ?? model);
    placed.add(model.id);
  }
  return ordered;
};

/**
 * Renames still pending in a draft, held against a newer list from the server.
 *
 * A rename can be said only while the server still has the old ID and nothing
 * under the new one. A newer list can end that: another editor took the new ID,
 * or removed the model. Replaying the draft as it stands would then remove one
 * model and write over another, with nothing moved. So such a row stops being a
 * rename here, before the replay:
 *
 * - the server has the new ID and not the old one: the row is the server's row
 *   (this rename, or the same one made elsewhere, is already there);
 * - otherwise the row goes back to the ID it was saved under, keeping its other
 *   edits, and whatever the server holds under the new ID is left alone.
 *
 * `renames` maps a row's new ID to the ID it was saved under.
 */
export const settleBackendCatalogRenames = (
  current: readonly BackendModel[],
  draft: readonly BackendModel[],
  renames: ReadonlyMap<string, string>,
): { draft: BackendModel[]; renames: ReadonlyMap<string, string> } => {
  if (renames.size === 0) return { draft: [...draft], renames };
  const held = new Map(current.map((model) => [model.id, model]));
  const pending = new Map<string, string>();
  const settled = draft.map((row) => {
    const from = renames.get(row.id);
    if (from === undefined) return row;
    const taken = held.get(row.id);
    if (held.has(from) && !taken) {
      pending.set(row.id, from);
      return row;
    }
    return taken && !held.has(from) ? taken : { ...row, id: from };
  });
  return { draft: settled, renames: pending };
};

/** Whether a catalog the server now holds already carries this intent — the
 *  only honest answer to an inconclusive PUT, which may have committed. */
export const backendCatalogIntentApplied = (
  current: readonly BackendModel[],
  intent: BackendCatalogIntent,
): boolean => {
  const byId = new Map(current.map((model) => [model.id, model]));
  const intendedIds = new Set(intent.order);
  const intendedOrder = intent.order.filter((id) => byId.has(id));
  const observedOrder = current
    .map((model) => model.id)
    .filter((id) => intendedIds.has(id));
  return [...intent.removed].every((id) => !byId.has(id))
    && intent.upserts.every((upsert) => {
      const landed = byId.get(upsert.id);
      return Boolean(landed) && sameBackendModel(landed as BackendModel, upsert);
    })
    && sameList(observedOrder, intendedOrder);
};

export type BackendCatalogBaseline = {
  agent: AgentSupply;
  /** null when this server predates `catalog_models`: the dialog then reads the
   *  legacy projection and refuses to write, rather than sending a baseline it
   *  assembled itself. */
  models: BackendModel[] | null;
};

/** The catalog read a mutation is allowed to be based on. Unlike the Source
 *  order, a catalog has no second projection to converge against: the list is
 *  the state, so one fresh per-backend read is the whole baseline.
 *
 *  The response must describe the requested backend in gateway mode. Direct
 *  backends use their native provider menu, so accepting that snapshot here
 *  would expose an editor whose saved rows are not projected into the runtime. */
export const readBackendCatalogBaseline = async (
  api: Pick<ModelsApi, 'getAgentSources'>,
  backend: AgentBackend,
): Promise<BackendCatalogBaseline> => {
  const agent = await api.getAgentSources(backend);
  if (agent.backend !== backend || agent.mode !== 'hub') {
    throw new Error('Backend model catalog is unavailable');
  }
  return { agent, models: catalogModels(agent) };
};
