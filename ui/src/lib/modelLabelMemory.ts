import { useEffect, useRef, useSyncExternalStore } from 'react';

import { useApi, type ApiContextType } from '../context/ApiContext';
import type { FastModels } from './backendModels';
import type { EffortMenuRef } from './effortOptions';
import { useRouteSurfaceActive } from './routeSurfaceActivity';

// Friendly model names ("Opus 5.5") for closed pickers, which otherwise only
// know the raw id the route stores. Every catalog answer a picker already reads
// is remembered here and in localStorage, so a trigger normally names its model
// from the first paint without a request. Only a model this browser has never
// seen a label for costs one read — per backend per page load, of what is
// already on disk (see fetchBackendPickerSummary) — and a model with no label
// simply keeps its id.

const STORAGE_KEY = 'avibe.model-labels.v1';

type LabelsByBackend = Record<string, Record<string, string>>;

const isLabelMap = (value: unknown): value is Record<string, string> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value)
  && Object.values(value as Record<string, unknown>).every((label) => typeof label === 'string');

function readStored(): LabelsByBackend {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage.getItem(STORAGE_KEY) : null;
    const parsed = raw ? (JSON.parse(raw) as unknown) : null;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out = Object.create(null) as LabelsByBackend;
    for (const [backend, labels] of Object.entries(parsed as Record<string, unknown>)) {
      if (isLabelMap(labels)) out[backend] = Object.assign(Object.create(null), labels);
    }
    return out;
  } catch {
    return {};
  }
}

let labelsByBackend: LabelsByBackend | null = null;
const listeners = new Set<() => void>();
// Backends whose labels were read (or are being read) this page load.
const readThisLoad = new Set<string>();

const current = (): LabelsByBackend => (labelsByBackend ??= readStored());

/** Record a backend's complete label answer, replacing what was known for it. */
export function rememberModelLabels(backend: string, labels: Record<string, string>): void {
  if (!backend) return;
  readThisLoad.add(backend);
  // The same answer again wakes nobody: a reader that asks on every draw would ask without end.
  const held = current()[backend];
  const ids = Object.keys(labels);
  if (held && ids.length === Object.keys(held).length && ids.every((id) => labelOf(backend, id) === labels[id])) return;
  const next = Object.assign(Object.create(null), current()) as LabelsByBackend;
  next[backend] = Object.assign(Object.create(null), labels);
  labelsByBackend = next;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Storage full or unavailable: the in-memory answer still serves this load.
  }
  for (const listener of listeners) listener();
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

const NO_LABELS: Readonly<Record<string, string>> = Object.freeze({});

const labelOf = (backend: string, model: string): string | null => {
  const labels = current()[backend];
  return labels && Object.prototype.hasOwnProperty.call(labels, model) ? labels[model] : null;
};

/** A backend's remembered labels, reading them once if this browser has none for one of `models`.
 *  A model without one keeps the caller on the raw id. */
export function useRememberedModelLabels(
  backend: string,
  models: readonly (string | null | undefined)[],
): Readonly<Record<string, string>> {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const getLabels = () => current()[backend] ?? NO_LABELS;
  const labels = useSyncExternalStore(subscribe, getLabels, getLabels);
  const missing = models.some((model) => Boolean(model) && labelOf(backend, model!) === null);
  useEffect(() => {
    if (!surfaceActive || !backend || !missing || readThisLoad.has(backend)) return;
    readThisLoad.add(backend);
    effortMenuReadThisLoad.add(backend);
    const epoch = effortMenuEpoch;
    const startSeq = effortMenuSeqByBackend.get(backend) ?? 0;
    void import('./backendModels')
      .then(({ fetchBackendPickerSummary }) => fetchBackendPickerSummary(api, backend, true))
      .then(
        (summary) => {
          rememberModelLabels(backend, summary.labels ?? {});
          if (
            summary.effortMenus !== undefined
            && epoch === effortMenuEpoch
            && (effortMenuSeqByBackend.get(backend) ?? 0) === startSeq
          ) {
            rememberEffortMenus(backend, summary.effortMenus);
          }
        },
        // No answer this load; the open menu still reads the full list.
        () => undefined,
      );
  }, [api, backend, missing, surfaceActive]);
  return labels;
}

/** The remembered label for `model`, or null. */
export function useRememberedModelLabel(backend: string, model: string | null | undefined): string | null {
  useRememberedModelLabels(backend, [model]);
  return backend && model ? labelOf(backend, model) : null;
}

// Per-backend Model Hub `effort_menu` answers held in memory for this page load
// (never persisted to localStorage, because alias/refusal state follows live
// routing). Passive summaries read only what is already known here; a closed
// route trigger with an explicit effort reads Model Hub's persisted catalog at
// most once per backend per surface activation (coalesced with `useRememberedModelLabel`).
// Visiting Settings invalidates `effortMenuReadThisLoad` and bumps `effortMenuEpoch`
// so active surfaces refresh once on return and stale in-flight reads are dropped.

type EffortMenusByBackend = Record<string, Record<string, EffortMenuRef>>;

let effortMenusByBackend: EffortMenusByBackend = Object.create(null) as EffortMenusByBackend;
const effortMenuListeners = new Set<() => void>();
const effortMenuReadThisLoad = new Set<string>();
const effortMenuSeqByBackend = new Map<string, number>();
let effortMenuEpoch = 0;

/** Record a backend's complete in-memory `effort_menu` answer, replacing what was known for it. */
export function rememberEffortMenus(backend: string, menus: Record<string, EffortMenuRef>): void {
  if (!backend) return;
  effortMenuReadThisLoad.add(backend);
  effortMenuSeqByBackend.set(backend, (effortMenuSeqByBackend.get(backend) ?? 0) + 1);
  const next = Object.assign(Object.create(null), effortMenusByBackend) as EffortMenusByBackend;
  const copy = Object.create(null) as Record<string, EffortMenuRef>;
  for (const [modelId, menu] of Object.entries(menus)) {
    copy[modelId] = menu;
  }
  next[backend] = copy;
  effortMenusByBackend = next;
  for (const listener of effortMenuListeners) listener();
}

/** Drop remembered `effort_menu` state (e.g. when Settings covers a surface)
 *  so nothing read before the visit survives, active triggers refresh once on
 *  return, and in-flight pre-Settings reads are dropped. */
export function invalidateEffortMenus(): void {
  effortMenuEpoch += 1;
  effortMenuReadThisLoad.clear();
  if (Object.keys(effortMenusByBackend).length > 0) {
    effortMenusByBackend = Object.create(null) as EffortMenusByBackend;
    for (const listener of effortMenuListeners) listener();
  }
}

/** Current invalidation epoch for guarding async callers against pre-Settings writes. */
export function currentEffortMenuEpoch(): number {
  return effortMenuEpoch;
}

const subscribeEffortMenus = (listener: () => void) => {
  effortMenuListeners.add(listener);
  return () => effortMenuListeners.delete(listener);
};

/** Synchronously read a backend's already-known in-memory `effort_menu` map without fetching. */
export function knownEffortMenus(backend: string | null | undefined): Record<string, EffortMenuRef> | undefined {
  if (!backend || !Object.prototype.hasOwnProperty.call(effortMenusByBackend, backend)) return undefined;
  return effortMenusByBackend[backend];
}

/** Passively subscribe to a backend's already-known in-memory `effort_menu` map (zero fetches). */
export function useKnownEffortMenus(backend: string | null | undefined): Record<string, EffortMenuRef> | undefined {
  const getSnapshot = () => knownEffortMenus(backend);
  return useSyncExternalStore(subscribeEffortMenus, getSnapshot, getSnapshot);
}

/** Passively subscribe to all already-known in-memory `effort_menu` maps (zero fetches). */
export function useAllKnownEffortMenus(): EffortMenusByBackend {
  const getSnapshot = () => effortMenusByBackend;
  return useSyncExternalStore(subscribeEffortMenus, getSnapshot, getSnapshot);
}

/** A backend's in-memory `effort_menu` map; when `wanted`, reads Model Hub's
 *  persisted catalog at most once per backend per surface activation (coalesced with label reads). */
export function useRememberedEffortMenus(
  backend: string,
  wanted: boolean,
): Record<string, EffortMenuRef> | undefined {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const menus = useKnownEffortMenus(backend);
  const prevActiveRef = useRef(surfaceActive);
  useEffect(() => {
    const wasActive = prevActiveRef.current;
    prevActiveRef.current = surfaceActive;
    if (wasActive && !surfaceActive) invalidateEffortMenus();
  }, [surfaceActive]);
  useEffect(() => {
    if (!wanted || !surfaceActive || !backend || effortMenuReadThisLoad.has(backend)) return;
    const epoch = effortMenuEpoch;
    const startSeq = effortMenuSeqByBackend.get(backend) ?? 0;
    effortMenuReadThisLoad.add(backend);
    void import('./backendModels')
      .then(({ fetchBackendPickerSummary }) => fetchBackendPickerSummary(api, backend, false))
      .then(
        (summary) => {
          if (epoch !== effortMenuEpoch || (effortMenuSeqByBackend.get(backend) ?? 0) !== startSeq) return;
          if (summary.labels && Object.keys(summary.labels).length > 0 && !readThisLoad.has(backend)) {
            rememberModelLabels(backend, summary.labels);
          }
          if (summary.effortMenus !== undefined) rememberEffortMenus(backend, summary.effortMenus);
        },
        () => undefined,
      );
  }, [api, backend, wanted, surfaceActive]);
  return menus;
}

// Where each model stands on its vendor's fast tier, for a closed picker's
// fast-mode mark: it shows only while the Session asks for the fast tier AND its
// model's hop is asked for it without its last fast response saying otherwise.
// Remembered from every catalog answer a picker reads, so the mark paints from
// the first frame. Unlike a label, the answer follows routing and what the last
// fast response reported, which Settings, another client or the last turn may
// have changed since it was stored: a picker that needs it reads Model Hub's
// persisted catalog once per backend per page load, and again when a fast turn
// ends (refreshFastModels).

const FAST_STORAGE_KEY = 'avibe.fast-models.v2';

type FastByBackend = Record<string, FastModels>;

/** Where a model stands: offered, asked for but not confirmed by its last fast
 *  response, or neither (no fast tier on its hop, or not known yet). */
export type FastModelState = 'offered' | 'unconfirmed' | null;

const isModelList = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((model) => typeof model === 'string');

function readStoredFast(): FastByBackend {
  try {
    const raw = typeof window !== 'undefined' ? window.localStorage.getItem(FAST_STORAGE_KEY) : null;
    const parsed = raw ? (JSON.parse(raw) as unknown) : null;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out = Object.create(null) as FastByBackend;
    for (const [backend, entry] of Object.entries(parsed as Record<string, unknown>)) {
      const { offered, unconfirmed } = (entry ?? {}) as Record<string, unknown>;
      if (isModelList(offered) && isModelList(unconfirmed)) out[backend] = { offered, unconfirmed };
    }
    return out;
  } catch {
    return {};
  }
}

let fastByBackend: FastByBackend | null = null;
const fastListeners = new Set<() => void>();
const fastReadThisLoad = new Set<string>();

const currentFast = (): FastByBackend => (fastByBackend ??= readStoredFast());

/** Record a backend's complete fast-tier answer, replacing what was known for it. */
export function rememberFastModels(backend: string, models: FastModels): void {
  if (!backend) return;
  fastReadThisLoad.add(backend);
  const next = Object.assign(Object.create(null), currentFast()) as FastByBackend;
  next[backend] = { offered: [...models.offered], unconfirmed: [...models.unconfirmed] };
  fastByBackend = next;
  try {
    window.localStorage.setItem(FAST_STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Storage full or unavailable: the in-memory answer still serves this load.
  }
  for (const listener of fastListeners) listener();
}

/** Read a backend's fast-tier answer again now, as after a fast turn whose
 *  response may have confirmed or contradicted it. A null Hub answer leaves
 *  any previously remembered good answer untouched. */
export function refreshFastModels(api: ApiContextType, backend: string): void {
  if (!backend) return;
  fastReadThisLoad.add(backend);
  void import('./backendModels')
    .then(({ fetchBackendFastModels }) => fetchBackendFastModels(api, backend))
    .then(
      (models) => {
        if (models !== null) rememberFastModels(backend, models);
      },
      () => undefined,
    );
}

const subscribeFast = (listener: () => void) => {
  fastListeners.add(listener);
  return () => fastListeners.delete(listener);
};

/** True once Model Hub has answered for `backend` (either in this load or storage). */
export function useFastModelsKnown(backend: string): boolean {
  const getKnown = () => Boolean(backend && currentFast()[backend] !== undefined);
  return useSyncExternalStore(subscribeFast, getKnown, getKnown);
}

/** Where `model` stands on its vendor's fast tier as far as this browser knows;
 *  when `wanted`, reads the backend's answer again once per page load. */
export function useRememberedFastModel(
  backend: string,
  model: string | null | undefined,
  wanted: boolean,
): FastModelState {
  const api = useApi();
  const getFast = () => (backend ? currentFast()[backend] ?? null : null);
  const known = useSyncExternalStore(subscribeFast, getFast, getFast);
  useEffect(() => {
    if (!wanted || !backend || fastReadThisLoad.has(backend)) return;
    refreshFastModels(api, backend);
  }, [api, backend, wanted]);
  if (!model || !known) return null;
  if (known.offered.includes(model)) return 'offered';
  return known.unconfirmed.includes(model) ? 'unconfirmed' : null;
}
