// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { afterEach, describe, expect, it, vi } from 'vitest';

import { createIndexedDbOpener, getIndexedDbFactory, openIndexedDb } from './idbOpen';

const originalIndexedDb = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB');

afterEach(() => {
  vi.restoreAllMocks();
  if (originalIndexedDb) {
    Object.defineProperty(globalThis, 'indexedDB', originalIndexedDb);
  }
});

describe('getIndexedDbFactory', () => {
  it('returns the global indexedDB factory when available', () => {
    expect(getIndexedDbFactory()).toBe(indexedDB);
  });

  it('returns null when indexedDB is missing or throws on access', () => {
    Object.defineProperty(globalThis, 'indexedDB', { configurable: true, value: undefined });
    expect(getIndexedDbFactory()).toBeNull();

    Object.defineProperty(globalThis, 'indexedDB', {
      configurable: true,
      get() {
        throw new DOMException('Blocked', 'SecurityError');
      },
    });
    expect(getIndexedDbFactory()).toBeNull();
  });
});

describe('openIndexedDb', () => {
  it('runs onUpgrade and opens the database cleanly', async () => {
    const dbName = `idb-open-test-${Date.now()}-${Math.random()}`;
    const db = await openIndexedDb({
      name: dbName,
      version: 1,
      onUpgrade: (database) => {
        if (!database.objectStoreNames.contains('items')) {
          database.createObjectStore('items', { keyPath: 'id' });
        }
      },
    });
    expect(db).not.toBeNull();
    expect(db!.objectStoreNames.contains('items')).toBe(true);
    db!.close();
  });

  it('resolves null when factory is null or factory.open throws', async () => {
    expect(await openIndexedDb({
      name: 'unused',
      version: 1,
      factory: null,
      onUpgrade: () => {},
    })).toBeNull();

    const throwingFactory = {
      open: () => {
        throw new DOMException('Denied', 'SecurityError');
      },
    } as unknown as IDBFactory;

    expect(await openIndexedDb({
      name: 'unused',
      version: 1,
      factory: throwingFactory,
      onUpgrade: () => {},
    })).toBeNull();
  });

  it('resolves null on onerror and closes late onsuccess after onblocked', async () => {
    const errorReq: Partial<IDBOpenDBRequest> = {};
    const errorFactory = {
      open: () => {
        queueMicrotask(() => errorReq.onerror?.(new Event('error')));
        return errorReq as IDBOpenDBRequest;
      },
    } as unknown as IDBFactory;
    expect(await openIndexedDb({
      name: 'err-db',
      version: 1,
      factory: errorFactory,
      onUpgrade: () => {},
    })).toBeNull();

    const close = vi.fn();
    const blockedReq: Partial<IDBOpenDBRequest> = { result: { close } as unknown as IDBDatabase };
    const blockedFactory = {
      open: () => {
        queueMicrotask(() => {
          blockedReq.onblocked?.(new Event('blocked') as IDBVersionChangeEvent);
          blockedReq.onsuccess?.(new Event('success'));
        });
        return blockedReq as IDBOpenDBRequest;
      },
    } as unknown as IDBFactory;
    expect(await openIndexedDb({
      name: 'blocked-db',
      version: 1,
      factory: blockedFactory,
      onUpgrade: () => {},
    })).toBeNull();
    expect(close).toHaveBeenCalledTimes(1);
  });
});

describe('createIndexedDbOpener', () => {
  it('caches one promise per open, resets on versionchange, and allows retry after a transient failure', async () => {
    let attempt = 0;
    const handles: Array<{ close: ReturnType<typeof vi.fn>; onversionchange: (() => void) | null }> = [];
    const fakeFactory = {
      open: vi.fn(() => {
        attempt += 1;
        const req: Partial<IDBOpenDBRequest> = {};
        if (attempt === 1) {
          queueMicrotask(() => req.onerror?.(new Event('error')));
        } else {
          const handle = { close: vi.fn(), onversionchange: null as (() => void) | null };
          handles.push(handle);
          (req as { result: unknown }).result = handle;
          queueMicrotask(() => req.onsuccess?.(new Event('success')));
        }
        return req as IDBOpenDBRequest;
      }),
    } as unknown as IDBFactory;

    const openDb = createIndexedDbOpener({
      name: 'cached-db',
      version: 1,
      factory: fakeFactory,
      onUpgrade: () => {},
    });

    // Transient failure resolves null and clears the cache so the next call retries.
    expect(await openDb()).toBeNull();

    // Concurrent calls share the same open request and database handle.
    const [first, second] = await Promise.all([openDb(), openDb()]);
    expect(first).toBe(handles[0]);
    expect(second).toBe(first);
    expect(fakeFactory.open).toHaveBeenCalledTimes(2);

    // Another tab triggering versionchange closes the handle and clears the cache.
    handles[0]!.onversionchange?.();
    expect(handles[0]!.close).toHaveBeenCalledTimes(1);

    const reopened = await openDb();
    expect(reopened).toBe(handles[1]);
    expect(fakeFactory.open).toHaveBeenCalledTimes(3);
  });
});
