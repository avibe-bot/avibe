import i18n from 'i18next';

const pending = new Map<string, Promise<void>>();
/** The languages a part's copy failed in, until a retry brought it. */
const failed = new Map<string, Set<string>>();
let surfaceParts: Record<string, readonly string[]> = {};

/** Registers the copy namespaces each surface loads (called by `./app.ts`). */
export function registerSurfaceParts(parts: Record<string, readonly string[]>): void {
  surfaceParts = parts;
}

function loadNamespacePart(part: string): Promise<void> {
  let loading = pending.get(part);
  if (!loading) {
    const languages = new Set([...(i18n.languages ?? []), ...(failed.get(part) ?? [])]);
    loading = (async () => {
      // A language switch already under way loads only the namespaces in use
      // when it began, so the language it lands on gets this copy here too.
      // (i18next keeps the target in `isLanguageChangingTo`, untyped, and hands
      // either callback the load's errors; src/i18n/app.test.ts covers the switch.)
      const switching = (i18n as typeof i18n & { isLanguageChangingTo?: string }).isLanguageChangingTo;
      if (switching) languages.add(switching);
      await Promise.all([
        // i18next never reads a namespace that failed in a language again by itself:
        // `loadNamespaces`, or a later switch to that language, answers without an error and
        // without the copy, and the page would draw raw keys. Every language it failed in is reloaded.
        settle((done) => (failed.has(part)
          ? i18n.reloadResources([...languages], part, done as () => void)
          : i18n.loadNamespaces(part, done))),
        switching ? settle((done) => i18n.reloadResources(switching, part, done as () => void)) : undefined,
      ]);
      failed.delete(part);
    })().catch((error) => {
      // Drop a failed load so a retry after a transient blip can succeed.
      pending.delete(part);
      failed.set(part, languages);
      throw error;
    });
    pending.set(part, loading);
  }
  return loading;
}

/**
 * Loads the copy one surface draws: the part of the catalog only its lazy pages
 * or dialogs draw (Settings with the Model Hub, Agents, Skills, Harness, Vaults,
 * the setup wizard, the built-in Apps, the Update panel, the desktop pet), one chunk per language, off the first
 * screen (scripts/localeSurfaces.ts). Each loads with it, through `withCopy`,
 * so opening one, or the idle prefetch that fetches it, fetches its copy too,
 * and the surface draws only once both are here. A later language switch fetches
 * the other language's copy before it changes (i18next loads every namespace in
 * use).
 *
 * Copy that fails to load rejects with the fetch's own error, so the page shows
 * the error card whose reload recovers it, as a page whose code failed to
 * download does; like that page, it is fetched again at the next opening. The
 * two-language instance (./index.ts: the design canvas, the tests) holds every
 * key in `translation` and loads nothing here; neither does a surface whose copy
 * all stays with the first screen.
 */
export function loadSurfaceCopy(surface: string): Promise<void> {
  const parts = surfaceParts[surface] ?? [surface];
  return Promise.all(parts.map(loadNamespacePart)).then(() => undefined);
}

/** Loads a lazy page together with its surface's copy (scripts/localeSurfaces.ts checks every loader). */
export function withCopy<T>(surface: string, load: () => Promise<T>): Promise<T> {
  return Promise.all([load(), loadSurfaceCopy(surface)]).then(([module]) => module);
}

/** i18next reports a failed load as a list of errors: reject with the first, the fetch's own. */
function settle(load: (done: (errors: unknown) => void) => unknown): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    void load((errors) => {
      const error = Array.isArray(errors) ? errors[0] : errors;
      if (error) reject(error instanceof Error ? error : new Error(String(error)));
      else resolve();
    });
  });
}
