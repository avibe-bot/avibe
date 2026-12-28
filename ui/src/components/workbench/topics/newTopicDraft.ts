import {
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from '@/lib/localSnapshots';

const STORAGE_KEY_PREFIX = 'avibe:new-topic-draft:v1:';
const UNCERTAIN_KEY_PREFIX = 'avibe:new-topic-uncertain:v1:';

export interface NewTopicUncertainState {
  sessionId: string;
  error: string;
}

/** Which topic not yet begun: whom it is with and the Project it goes into, or `null` for a
 *  temporary Agent in none (`newTopicAddressee`). Everything below is kept apart by it, so words
 *  begun for one never stand in another's page. */
export type NewTopicAddressee = string | null;

export function newTopicAddressee(partner: string | null, projectId: string | null): NewTopicAddressee {
  return projectId === null ? partner : `${partner ?? ''}@${projectId}`;
}

const memoryDrafts = new Map<string, string>();
const memoryUncertain = new Map<string, NewTopicUncertainState>();
const memoryFailedError = new Map<string, string>();
let lastKnownPrincipal: string | null = getLocalSnapshotPrincipal();
let inFlightSends = new Map<string, number>();
let draftResetVersion = 0;
const draftResetVersions = new Map<string, number>();
let signOutVersion = 0;
const stateListeners = new Set<() => void>();

function notify(): void {
  for (const listener of stateListeners) listener();
}

function readerScope(): string {
  return getLocalSnapshotPrincipal() ?? lastKnownPrincipal ?? '__anon__';
}

const ADDRESSEE_MARK = '::with:';

function scopeKey(who: NewTopicAddressee): string {
  return who === null ? readerScope() : `${readerScope()}${ADDRESSEE_MARK}${who}`;
}

const belongsTo = (scope: string, reader: string) => scope === reader || scope.startsWith(`${reader}${ADDRESSEE_MARK}`);

function draftStorageKey(scope: string): string {
  return `${STORAGE_KEY_PREFIX}${scope}`;
}

function uncertainStorageKey(scope: string): string {
  return `${UNCERTAIN_KEY_PREFIX}${scope}`;
}

function removeStorageItem(key: string): void {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Restricted storage environments fall back to in-memory drafts.
  }
}

function clearScope(scope: string): void {
  memoryDrafts.delete(scope);
  memoryUncertain.delete(scope);
  memoryFailedError.delete(scope);
  removeStorageItem(draftStorageKey(scope));
  removeStorageItem(uncertainStorageKey(scope));
}

function storedScopes(): string[] {
  const scopes: string[] = [];
  try {
    const storage = typeof window === 'undefined' ? null : window.sessionStorage;
    for (let index = 0; storage && index < storage.length; index += 1) {
      const key = storage.key(index) ?? '';
      for (const prefix of [STORAGE_KEY_PREFIX, UNCERTAIN_KEY_PREFIX]) {
        if (key.startsWith(prefix)) scopes.push(key.slice(prefix.length));
      }
    }
  } catch {
    // Restricted storage environments keep nothing to clear.
  }
  return scopes;
}

const knownScopes = () =>
  new Set([...memoryDrafts.keys(), ...memoryUncertain.keys(), ...memoryFailedError.keys(), ...storedScopes()]);

/** Everything one reader began, for every addressee. */
function clearReader(reader: string): void {
  for (const scope of knownScopes()) {
    if (belongsTo(scope, reader)) clearScope(scope);
  }
}

function clearAllScopes(): void {
  for (const scope of knownScopes()) clearScope(scope);
  draftResetVersion += 1;
  notify();
}

// Ignore transient `null` principal (outage / shell remount / expired session for
// the same reader) so the user's draft survives. When the first reader becomes known
// after a cold reload, bump `draftResetVersion` so a mounted NewTopicPage reseeds from
// that reader's stored draft/uncertain state without deleting it. Clear only when
// another account signs in, or on an explicit local-snapshot forget (real sign-out).
subscribeLocalSnapshotPrincipal((next) => {
  if (next === null) return;
  if (lastKnownPrincipal === null) {
    lastKnownPrincipal = next;
    // What another account left in this tab, which was loaded again since.
    for (const scope of knownScopes()) {
      if (!belongsTo(scope, next) && !belongsTo(scope, '__anon__')) clearScope(scope);
    }
    if (![...memoryDrafts.keys()].some((scope) => belongsTo(scope, '__anon__'))) {
      draftResetVersion += 1;
      notify();
    }
    return;
  }
  if (next !== lastKnownPrincipal) {
    clearReader(lastKnownPrincipal);
    inFlightSends = new Map();
    draftResetVersion += 1;
    notify();
  }
  lastKnownPrincipal = next;
});

subscribeLocalSnapshotForget(() => {
  signOutVersion += 1;
  inFlightSends = new Map();
  clearAllScopes();
  lastKnownPrincipal = getLocalSnapshotPrincipal();
});

export function subscribeNewTopicDraftState(listener: () => void): () => void {
  stateListeners.add(listener);
  return () => {
    stateListeners.delete(listener);
  };
}

export function isNewTopicSendInFlight(who: NewTopicAddressee): boolean {
  return (inFlightSends.get(who ?? '') ?? 0) > 0;
}

export function readNewTopicDraftResetVersion(who: NewTopicAddressee): number {
  return draftResetVersion + (draftResetVersions.get(who ?? '') ?? 0);
}

export function readNewTopicSignOutVersion(): number {
  return signOutVersion;
}

/**
 * True while the current reader is still the same account that started an attempt:
 * same-reader authorization/epoch refreshes and transient `null` principals stay
 * true; only an explicit sign-out (`forgetLocalSnapshots`) or a different non-null
 * principal ends the attempt silently.
 */
export function isSameNewTopicReader(
  startPrincipal: string | null,
  startSignOutVersion: number,
): boolean {
  if (signOutVersion !== startSignOutVersion) return false;
  const current = getLocalSnapshotPrincipal();
  if (current !== null && startPrincipal !== null && current !== startPrincipal) return false;
  return true;
}

export function beginNewTopicSend(who: NewTopicAddressee): () => void {
  const key = who ?? '';
  // Another reader starts with a map of their own: a send of the one before ends in the old one.
  const sends = inFlightSends;
  sends.set(key, (sends.get(key) ?? 0) + 1);
  notify();
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    sends.set(key, Math.max(0, (sends.get(key) ?? 0) - 1));
    notify();
  };
}

export function readNewTopicDraft(who: NewTopicAddressee): string {
  const scope = scopeKey(who);
  const inMemory = memoryDrafts.get(scope);
  if (inMemory !== undefined) return inMemory;
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      const saved = window.sessionStorage.getItem(draftStorageKey(scope));
      if (typeof saved === 'string') {
        memoryDrafts.set(scope, saved);
        return saved;
      }
    }
  } catch {
    // Ignore storage access errors.
  }
  return '';
}

export function writeNewTopicDraft(who: NewTopicAddressee, text: string): void {
  const scope = scopeKey(who);
  if (!text) {
    memoryDrafts.delete(scope);
    removeStorageItem(draftStorageKey(scope));
    notify();
    return;
  }
  memoryDrafts.set(scope, text);
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.setItem(draftStorageKey(scope), text);
    }
  } catch {
    // Ignore quota / private-mode storage errors.
  }
  notify();
}

export function readNewTopicUncertain(who: NewTopicAddressee): NewTopicUncertainState | null {
  const scope = scopeKey(who);
  const inMemory = memoryUncertain.get(scope);
  if (inMemory !== undefined) return inMemory;
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      const raw = window.sessionStorage.getItem(uncertainStorageKey(scope));
      if (raw) {
        const parsed = JSON.parse(raw) as Partial<NewTopicUncertainState>;
        if (typeof parsed.sessionId === 'string' && typeof parsed.error === 'string') {
          const valid = { sessionId: parsed.sessionId, error: parsed.error };
          memoryUncertain.set(scope, valid);
          return valid;
        }
      }
    }
  } catch {
    // Ignore storage / parse errors.
  }
  return null;
}

export function writeNewTopicUncertain(who: NewTopicAddressee, state: NewTopicUncertainState | null): void {
  const scope = scopeKey(who);
  if (!state) {
    memoryUncertain.delete(scope);
    removeStorageItem(uncertainStorageKey(scope));
    notify();
    return;
  }
  memoryUncertain.set(scope, state);
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.setItem(uncertainStorageKey(scope), JSON.stringify(state));
    }
  } catch {
    // Ignore quota / private-mode storage errors.
  }
  notify();
}

export function readNewTopicFailedError(who: NewTopicAddressee): string | null {
  return memoryFailedError.get(scopeKey(who)) ?? null;
}

export function writeNewTopicFailedError(who: NewTopicAddressee, message: string | null): void {
  const scope = scopeKey(who);
  if (!message) {
    if (!memoryFailedError.has(scope)) return;
    memoryFailedError.delete(scope);
    notify();
    return;
  }
  memoryFailedError.set(scope, message);
  notify();
}

export function clearNewTopicDraft(who: NewTopicAddressee): void {
  const scope = scopeKey(who);
  clearScope(scope);
  const key = who ?? '';
  draftResetVersions.set(key, (draftResetVersions.get(key) ?? 0) + 1);
  notify();
}
