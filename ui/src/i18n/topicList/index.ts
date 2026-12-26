import i18n, { type i18n as I18n } from 'i18next';

import { forDevicePlatform } from '../device';
import { APP_LANGUAGES, appLanguageFor, type AppLanguage } from '../options';

/** Namespace that overlays the topic-list vocabulary on top of the shipped catalog. */
export const TOPIC_LIST_NS = 'topicList';

/** Keys that exist only while the topic-list switch is on (not in the shipped catalog). */
export const TOPIC_LIST_ONLY_KEYS = [
  'errors.not_in_list',
  'errors.move_project_archived',
  'errors.move_failed',
  'errors.move_refused',
  'topics.summary.image',
  'topics.summary.imageNamed',
] as const;

/** Lazy loaders per app language — downloaded only when the switch is on. */
export const TOPIC_LIST_BUNDLES: Record<AppLanguage, () => Promise<{ default: object }>> = {
  en: () => import('./en.json'),
  zh: () => import('./zh.json'),
};

type OverlayState = {
  enabled: boolean;
  pendingNotify: boolean;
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
    pendingNotify: false,
    epoch: 0,
    baseDefaultNS: Array.isArray(defaultNS)
      ? [...defaultNS]
      : (typeof defaultNS === 'string' ? defaultNS : 'translation'),
    baseFallbackNS: Array.isArray(fallbackNS) ? [...fallbackNS] : (fallbackNS ?? false),
  };
  states.set(instance, created);
  return created;
}

function settleQuietly(load: (done: (errors?: unknown) => void) => unknown): Promise<void> {
  return new Promise<void>((resolve) => {
    void load(() => resolve());
  });
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/**
 * In static two-language instances (`src/i18n/index.ts`, where `fallbackLng` is
 * `'en'`), i18next walks every fallback language inside `topicList` before
 * checking `translation`. Mirror shipped Chinese strings into the in-memory
 * `zh/topicList` bundle for keys overridden only in English so English-only
 * overrides never bleed onto a Chinese page (while `zh.json` on disk keeps zero
 * copies of unchanged strings).
 */
function shadowFallbackOnlyKeys(
  targetOverlay: Record<string, unknown>,
  fallbackOverlay: Record<string, unknown>,
  shippedTarget: Record<string, unknown> | undefined,
): Record<string, unknown> {
  if (!shippedTarget) return targetOverlay;
  const out: Record<string, unknown> = { ...targetOverlay };
  for (const [key, fallbackVal] of Object.entries(fallbackOverlay)) {
    const existing = out[key];
    const shipped = shippedTarget[key];
    if (isPlainObject(fallbackVal)) {
      const shadowed = shadowFallbackOnlyKeys(
        isPlainObject(existing) ? existing : {},
        fallbackVal,
        isPlainObject(shipped) ? shipped : undefined,
      );
      if (Object.keys(shadowed).length > 0) out[key] = shadowed;
    } else if (existing === undefined && shipped !== undefined) {
      out[key] = shipped;
    }
  }
  return out;
}

async function ensureTopicListLoaded(instance: I18n): Promise<void> {
  const hasBackend = Boolean(
    (instance.services as { backendConnector?: { backend?: unknown } } | undefined)?.backendConnector?.backend,
  );
  if (hasBackend) {
    const activeLng = appLanguageFor(instance.resolvedLanguage || instance.language || 'en');
    const hadBefore = instance.hasResourceBundle(activeLng, TOPIC_LIST_NS);
    const alreadyRequested = Array.isArray(instance.options.ns) && instance.options.ns.includes(TOPIC_LIST_NS);
    const switching = (instance as I18n & { isLanguageChangingTo?: string }).isLanguageChangingTo;
    const switchingLng = switching ? appLanguageFor(switching) : null;
    // Do not let an unrelated namespace's error decide our load: i18next hands
    // any concurrent read failure to every waiting loadNamespaces() call.
    // Decide solely from whether our own bundle actually landed.
    // When TOPIC_LIST_NS is already in options.ns without a bundle (e.g. an
    // earlier read or language-switch read failed and i18next cached state -1),
    // reloadResources() forces a real retry instead of loadNamespaces() skipping it.
    await Promise.all([
      !alreadyRequested
        ? settleQuietly((done) => instance.loadNamespaces(TOPIC_LIST_NS, done))
        : !hadBefore
          ? settleQuietly((done) => instance.reloadResources(activeLng, TOPIC_LIST_NS, done))
          : undefined,
      switchingLng && !instance.hasResourceBundle(switchingLng, TOPIC_LIST_NS)
        ? settleQuietly((done) => instance.reloadResources(switchingLng, TOPIC_LIST_NS, done))
        : undefined,
    ]);
    if (!instance.hasResourceBundle(activeLng, TOPIC_LIST_NS)) {
      throw new Error(`topicList bundle failed to load for ${activeLng}`);
    }
    if (!hadBefore) getState(instance).pendingNotify = true;
    return;
  }

  // Static-resource instances (tests, design canvas): populate the overlay
  // namespace directly for each language already present in the store.
  const languages = APP_LANGUAGES.filter(
    (lng) => instance.hasResourceBundle(lng, 'translation') && !instance.hasResourceBundle(lng, TOPIC_LIST_NS),
  );
  if (languages.length === 0) return;
  const loadedEntries = await Promise.all(
    languages.map(
      async (lng) =>
        [lng, forDevicePlatform((await TOPIC_LIST_BUNDLES[lng]()).default) as Record<string, unknown>] as const,
    ),
  );
  const loadedByLng = Object.fromEntries(loadedEntries) as Partial<Record<AppLanguage, Record<string, unknown>>>;
  const enBundle =
    loadedByLng.en
    ?? (instance.getResourceBundle('en', TOPIC_LIST_NS) as Record<string, unknown> | undefined);

  for (const [lng, bundle] of loadedEntries) {
    const finalBundle =
      lng === 'zh' && enBundle
        ? shadowFallbackOnlyKeys(
            bundle,
            enBundle,
            instance.getResourceBundle('zh', 'translation') as Record<string, unknown> | undefined,
          )
        : bundle;
    instance.addResourceBundle(lng, TOPIC_LIST_NS, finalBundle, true, true);
  }
}

/** Whether the topic-list vocabulary overlay is currently active and loaded for the active language on `instance`. */
export function isTopicListCopyEnabled(instance: I18n = i18n): boolean {
  if (states.get(instance)?.enabled !== true) return false;
  if (!instance.isInitialized) return true;
  const activeLng = appLanguageFor(instance.resolvedLanguage || instance.language || 'en');
  return instance.hasResourceBundle(activeLng, TOPIC_LIST_NS);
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
 * When `enabled` is false and the overlay was never turned on or preloaded,
 * this is a no-op that touches nothing on `instance`. Call
 * `preloadTopicListCopy()` first before passing `true` so the chunk is already
 * in memory.
 */
export function applyTopicListCopySync(enabled: boolean, instance: I18n = i18n): void {
  if (!instance.isInitialized) return;
  const existing = states.get(instance);
  if (!enabled && !existing?.enabled) {
    if (existing) {
      existing.epoch += 1;
      existing.pendingNotify = false;
    }
    // Clear an abandoned preload so a later language switch does not download
    // the other locale's overlay while the switch is off.
    if (Array.isArray(instance.options.ns) && instance.options.ns.includes(TOPIC_LIST_NS)) {
      instance.options.ns = instance.options.ns.filter((ns) => ns !== TOPIC_LIST_NS);
    }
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
    state.pendingNotify = false;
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
  const shouldNotify = !state.enabled || state.pendingNotify;
  state.enabled = true;
  state.pendingNotify = false;
  if (shouldNotify && instance.language) {
    instance.emit('languageChanged', instance.language);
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
