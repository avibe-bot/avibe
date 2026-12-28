import { useEffect, useState } from 'react';

import { routeableCatalogModelIds } from '../components/settings/models/backendCatalogIds';
import { countByFamilyId, readFamilyEfforts, readFamilyId } from '../components/settings/models/familyDisplay';
import type { ComboboxOption } from '../components/ui/combobox';
import type {
  DirectTrialCatalogModel,
  EffortMenu,
  PickerAgentCatalog,
  PickerCatalogModel,
} from '../components/settings/models/types';
import { ApiError, useApi, type ApiContextType } from '../context/ApiContext';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { useRouteSurfaceActive } from './routeSurfaceActivity';
import { getBackendUiMeta } from './agentBackends';
import { effortAliasTarget } from './effortOptions';

export interface BackendModels {
  /** Selectable model identifiers for the backend. */
  models: string[];
  /** Optional display labels keyed by model identifier; values remain raw ids. */
  modelLabels?: Record<string, string>;
  /** Optional line-2 display IDs keyed by exact model identifier: plain `family_id`
   *  when a single routeable member represents the family, or exact `id` when
   *  multiple saved siblings share a `family_id`. Absent on undeclared rows. */
  modelDisplayIds?: Record<string, string>;
  /** Optional declared plain `family_id` keyed by exact model identifier (search/display only). */
  modelFamilyIds?: Record<string, string>;
  /** Per-model reasoning-effort option sets; undefined when a backend has none.
   *  A Hub catalog leaves out every effort routing would refuse on every hop. */
  reasoningOptions?: Record<string, { value: string; label: string }[]>;
  /** Per model, what routing would do with its efforts now (Model Hub's
   *  `effort_menu`): the efforts left out above, and by Source id the hops that
   *  refuse one the others still serve. Hub catalogs only. */
  effortMenus?: Record<string, EffortMenu>;
  /** The models a fast turn asks for its vendor's fast tier on (Model Hub's
   *  `fast_mode`), minus those whose last fast response did not confirm it ran.
   *  Hub catalogs only: a Direct backend offers none. */
  fastModels?: string[];
  /** The models whose hop was asked for the fast tier and whose last fast
   *  response did not confirm it ran (`fast_mode_confirmed: false`). */
  fastUnconfirmed?: string[];
  /** True while a background remote-catalog refresh may produce a newer snapshot. */
  catalogRefreshPending?: boolean;
  /** Model Hub gave no answer (the read failed, or the server predates the read),
   *  so these are the native list. A Direct-mode answer is an answer: absent. */
  hubUnread?: true;
  /** Source tag when a Direct-mode reply comes from a persisted custom-assistant trial catalog. */
  catalogSource?: 'assistant_trial';
}

/** How a menu reader follows a pending remote catalog refresh: this many re-reads, this far apart. */
export const CATALOG_REFRESH_RETRY_DELAY_MS = 3_500;
export const CATALOG_REFRESH_MAX_RETRIES = 2;

export function modelOptionLabel(model: string, labels?: Record<string, string>): string {
  return labels && Object.prototype.hasOwnProperty.call(labels, model) && labels[model]
    ? labels[model]
    : model;
}

export function backendModelComboboxOptions(
  catalog: Pick<BackendModels, 'models' | 'modelLabels' | 'modelDisplayIds' | 'modelFamilyIds'>,
): ComboboxOption[] {
  return catalog.models.map((model) => {
    const label = modelOptionLabel(model, catalog.modelLabels);
    const displayId = catalog.modelDisplayIds && Object.prototype.hasOwnProperty.call(catalog.modelDisplayIds, model)
      ? catalog.modelDisplayIds[model]
      : undefined;
    const familyId = catalog.modelFamilyIds && Object.prototype.hasOwnProperty.call(catalog.modelFamilyIds, model)
      ? catalog.modelFamilyIds[model]
      : undefined;
    return {
      value: model,
      label,
      ...(displayId && displayId !== label ? { description: displayId } : {}),
      ...(familyId ? { searchTerms: [familyId] } : {}),
    };
  });
}

// In Hub mode the persisted catalog is authoritative. A missing catalog uses
// the native fallback; an explicitly empty catalog remains an empty menu.
const isHubAgent = (agent: PickerAgentCatalog | null, backend: string): agent is PickerAgentCatalog =>
  agent !== null && agent.backend === backend && agent.mode === 'hub';

const isDirectTrialAgent = (agent: PickerAgentCatalog | null, backend: string): agent is PickerAgentCatalog =>
  agent !== null
  && agent.backend === backend
  && agent.mode === 'direct'
  && agent.source === 'assistant_trial'
  && Array.isArray(agent.catalog_models);

export const hubCatalogModels = (agent: PickerAgentCatalog | null, backend: string): BackendModels | null => {
  if (!isHubAgent(agent, backend)) return null;
  const catalog = agent.catalog_models ?? null;
  if (!catalog) return null;
  // A backend-owned selector (such as Claude Code's Default) or a retained
  // model with no currently registered supplying route is not routeable.
  const models = routeableCatalogModelIds(catalog);
  const rows = new Map<string, PickerCatalogModel | DirectTrialCatalogModel>();
  for (const row of catalog) {
    if (row.routeable && row.id && !rows.has(row.id)) rows.set(row.id, row);
  }
  // Model ids are user-controlled map keys. A null prototype keeps ids such as
  // "constructor" and "__proto__" from colliding with Object properties.
  const modelLabels = Object.create(null) as Record<string, string>;
  const modelDisplayIds = Object.create(null) as Record<string, string>;
  const modelFamilyIds = Object.create(null) as Record<string, string>;
  const reasoningOptions = Object.create(null) as Record<string, { value: string; label: string }[]>;
  const effortMenus = Object.create(null) as Record<string, EffortMenu>;
  const fastModels: string[] = [];
  const fastUnconfirmed: string[] = [];
  const familyRows = models.flatMap((id) => {
    const row = rows.get(id);
    return row && 'family_id' in row ? [row] : [];
  });
  const familyCounts = countByFamilyId(familyRows);
  for (const id of models) {
    const row = rows.get(id);
    if (!row) continue;
    const familyId = 'family_id' in row ? readFamilyId(row) : null;
    const familyEfforts = 'family_efforts' in row ? readFamilyEfforts(row) : [];
    if (row.display_name) modelLabels[id] = row.display_name;
    else if (familyId) modelLabels[id] = familyId;
    if (familyId) {
      modelFamilyIds[id] = familyId;
      modelDisplayIds[id] = (familyCounts.get(familyId) ?? 0) > 1 ? id : familyId;
    }
    // Model Hub states what routing would do with each effort now (`effort_menu`):
    // one every hop refuses would only fail, and a duplicate wire spelling is
    // represented by its declared alias target, so neither is offered twice.
    const effortMenu = 'effort_menu' in row ? row.effort_menu : undefined;
    const omitted = new Set(effortMenu?.omitted ?? []);
    const declaredEfforts = familyEfforts.length > 0 ? familyEfforts : (row.reasoning_efforts ?? []);
    const declaredSet = new Set(declaredEfforts);
    // Every routeable model gets a key, including an empty one: the catalog is
    // authoritative here, so "this model does not reason" must be sayable and
    // must not read as "nobody answered" and fall back to the generic ladder.
    reasoningOptions[id] = row.supports_reasoning === false
      ? []
      : declaredEfforts
        .filter((effort) => {
          if (omitted.has(effort)) return false;
          const target = effortAliasTarget(effort, effortMenu?.aliases);
          return !(target && declaredSet.has(target));
        })
        .map((effort) => ({ value: effort, label: effort }));
    if (effortMenu) effortMenus[id] = effortMenu;
    if ('fast_mode' in row && row.fast_mode === true) {
      (row.fast_mode_confirmed === false ? fastUnconfirmed : fastModels).push(id);
    }
  }
  return {
    models,
    modelLabels,
    ...(Object.keys(modelDisplayIds).length > 0 ? { modelDisplayIds } : {}),
    ...(Object.keys(modelFamilyIds).length > 0 ? { modelFamilyIds } : {}),
    reasoningOptions,
    effortMenus,
    fastModels,
    fastUnconfirmed,
  };
};

/**
 * Direct-mode persisted trial catalog for a custom assistant (`source: "assistant_trial"`).
 * Authoritative even when empty; carries no Model Hub supply, effort menus, live probe,
 * or fast tier.
 */
export const directTrialCatalogModels = (agent: PickerAgentCatalog | null, backend: string): BackendModels | null => {
  if (!isDirectTrialAgent(agent, backend)) return null;
  const catalog = agent.catalog_models ?? [];
  const models = routeableCatalogModelIds(catalog);
  const rows = new Map<string, PickerCatalogModel | DirectTrialCatalogModel>();
  for (const row of catalog) {
    if (row.routeable && row.id && !rows.has(row.id)) rows.set(row.id, row);
  }
  const modelLabels = Object.create(null) as Record<string, string>;
  const reasoningOptions = Object.create(null) as Record<string, { value: string; label: string }[]>;
  // An unset model (or an authoritative empty catalog) has no generic effort ladder.
  reasoningOptions[''] = [];
  for (const id of models) {
    const row = rows.get(id);
    if (!row) continue;
    if (row.display_name) modelLabels[id] = row.display_name;
    const efforts = Array.isArray(row.reasoning_efforts)
      ? row.reasoning_efforts.filter((effort): effort is string => typeof effort === 'string' && effort.length > 0)
      : [];
    reasoningOptions[id] = row.supports_reasoning === false
      ? []
      : efforts.map((effort) => ({ value: effort, label: effort }));
  }
  return { models, modelLabels, reasoningOptions, catalogSource: 'assistant_trial' };
};

/**
 * Whether `result` may replace what a surface shows for a backend. Model Hub
 * answers with effort menus; a Hub read that fails comes back as the native
 * list (`hubUnread`), which says nothing about Hub routing and would offer
 * efforts Hub refuses. So once a backend has answered from Hub in a surface's
 * activation, an unread Hub does not replace it: the last answer stands, and the
 * next read asks Hub again. A confirmed Direct answer does replace it.
 */
export const supersedesHubAnswer = (result: BackendModels, knownHub: boolean): boolean =>
  !knownHub || result.effortMenus !== undefined || result.hubUnread !== true;

/**
 * Model Hub's catalog answer for a backend: null when Hub does not serve it,
 * `'unread'` when Hub gave no answer. It starts no CLI.
 *
 * A Hub effort menu follows capability evidence that any turn can change
 * (#2606). The route picker and the Agents page read it again as their menu
 * opens or the effort field is approached. The route picker holds controls
 * while that read is in flight; the Agents page holds model changes and queues
 * the latest effort choice, validating it against the answer before saving.
 * The New Agent dialog writes on Create, so Create reads this
 * answer again and creates only an effort it still offers, and nothing when Hub
 * cannot answer. A write made outside those (a model changed before any read
 * started, or after a read that came back unread) uses the last answer; a stale
 * effort then fails at the turn as `effort_unsupported`, which records the
 * evidence the next read uses.
 */
export async function readHubBackendModels(
  api: ApiContextType,
  backend: string,
): Promise<BackendModels | null | 'unread'> {
  const agent = await api.readModelHubAgentCatalogForModelPicker(backend);
  return agent === null ? 'unread' : hubCatalogModels(agent, backend);
}

// Single source of truth for "list the selectable models for a backend",
// shared by ChatPage, the Agents detail panel, and the New Agent dialog so a
// new backend (or a fix like OpenCode's provider-prefixing) lands in one place.
//
// Ask Hub first because reading OpenCode's live catalog may start OpenCode.
//
// claude / codex expose flat model arrays. OpenCode's Direct options catalog is
// per-provider and returns RAW model ids (never provider-prefixed), so we
// flatten it into ``providerId/modelId`` keys. A projected Hub entry carries
// ``vibe_remote.model_hub_projected`` and keeps its bare canonical id instead;
// the controller derives transport addressing from that row's native protocol.
// Callers keep ``allowCustomValue`` so a model the catalog doesn't know yet can
// still be typed.
export async function fetchBackendModels(
  api: ApiContextType,
  backend: string,
  options?: { quiet?: boolean },
): Promise<BackendModels> {
  const agent = await api.readModelHubAgentCatalogForModelPicker(backend);
  const catalog = hubCatalogModels(agent, backend) ?? directTrialCatalogModels(agent, backend);
  if (catalog) return catalog;
  const native = await nativeBackendModels(api, backend, options);
  return agent === null ? { ...native, hubUnread: true } : native;
}

/**
 * Just the display labels of a backend's models, for a closed picker that names
 * the current model. Reads only what is already on disk: Model Hub's persisted
 * catalog, or Claude/Codex's cached catalog snapshot. OpenCode's live list is
 * never read here — it may start OpenCode, and it carries no labels anyway.
 */
/**
 * The models a backend's turns would run on at their vendor's fast tier, read
 * from Model Hub's persisted catalog only. Returns null when Model Hub did not
 * answer so callers keep any previously known good answer.
 */
export async function fetchBackendFastModels(api: ApiContextType, backend: string): Promise<FastModels | null> {
  const agent = await api.readModelHubAgentCatalogForModelPicker(backend);
  if (agent === null) return null;
  const hub = hubCatalogModels(agent, backend);
  return { offered: hub?.fastModels ?? [], unconfirmed: hub?.fastUnconfirmed ?? [] };
}

/** Where a backend's models stand on the fast tier: asked for and not
 *  contradicted, or asked for and not confirmed by the last fast response. */
export type FastModels = { offered: string[]; unconfirmed: string[] };

export type PickerSummary = {
  labels?: Record<string, string>;
  effortMenus?: Record<string, EffortMenu>;
};

/**
 * Display labels and Hub effort menus for a backend, read once from what is
 * already on disk: Model Hub's persisted catalog, or Claude/Codex/Antigravity's
 * cached catalog snapshot when `includeNativeLabels` is true. OpenCode's live
 * list is never read here — it may start OpenCode, and it carries no labels or
 * Hub effort menus anyway.
 */
export async function fetchBackendPickerSummary(
  api: ApiContextType,
  backend: string,
  includeNativeLabels = true,
): Promise<PickerSummary> {
  const agent = await api.readModelHubAgentCatalogForModelPicker(backend);
  const catalog = hubCatalogModels(agent, backend) ?? directTrialCatalogModels(agent, backend);
  if (catalog) {
    return {
      labels: catalog.modelLabels ?? {},
      effortMenus: catalog.effortMenus ?? {},
    };
  }
  const effortMenus = agent === null ? undefined : Object.create(null) as Record<string, EffortMenu>;
  if (!includeNativeLabels || (backend !== 'claude' && backend !== 'codex' && backend !== 'antigravity')) {
    return { ...(includeNativeLabels ? { labels: {} } : {}), effortMenus };
  }
  return {
    labels: (await nativeBackendModels(api, backend)).modelLabels ?? {},
    effortMenus,
  };
}

async function nativeBackendModels(
  api: ApiContextType,
  backend: string,
  options?: { quiet?: boolean },
): Promise<BackendModels> {
  if (!getBackendUiMeta(backend).capabilities.supports_cli) return { models: [] };
  if (backend === 'claude') {
    const res = options?.quiet ? await api.claudeModels({ quiet: true }) : await api.claudeModels();
    if (res.ok === false) throw new Error(res.error || 'backend_models_unavailable');
    return {
      models: res.ok && res.models ? res.models : [],
      modelLabels: res.model_labels,
      reasoningOptions: res.reasoning_options,
      catalogRefreshPending: res.catalog_refresh_pending,
    };
  }
  if (backend === 'codex') {
    const res = options?.quiet ? await api.codexModels({ quiet: true }) : await api.codexModels();
    if (res.ok === false) throw new Error(res.error || 'backend_models_unavailable');
    return {
      models: res.ok && res.models ? res.models : [],
      modelLabels: res.model_labels,
      reasoningOptions: res.reasoning_options,
      catalogRefreshPending: res.catalog_refresh_pending,
    };
  }
  if (backend === 'antigravity') {
    const res = options?.quiet ? await api.antigravityModels({ quiet: true }) : await api.antigravityModels();
    if (res.ok === false) throw new Error(res.error || 'backend_models_unavailable');
    return {
      models: res.ok && res.models ? res.models : [],
      modelLabels: res.model_labels,
      reasoningOptions: res.reasoning_options,
      catalogRefreshPending: res.catalog_refresh_pending,
    };
  }
  if (backend === 'opencode') {
    // Best-effort: this live catalog remains Owner-only because reading it may
    // start OpenCode. Lower ranks keep the existing typed-value fallback.
    const res = await (
      options?.quiet
        ? api.readOpencodeOptionsForModelPicker({ quiet: true })
        : api.readOpencodeOptionsForModelPicker()
    ).catch((err) => {
      if (err instanceof ApiError && err.code === 'instance_access_forbidden') return null;
      throw err;
    });
    if (!res) return { models: [] };
    if (res.ok === false) throw new Error('backend_models_unavailable');
    const providers: unknown[] = res.ok && Array.isArray(res.data?.models?.providers)
      ? res.data.models.providers
      : [];
    const models = providers.flatMap((provider: unknown) => {
      if (!provider || typeof provider !== 'object') return [];
      const providerRecord = provider as Record<string, unknown>;
      const providerId = typeof providerRecord.id === 'string' ? providerRecord.id : '';
      if (!providerId) return [];
      const rawModels = providerRecord.models;
      const modelEntries: [string, unknown][] = Array.isArray(rawModels)
        ? rawModels.flatMap((model: unknown): [string, unknown][] => {
          if (typeof model === 'string') return [[model, model]];
          if (!model || typeof model !== 'object') return [];
          const modelId = (model as Record<string, unknown>).id;
          return typeof modelId === 'string' ? [[modelId, model]] : [];
        })
        : rawModels && typeof rawModels === 'object'
          ? Object.entries(rawModels)
          : [];
      return modelEntries
        .filter(([modelId]) => Boolean(modelId))
        .map(([modelId, modelInfo]) => {
          if (modelInfo && typeof modelInfo === 'object') {
            const metadata = (modelInfo as Record<string, unknown>).vibe_remote;
            if (
              metadata
              && typeof metadata === 'object'
              && (metadata as Record<string, unknown>).model_hub_projected === true
            ) {
              return modelId;
            }
          }
          return `${providerId}/${modelId}`;
        });
    });
    return {
      models,
      reasoningOptions: res.data?.reasoning_options,
    };
  }
  return { models: [] };
}

/**
 * Whether a model picker shows its "Add model" exit. Only a Model Hub backend
 * has a list to add to, and adding is an Instance Owner action.
 *
 * The one owner of that answer. It comes from a read made while the surface is
 * showing and is dropped the moment it may be stale — the surface is covered
 * (Settings may switch the backend to Direct), the backend changes, or `enabled`
 * turns off — so no exit outlives the read that justified it, and a failed read
 * shows none. `enabled` lets a picker read only while its menu is open.
 */
export function useAddModelAvailable(backend: string, enabled = true): boolean {
  const api = useApi();
  const { capabilities } = useInstanceAuthorization();
  const surfaceActive = useRouteSurfaceActive();
  const readable = enabled && surfaceActive && Boolean(backend) && capabilities.can_manage_instance;
  const [hubBackend, setHubBackend] = useState<string | null>(null);
  useEffect(() => {
    if (!readable) return;
    let cancelled = false;
    void api.readModelHubAgentCatalogForModelPicker(backend).then((agent) => {
      if (!cancelled && isHubAgent(agent, backend)) setHubBackend(backend);
    });
    return () => {
      cancelled = true;
      setHubBackend(null);
    };
  }, [api, backend, readable]);
  return readable && hubBackend === backend;
}

/**
 * Read a backend's model list, then re-read while a remote-catalog refresh is
 * pending. A caller whose surface stays mounted under Settings treats a Settings
 * visit as invalidating what it read: it drops those rows when
 * `useRouteSurfaceActive()` turns false and reads again when it turns true, since
 * the Model Hub there edits the list and may change which catalog supplies it.
 */
export function loadBackendModelsWithRefresh(
  api: ApiContextType,
  backend: string,
  onResult: (result: BackendModels) => void,
  onInitialError?: (err?: unknown) => void,
  options?: { quiet?: boolean },
): () => void {
  let cancelled = false;
  let delivered = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const load = async (retriesRemaining: number) => {
    try {
      const result = await fetchBackendModels(api, backend, options);
      if (cancelled) return;
      delivered = true;
      onResult(result);
      if (result.catalogRefreshPending && retriesRemaining > 0) {
        timer = setTimeout(() => void load(retriesRemaining - 1), CATALOG_REFRESH_RETRY_DELAY_MS);
      }
    } catch (err) {
      if (!cancelled && !delivered) onInitialError?.(err);
    }
  };

  void load(CATALOG_REFRESH_MAX_RETRIES);
  return () => {
    cancelled = true;
    if (timer !== undefined) clearTimeout(timer);
  };
}
