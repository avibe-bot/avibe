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

const memoryDrafts = new Map<string, string>();
const memoryUncertain = new Map<string, NewTopicUncertainState>();
const memoryFailedError = new Map<string, string>();
let lastKnownPrincipal: string | null = getLocalSnapshotPrincipal();
let inFlightSends = 0;
let draftResetVersion = 0;
let signOutVersion = 0;
const stateListeners = new Set<() => void>();

function notify(): void {
  for (const listener of stateListeners) listener();
}

function scopeKey(): string {
  return getLocalSnapshotPrincipal() ?? lastKnownPrincipal ?? '__anon__';
}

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

function clearAllScopes(): void {
  for (const scope of new Set([...memoryDrafts.keys(), ...memoryUncertain.keys(), ...memoryFailedError.keys(), scopeKey()])) {
    clearScope(scope);
  }
  if (lastKnownPrincipal) {
    clearScope(lastKnownPrincipal);
  }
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
    if (!memoryDrafts.has('__anon__')) {
      draftResetVersion += 1;
      notify();
    }
    return;
  }
  if (next !== lastKnownPrincipal) {
    clearScope(lastKnownPrincipal);
    draftResetVersion += 1;
    notify();
  }
  lastKnownPrincipal = next;
});

subscribeLocalSnapshotForget(() => {
  signOutVersion += 1;
  clearAllScopes();
  lastKnownPrincipal = getLocalSnapshotPrincipal();
});

export function subscribeNewTopicDraftState(listener: () => void): () => void {
  stateListeners.add(listener);
  return () => {
    stateListeners.delete(listener);
  };
}

export function isNewTopicSendInFlight(): boolean {
  return inFlightSends > 0;
}

export function readNewTopicDraftResetVersion(): number {
  return draftResetVersion;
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

export function beginNewTopicSend(): () => void {
  inFlightSends += 1;
  notify();
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    inFlightSends = Math.max(0, inFlightSends - 1);
    notify();
  };
}

export function readNewTopicDraft(): string {
  const scope = scopeKey();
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

export function writeNewTopicDraft(text: string): void {
  const scope = scopeKey();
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

export function readNewTopicUncertain(): NewTopicUncertainState | null {
  const scope = scopeKey();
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

export function writeNewTopicUncertain(state: NewTopicUncertainState | null): void {
  const scope = scopeKey();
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

export function readNewTopicFailedError(): string | null {
  return memoryFailedError.get(scopeKey()) ?? null;
}

export function writeNewTopicFailedError(message: string | null): void {
  const scope = scopeKey();
  if (!message) {
    if (!memoryFailedError.has(scope)) return;
    memoryFailedError.delete(scope);
    notify();
    return;
  }
  memoryFailedError.set(scope, message);
  notify();
}

export function clearNewTopicDraft(): void {
  const scope = scopeKey();
  clearScope(scope);
  draftResetVersion += 1;
  notify();
}
