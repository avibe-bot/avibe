export type OpenIndexedDbOptions = {
  name: string;
  version: number;
  onUpgrade: (db: IDBDatabase, event: IDBVersionChangeEvent) => void;
  onVersionChange?: (db: IDBDatabase) => void;
  factory?: IDBFactory | null;
};

/**
 * Safely read the global `indexedDB` factory, returning `null` during SSR,
 * when unavailable, or when accessing it throws (e.g. embedded/privacy modes).
 */
export function getIndexedDbFactory(): IDBFactory | null {
  try {
    return typeof indexedDB === 'undefined' ? null : (indexedDB ?? null);
  } catch {
    // Some embedded or privacy modes throw on access instead of omitting it.
    return null;
  }
}

/**
 * Open an IndexedDB database with best-effort failure handling: resolves `null`
 * when IndexedDB is unavailable, `open()` throws, or `onerror` / `onblocked`
 * fires, and closes any connection that finishes opening after a prior block.
 */
export function openIndexedDb({
  name,
  version,
  onUpgrade,
  onVersionChange,
  factory = getIndexedDbFactory(),
}: OpenIndexedDbOptions): Promise<IDBDatabase | null> {
  if (!factory) return Promise.resolve(null);
  return new Promise<IDBDatabase | null>((resolve) => {
    let settled = false;
    const finish = (db: IDBDatabase | null) => {
      if (settled) return;
      settled = true;
      resolve(db);
    };
    let request: IDBOpenDBRequest;
    try {
      request = factory.open(name, version);
    } catch {
      finish(null);
      return;
    }
    request.onupgradeneeded = (event) => {
      onUpgrade(request.result, event);
    };
    request.onsuccess = () => {
      const db = request.result;
      if (settled) {
        db.close();
        return;
      }
      if (onVersionChange) {
        db.onversionchange = () => onVersionChange(db);
      }
      finish(db);
    };
    request.onerror = () => finish(null);
    request.onblocked = () => finish(null);
  });
}

/**
 * Create a cached singleton opener for an IndexedDB database. Closes and clears
 * the cached handle on `onversionchange` so another tab's upgrade is never
 * blocked, and clears a failed/blocked attempt so subsequent operations can
 * retry cleanly.
 */
export function createIndexedDbOpener(
  options: Omit<OpenIndexedDbOptions, 'onVersionChange'>,
): () => Promise<IDBDatabase | null> {
  let dbPromise: Promise<IDBDatabase | null> | null = null;
  return () => {
    if (dbPromise) return dbPromise;
    const factory = options.factory !== undefined ? options.factory : getIndexedDbFactory();
    if (!factory) return Promise.resolve(null);
    const pending = openIndexedDb({
      ...options,
      factory,
      onVersionChange: (db) => {
        // Another tab upgrading the schema must not be blocked by this one.
        db.close();
        if (dbPromise === pending) dbPromise = null;
      },
    }).then((db) => {
      if (!db && dbPromise === pending) dbPromise = null;
      return db;
    });
    dbPromise = pending;
    return pending;
  };
}
