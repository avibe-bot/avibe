import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

/**
 * Single source of truth for whether the `revise-latest` feature is on for this browser.
 * Reads the optional `revise_latest` flag plumbed from `/api/session` through
 * `InstanceAuthorizationContext` (absent -> false; with the switch off, rows ignore
 * all revision fields and draw identically to today).
 */
export function useReviseLatestEnabled(): boolean {
  return useInstanceAuthorization().reviseLatest === true;
}
