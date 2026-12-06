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

// Remembers whether the pending Vault requests list (shared by the Inbox and the Vaults page)
// was left unfolded on this device and instance. Folded by default so a burst of pending requests
// does not push the Inbox or Vault inventory off screen; a new request arriving while folded
// updates the header count without unfolding it.
export const VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY = 'avibe.vault.pending-requests-open.v1';

type PendingRequestsStorage = Pick<Storage, 'getItem' | 'setItem'>;

function browserStorage(storage?: PendingRequestsStorage): PendingRequestsStorage | undefined {
  return storage ?? (typeof window !== 'undefined' ? window.localStorage : undefined);
}

/** Folded unless this device recorded the list open; blocked or corrupt storage stays folded. */
export function readVaultPendingRequestsOpen(storage?: PendingRequestsStorage): boolean {
  try {
    return browserStorage(storage)?.getItem(VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

export function writeVaultPendingRequestsOpen(open: boolean, storage?: PendingRequestsStorage): void {
  try {
    browserStorage(storage)?.setItem(VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY, open ? 'true' : 'false');
  } catch {
    // View memory is best-effort in private browsing and restricted storage contexts.
  }
}

/** Remembered open state for the pending Vault requests list, read on mount and saved on change. */
export function useVaultPendingRequestsOpen(): readonly [boolean, (open: boolean) => void] {
  const [open, setOpenState] = useState(() => readVaultPendingRequestsOpen());
  const setOpen = useCallback((next: boolean) => {
    setOpenState(next);
    writeVaultPendingRequestsOpen(next);
  }, []);
  return [open, setOpen] as const;
}
