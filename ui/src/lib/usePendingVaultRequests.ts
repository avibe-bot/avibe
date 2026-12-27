import { useCallback, useEffect, useRef, useState } from 'react';

import { ApiError, useApi, type VaultRequest } from '@/context/ApiContext';
import { useVaultRequestRefresh } from '@/lib/useVaultRequestRefresh';
import { useLatestRef } from './useLatestRef';

/**
 * Pending vault requests (access/sign/provision/delete) for one chat session. Fed by
 * `vaults.updated`, with polling only when the controller event bridge is down,
 * and cleared and re-read when the viewer's authorization changes.
 * A timer also refreshes at the earliest visible `expires_at` because expiry
 * emits no event. Lifted into a hook so the in-scroll cards and floating
 * approval bar share one source.
 */
export function usePendingVaultRequests(sessionId: string): { requests: VaultRequest[]; refresh: () => void } {
  const api = useApi();
  const [requests, setRequests] = useState<VaultRequest[]>([]);
  // Monotonic load token: a load started for session A must not install its result after a newer
  // load (session B, or a refresh) has begun — else A's requests land in B's chat.
  const loadSeq = useRef(0);
  // Latest requested session, updated synchronously during render so an async load resolving after
  // a switch (its effect hasn't bumped the token yet) is still rejected.
  const currentSessionRef = useLatestRef(sessionId);

  // Reset stale rows *during render* (not a post-commit effect) so switching from session A to B
  // never paints A's cards/float for a frame — the hook state now outlives the switch. This is
  // React's supported "adjust state when a prop changes" pattern.
  const [displayedSession, setDisplayedSession] = useState(sessionId);
  if (displayedSession !== sessionId) {
    setDisplayedSession(sessionId);
    setRequests([]);
  }

  const load = useCallback(async () => {
    if (!sessionId) {
      loadSeq.current += 1;
      setRequests([]);
      return;
    }
    const seq = (loadSeq.current += 1);
    const forSession = sessionId;
    try {
      // Server-side session scoping (before the global limit); reject silently so an error
      // neither raises a toast nor looks like an empty list.
      const res = await api.getVaultRequests({ status: 'pending', session: forSession }, { quiet: true });
      // Reject if a newer load started, or the session changed under us before this resolved.
      if (seq !== loadSeq.current || forSession !== currentSessionRef.current) return;
      if (!Array.isArray(res?.requests)) return;
      const mine = res.requests.filter((r) => {
        const type = (r.card as { request_type?: string } | null)?.request_type ?? r.request_type;
        return type === 'access' || type === 'sign' || type === 'provision' || type === 'delete';
      });
      setRequests(mine);
    } catch (err) {
      if (seq !== loadSeq.current || forSession !== currentSessionRef.current) return;
      // Only a refusal (401/403) clears rows; server/network errors keep pending approvals visible.
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setRequests([]);
      }
    }
  }, [api, sessionId]);

  useVaultRequestRefresh(load);

  // Requests read under the old authorization may no longer be this viewer's to
  // approve, and no `vaults.updated` is promised for that: drop them at once and
  // re-read. The new load's token fences any read still in flight.
  useEffect(() => api.connectWorkbenchEvents({
    onAuthorizationChanged: () => {
      setRequests([]);
      void load();
    },
  }), [api, load]);

  // Expiry has no SSE event → refresh at the earliest visible expires_at.
  useEffect(() => {
    const now = Date.now();
    let earliest = Infinity;
    for (const request of requests) {
      const expiresAt = request.expires_at ? Date.parse(request.expires_at) : NaN;
      if (!Number.isNaN(expiresAt) && expiresAt > now) earliest = Math.min(earliest, expiresAt);
    }
    if (earliest === Infinity) return;
    const id = window.setTimeout(() => void load(), Math.min(earliest - now + 250, 2_000_000_000));
    return () => window.clearTimeout(id);
  }, [requests, load]);

  return { requests, refresh: load };
}
