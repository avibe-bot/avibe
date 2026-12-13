// Single source of truth for reasoning-effort options, shared by ChatPage, the
// Agents detail panel, and the New Agent dialog. Mirrors the backend lists in
// modules/agents/opencode/utils.py: Codex falls back to minimal..xhigh, Claude is
// low/medium/high (+ xhigh/max on models that support it), OpenCode uses the
// broad superset. Codex/Claude model catalogs override these fallbacks.

/**
 * The unified reasoning-effort vocabulary, weakest to strongest.
 *
 * ONE ordered list for the whole UI, per the tier-provenance spec's "unified
 * vocabulary" section. Two tables used to answer overlapping questions with
 * different words — which efforts an agent BACKEND offers (below) and which
 * tiers the Model Hub editor SUGGESTS (`settings/models/tierSuggestions.ts`) —
 * and disagreed about `minimal` and `max`. Both now draw their members from
 * here, so a value can only be offered on one surface if it is sayable on the
 * other.
 *
 * It is a vocabulary, not a filter. A `reasoning_efforts` list that arrives
 * from a source is an arbitrary-string capability declaration forwarded to the
 * upstream verbatim, so a relay may legitimately declare a tier no protocol
 * ever named; those render and route unchanged. What this list bounds is
 * ordering, display, and what THIS UI proposes on its own initiative.
 *
 * Codex models can declare `ultra` and `persistent`. Neither is a protocol
 * default: an unknown relay model must not be offered an undeclared preset.
 */
// `none` is a known explicit Off value, not a backend/family default. Only a
// model that declares it may offer it; recognizing it does not add capability.
export const REASONING_EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'] as const;

export type ReasoningEffort = (typeof REASONING_EFFORTS)[number];

/**
 * Explicit Off in a model's declared options, distinct from an unset effort.
 * Adapters translate this value; they never add it to a model's capabilities.
 */
export const NO_REASONING_EFFORT = 'none';

// Typed against the vocabulary rather than `string[]`: a backend list that
// drifts away from it then fails to compile, which is the check the spec asks
// for stated where it cannot be forgotten.
export const EFFORT_BY_BACKEND: Record<string, ReasoningEffort[]> = {
  claude: ['low', 'medium', 'high'],
  codex: ['minimal', 'low', 'medium', 'high', 'xhigh'],
  opencode: ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'],
  antigravity: ['low', 'medium', 'high', 'xhigh', 'max'],
};

const DEFAULT_EFFORTS: ReasoningEffort[] = ['low', 'medium', 'high'];

export const effortOptionsFor = (backend: string): string[] => EFFORT_BY_BACKEND[backend] ?? DEFAULT_EFFORTS;

/** Rank in the unified vocabulary; unknown tokens sort after every named rung. */
const effortRank = (effort: string): number => {
  const index = (REASONING_EFFORTS as readonly string[]).indexOf(effort);
  // A finite sentinel — not Infinity — so two unknowns subtract to 0 instead of NaN.
  return index < 0 ? REASONING_EFFORTS.length : index;
};

/** Order a selected-effort list weakest → strongest, then alphabetically for unknowns. */
export const sortEffortsByVocabulary = (efforts: readonly string[]): string[] =>
  [...efforts].sort((left, right) => {
    const delta = effortRank(left) - effortRank(right);
    return delta !== 0 ? delta : left.localeCompare(right);
  });

/** Backends whose catalog carries a "" entry: the set an inherited or custom
 *  model inherits when the catalog does not name it. */
const SHARED_DEFAULT_EFFORT_BACKENDS = new Set(['claude', 'codex']);

/** `__default__` is the IM cards' "let the backend choose" sentinel, not an
 *  effort value, so it never becomes a selectable option here. */
const selectableEfforts = (entries: { value: string; label: string }[]): string[] =>
  entries.filter((option) => option.value !== '__default__').map((option) => option.value);

// Resolve the selectable effort values for a backend + model.
//
// A model's own entry is the answer, whichever backend it came from: the Hub
// catalog states one per model for all three, so gating the lookup by backend
// would silently discard OpenCode's answers. We do not union across models
// because that would offer unsupported pairs.
//
// A missing key and an empty entry are different answers. Missing means nobody
// has said, so Claude/Codex fall back to their catalog's "" set and every
// backend then to its static superset — that is also what `{}` means before the
// catalog loads. An empty entry under this model's own key is a statement —
// "this model does not reason" — and resolves to no efforts, not to the
// generic ladder.
export function resolveEffortOptions(
  backend: string,
  model: string | null | undefined,
  reasoningOptions: Record<string, { value: string; label: string }[]> | undefined,
): string[] {
  const modelKey = model ?? '';
  if (reasoningOptions && Object.prototype.hasOwnProperty.call(reasoningOptions, modelKey)) {
    return selectableEfforts(reasoningOptions[modelKey]);
  }
  const shared = SHARED_DEFAULT_EFFORT_BACKENDS.has(backend)
    && reasoningOptions
    && Object.prototype.hasOwnProperty.call(reasoningOptions, '')
    ? reasoningOptions['']
    : undefined;
  const values = shared ? selectableEfforts(shared) : [];
  return values.length ? values : effortOptionsFor(backend);
}

/**
 * The effort to keep when an Agent moves to a model offering `options`: the current one
 * if the model takes it, otherwise medium where offered, otherwise the first option.
 * No option is itself an answer — a model that states no efforts clears the field
 * rather than keeping a value it cannot run.
 */
export function compatibleEffort(effort: string | null | undefined, options: readonly string[]): string | null {
  if (!effort || options.includes(effort)) return effort ?? null;
  return options.includes('medium') ? 'medium' : options[0] ?? null;
}

export type EffortMenuRef = {
  omitted: readonly string[];
  aliases?: Record<string, string>;
};

/**
 * The declared representative effort for `effort` in an `effort_menu.aliases`
 * map, or null when `effort` is not aliased. Guards against absent maps and
 * inherited `Object.prototype` property names (e.g. `constructor`, `toString`).
 */
export function effortAliasTarget(
  effort: string | null | undefined,
  aliases: Record<string, string> | undefined,
): string | null {
  if (!effort || !aliases || typeof aliases !== 'object' || Array.isArray(aliases)) return null;
  if (!Object.prototype.hasOwnProperty.call(aliases, effort)) return null;
  const target = aliases[effort];
  return typeof target === 'string' && target.length > 0 && target !== effort ? target : null;
}

/**
 * The offered menu option that represents `effort` on `model`: `effort` itself
 * when offered, else its `effort_menu.aliases` representative when offered,
 * else null. Used for active selection and compatibility without rewriting the
 * stored raw value.
 */
export function matchedMenuEffort(
  effort: string | null | undefined,
  model: string | null | undefined,
  options: readonly string[],
  effortMenus?: Record<string, EffortMenuRef>,
): string | null {
  if (!effort) return null;
  if (options.includes(effort)) return effort;
  if (!model || !effortMenus || !Object.prototype.hasOwnProperty.call(effortMenus, model)) return null;
  const target = effortAliasTarget(effort, effortMenus[model]?.aliases);
  return target && options.includes(target) ? target : null;
}

export function isEffortSupported(
  backend: string,
  model: string | null | undefined,
  effort: string | null | undefined,
  reasoningOptions: Record<string, { value: string; label: string }[]> | undefined,
  effortMenus?: Record<string, EffortMenuRef>,
): boolean {
  if (!effort) return true;
  const options = resolveEffortOptions(backend, model, reasoningOptions);
  return matchedMenuEffort(effort, model, options, effortMenus) !== null;
}

/**
 * The saved effort when routing now refuses it on every hop (`effort_menu.omitted`),
 * else null. The menu leaves such an effort out, but a route that already holds
 * it still sends it, so it stays visible as itself, marked, rather than the menu
 * silently reading as some other effort than the one that dispatches. An alias
 * whose target is refused is also refused; a working alias is not.
 */
export function refusedSavedEffort(
  saved: string | null | undefined,
  model: string | null | undefined,
  effortMenus: Record<string, EffortMenuRef> | undefined,
): string | null {
  if (!saved || !model || !effortMenus || !Object.prototype.hasOwnProperty.call(effortMenus, model)) return null;
  const menu = effortMenus[model];
  if (!menu || !Array.isArray(menu.omitted)) return null;
  if (menu.omitted.includes(saved)) return saved;
  const target = effortAliasTarget(saved, menu.aliases);
  return target !== null && menu.omitted.includes(target) ? saved : null;
}

/**
 * The effort token to display for a stored `effort` on `model` when its
 * `effort_menu` is known: returns the declared representative when `effort` is
 * a working alias (`effort_menu.aliases`), otherwise returns stored `effort`
 * unchanged (including when the menu is unknown or `effort` is truly refused).
 * Never mutates stored or transport values.
 */
export function displayEffortForMenu(
  effort: string | null | undefined,
  model: string | null | undefined,
  effortMenus: Record<string, EffortMenuRef> | undefined,
): string | null {
  if (!effort) return null;
  if (!model || !effortMenus || !Object.prototype.hasOwnProperty.call(effortMenus, model)) return effort;
  if (refusedSavedEffort(effort, model, effortMenus) !== null) return effort;
  return effortAliasTarget(effort, effortMenus[model]?.aliases) ?? effort;
}
