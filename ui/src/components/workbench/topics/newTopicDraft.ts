import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from '@/lib/localSnapshots';

const STORAGE_KEY_PREFIX = 'avibe:new-topic-draft:v1:';
const memoryDrafts = new Map<string, string>();
let lastPrincipal = getLocalSnapshotPrincipal();

function scopeKey(): string {
  return getLocalSnapshotPrincipal() ?? '__anon__';
}

function storageKey(scope: string): string {
  return `${STORAGE_KEY_PREFIX}${scope}`;
}

function clearStorageKey(scope: string): void {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.removeItem(storageKey(scope));
    }
  } catch {
    // Restricted storage environments fall back to in-memory drafts.
  }
}

// Clear prior reader's draft on sign-out or principal change so a different
// reader never inherits text typed by the previous account.
subscribeLocalSnapshotPrincipal((next) => {
  if (next === lastPrincipal) return;
  const previous = lastPrincipal ?? '__anon__';
  lastPrincipal = next;
  memoryDrafts.delete(previous);
  clearStorageKey(previous);
});

export function readNewTopicDraft(): string {
  const scope = scopeKey();
  const inMemory = memoryDrafts.get(scope);
  if (inMemory !== undefined) return inMemory;
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      const saved = window.sessionStorage.getItem(storageKey(scope));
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
    clearStorageKey(scope);
    return;
  }
  memoryDrafts.set(scope, text);
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.setItem(storageKey(scope), text);
    }
  } catch {
    // Ignore quota / private-mode storage errors.
  }
}

export function clearNewTopicDraft(): void {
  writeNewTopicDraft('');
}
