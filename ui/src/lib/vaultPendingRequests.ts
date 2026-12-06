import { useCallback, useState } from 'react';

import type { VaultRequest } from '@/context/ApiContext';

/** What a pending request asks the user to do: its card's type, else the row's. */
export const vaultRequestReviewType = (request: VaultRequest) =>
  (request.card as { request_type?: string } | null)?.request_type ?? request.request_type;

const REVIEWABLE = new Set(['access', 'sign', 'provision', 'delete']);

/** A request the user answers from a pending list: use, sign, provide or delete a secret. */
export const isReviewableVaultRequest = (request: VaultRequest) => REVIEWABLE.has(vaultRequestReviewType(request) ?? '');

/** The requests still waiting at `now` (ms): one past its `expires_at` can no longer be answered. */
export function liveVaultRequests(requests: VaultRequest[], now: number): VaultRequest[] {
  return requests.filter((request) => {
    const end = request.expires_at ? Date.parse(request.expires_at) : NaN;
    return Number.isNaN(end) || end > now;
  });
}

// Per-surface fold memory for the pending Vault requests list.
// - First visit with nothing stored: Inbox starts folded (so a burst of requests does not push
//   the Inbox feed off screen), while the Vaults page starts unfolded.
// - Folding records the request IDs present at that moment ("I have seen these"). The section
//   stays folded only while every pending request is one of those; any newer request unfolds it
//   automatically, both live and after a reload, until folded again.
// - The two surfaces use separate keys so folding one never affects the other.
export type VaultPendingRequestsSurface = 'inbox' | 'vaults';

export const VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS: Record<VaultPendingRequestsSurface, string> = {
  inbox: 'avibe.inbox.pending-requests-fold.v1',
  vaults: 'avibe.vaults.pending-requests-fold.v1',
};

export type StoredPendingRequestsFold =
  | { state: 'open' }
  | { state: 'folded'; seenIds: string[] };

type PendingRequestsStorage = Pick<Storage, 'getItem' | 'setItem'>;

function browserStorage(storage?: PendingRequestsStorage): PendingRequestsStorage | undefined {
  return storage ?? (typeof window !== 'undefined' ? window.localStorage : undefined);
}

export function defaultVaultPendingRequestsOpen(surface: VaultPendingRequestsSurface): boolean {
  return surface === 'vaults';
}

export function readVaultPendingRequestsFold(
  surface: VaultPendingRequestsSurface,
  storage?: PendingRequestsStorage,
): StoredPendingRequestsFold | null {
  try {
    const raw = browserStorage(storage)?.getItem(VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS[surface]);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const record = parsed as Record<string, unknown>;
    if (record.state === 'open') return { state: 'open' };
    if (record.state === 'folded' && Array.isArray(record.seenIds)) {
      return {
        state: 'folded',
        seenIds: record.seenIds.filter((id): id is string => typeof id === 'string' && id.length > 0),
      };
    }
    return null;
  } catch {
    return null;
  }
}

export function writeVaultPendingRequestsFold(
  surface: VaultPendingRequestsSurface,
  value: StoredPendingRequestsFold,
  storage?: PendingRequestsStorage,
): void {
  try {
    browserStorage(storage)?.setItem(
      VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS[surface],
      JSON.stringify(value),
    );
  } catch {
    // View memory is best-effort in private browsing and restricted storage contexts.
  }
}

function hasUnseenRequest(requestIds: readonly string[], seenIds: readonly string[]): boolean {
  if (requestIds.length === 0) return false;
  const seen = new Set(seenIds);
  return requestIds.some((id) => !seen.has(id));
}

export function resolveVaultPendingRequestsOpen(
  surface: VaultPendingRequestsSurface,
  fold: StoredPendingRequestsFold | null,
  requestIds: readonly string[],
  defaultFoldSeenIds: readonly string[] | null = null,
): boolean {
  if (fold === null) {
    if (defaultVaultPendingRequestsOpen(surface)) return true;
    return defaultFoldSeenIds !== null && hasUnseenRequest(requestIds, defaultFoldSeenIds);
  }
  if (fold.state === 'open') return true;
  return hasUnseenRequest(requestIds, fold.seenIds);
}

/**
 * Fold state for the pending Vault requests list on one surface: reads storage on mount,
 * auto-unfolds when an unseen request arrives (live or after reload), and persists manual toggles.
 */
export function useVaultPendingRequestsOpen(
  surface: VaultPendingRequestsSurface,
  requests: readonly VaultRequest[],
): readonly [boolean, () => void] {
  const [fold, setFold] = useState<StoredPendingRequestsFold | null>(() => readVaultPendingRequestsFold(surface));
  const [defaultFoldSeenIds, setDefaultFoldSeenIds] = useState<string[] | null>(() =>
    fold === null && !defaultVaultPendingRequestsOpen(surface) && requests.length > 0
      ? requests.map((r) => r.id)
      : null,
  );
  const requestIds = requests.map((r) => r.id);
  // If mounted with requests empty (e.g. a focusRequestId hand-off before the list arrives) on a
  // default-folded surface, capture the first non-empty batch as the baseline so later arrivals unfold.
  if (fold === null && !defaultVaultPendingRequestsOpen(surface) && defaultFoldSeenIds === null && requestIds.length > 0) {
    setDefaultFoldSeenIds(requestIds);
  }
  const expanded = resolveVaultPendingRequestsOpen(surface, fold, requestIds, defaultFoldSeenIds);
  const toggle = useCallback(() => {
    const next: StoredPendingRequestsFold = expanded
      ? { state: 'folded', seenIds: requestIds }
      : { state: 'open' };
    setFold(next);
    writeVaultPendingRequestsFold(surface, next);
  }, [expanded, requestIds, surface]);
  return [expanded, toggle] as const;
}
