import i18n, { type i18n as I18n } from 'i18next';

import { forDevicePlatform } from '../device';
import { APP_LANGUAGES, type AppLanguage } from '../options';

/** Namespace that overlays the topic-list vocabulary on top of the shipped catalog. */
export const TOPIC_LIST_NS = 'topicList';

/** Keys that exist only while the topic-list switch is on (not in the shipped catalog). */
export const TOPIC_LIST_ONLY_KEYS = [
  'errors.not_in_list',
  'errors.move_project_archived',
  'errors.move_failed',
] as const;

/** Lazy loaders per app language — downloaded only when the switch is on. */
export const TOPIC_LIST_BUNDLES: Record<AppLanguage, () => Promise<{ default: object }>> = {
  en: () => import('./en.json'),
  zh: () => import('./zh.json'),
};

type OverlayState = {
  enabled: boolean;
  epoch: number;
  baseDefaultNS: string | readonly string[];
  baseFallbackNS: string | readonly string[] | false;
};

const states = new WeakMap<I18n, OverlayState>();

function getState(instance: I18n): OverlayState {
  const existing = states.get(instance);
  if (existing) return existing;
  const defaultNS = instance.options.defaultNS;
  const fallbackNS = instance.options.fallbackNS;
  const created: OverlayState = {
    enabled: false,
    epoch: 0,
    baseDefaultNS: Array.isArray(defaultNS)
      ? [...defaultNS]
      : (typeof defaultNS === 'string' ? defaultNS : 'translation'),
    baseFallbackNS: Array.isArray(fallbackNS) ? [...fallbackNS] : (fallbackNS ?? false),
  };
  states.set(instance, created);
  return created;
}

function settle(load: (done: (errors: unknown) => void) => unknown): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    void load((errors) => {
      const error = Array.isArray(errors) ? errors[0] : errors;
      if (error) reject(error instanceof Error ? error : new Error(String(error)));
      else resolve();
    });
  });
}

async function ensureTopicListLoaded(instance: I18n): Promise<void> {
  const hasBackend = Boolean(
    (instance.services as { backendConnector?: { backend?: unknown } } | undefined)?.backendConnector?.backend,
  );
  if (hasBackend) {
    const switching = (instance as I18n & { isLanguageChangingTo?: string }).isLanguageChangingTo;
    await Promise.all([
      settle((done) => instance.loadNamespaces(TOPIC_LIST_NS, done)),
      switching ? settle((done) => instance.reloadResources(switching, TOPIC_LIST_NS, done as () => void)) : undefined,
    ]);
    return;
  }

  // Static-resource instances (tests, design canvas): populate the overlay
  // namespace directly for each language already present in the store.
  const languages = APP_LANGUAGES.filter(
    (lng) => instance.hasResourceBundle(lng, 'translation') && !instance.hasResourceBundle(lng, TOPIC_LIST_NS),
  );
  await Promise.all(
    languages.map(async (lng) => {
      const loaded = await TOPIC_LIST_BUNDLES[lng]();
      instance.addResourceBundle(lng, TOPIC_LIST_NS, forDevicePlatform(loaded.default), true, true);
    }),
  );
}

/** Whether the topic-list vocabulary overlay is currently active on `instance`. */
export function isTopicListCopyEnabled(instance: I18n = i18n): boolean {
  return states.get(instance)?.enabled === true;
}

/**
 * Fetches the topic-list overlay chunk for the active language without
 * activating it yet. Call before `applyTopicListCopySync(true)` so a live
 * toggle switches words and list state in one React commit.
 */
export async function preloadTopicListCopy(instance: I18n = i18n): Promise<boolean> {
  if (!instance.isInitialized) return true;
  try {
    await ensureTopicListLoaded(instance);
    return true;
  } catch (error) {
    // An optional copy chunk failure must not block the app from rendering.
    console.warn('[i18n] failed to load topicList copy overlay', error);
    return false;
  }
}

/**
 * Synchronously switches the topic-list vocabulary overlay on or off.
 *
 * When `enabled` is false and the overlay was never turned on, this is a
 * no-op that touches nothing on `instance`. Call `preloadTopicListCopy()`
 * first before passing `true` so the chunk is already in memory.
 */
export function applyTopicListCopySync(enabled: boolean, instance: I18n = i18n): void {
  if (!instance.isInitialized) return;
  const existing = states.get(instance);
  if (!enabled && !existing?.enabled) {
    if (existing) existing.epoch += 1;
    return;
  }

  const state = getState(instance);
  state.epoch += 1;

  if (!enabled) {
    instance.options.fallbackNS = Array.isArray(state.baseFallbackNS)
      ? [...state.baseFallbackNS]
      : state.baseFallbackNS;
    const baseDefault = Array.isArray(state.baseDefaultNS) ? state.baseDefaultNS[0] : state.baseDefaultNS;
    instance.setDefaultNamespace(baseDefault || 'translation');
    if (Array.isArray(instance.options.ns)) {
      instance.options.ns = instance.options.ns.filter((ns) => ns !== TOPIC_LIST_NS);
    }
    state.enabled = false;
    if (instance.language) instance.emit('languageChanged', instance.language);
    return;
  }

  const baseDefaults = Array.isArray(state.baseDefaultNS) ? state.baseDefaultNS : [state.baseDefaultNS];
  const baseFallbacks = state.baseFallbackNS === false
    ? []
    : Array.isArray(state.baseFallbackNS)
      ? state.baseFallbackNS
      : [state.baseFallbackNS];
  instance.options.fallbackNS = [...new Set([...baseDefaults, ...baseFallbacks])].filter(
    (ns) => ns !== TOPIC_LIST_NS,
  );
  instance.setDefaultNamespace(TOPIC_LIST_NS);
  if (!state.enabled) {
    state.enabled = true;
    if (instance.language) instance.emit('languageChanged', instance.language);
  }
}

/**
 * Loads (when enabling) and applies the topic-list vocabulary overlay.
 * Safe against concurrent `true`/`false` calls via a per-instance epoch.
 */
export async function setTopicListCopyEnabled(enabled: boolean, instance: I18n = i18n): Promise<void> {
  if (!instance.isInitialized) return;
  if (!enabled) {
    applyTopicListCopySync(false, instance);
    return;
  }

  const state = getState(instance);
  const myEpoch = ++state.epoch;
  const loaded = await preloadTopicListCopy(instance);
  if (!loaded || state.epoch !== myEpoch) return;
  applyTopicListCopySync(true, instance);
}
