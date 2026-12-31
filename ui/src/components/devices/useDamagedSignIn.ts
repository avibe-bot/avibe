// In-place sign-in recovery for a damaged binding (`GET /api/remote-access/rebind` reports
// `binding_state: "needs_reentry"` with `can_sign_in: true`). Starts a login claim, opens
// `user_url` in a new tab (or the system browser inside Avibe Desktop), follows an open attempt
// across reloads/revisits, and reports `bound` (with optional `health_reconnect`) or a refusal.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { hasDesktopClient } from '@/desktop/bridge';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { useLatestRef } from '@/lib/useLatestRef';
import { DevicesApiError, LostAnswer, devicesApi as api } from './api';
import { claimLocale } from './claimFlow';
import type { DamagedSignInView, RebindRefusal, SignInAttempt } from './types';
import { rebindRefusal } from './wire';

const POLL_MS = 1500;
const ENDED = new Set(['bound', 'declined', 'error']);

function phaseFromState(state: string): DamagedSignInView['phase'] {
  if (state === 'pending') return 'waiting';
  if (state === 'waiting') return 'retrying';
  if (state === 'accepting' || state === 'pairing') return 'finishing';
  if (state === 'cancelling') return 'cancelling';
  // An unknown non-terminal state stays open, never treated as finished.
  return 'waiting';
}

export type DamagedSignInController = {
  view: DamagedSignInView;
  start: () => Promise<void>;
  openAgain: () => void;
  cancel: () => Promise<void>;
  setRefusal: (refusal: RebindRefusal | undefined) => void;
};

export function useDamagedSignIn({
  enabled,
  initialAttempt,
  locale,
  onBound,
  openUrl = (url: string) => { openLinkInNewContext(url, 'noopener,noreferrer'); },
}: {
  enabled: boolean;
  initialAttempt: SignInAttempt | null;
  locale: string;
  onBound: (healthReconnect: boolean) => void;
  openUrl?: (url: string) => void;
}): DamagedSignInController {
  const [phase, setPhase] = useState<DamagedSignInView['phase']>('idle');
  const [claimId, setClaimId] = useState<string | null>(null);
  const [userUrl, setUserUrl] = useState<string | undefined>(undefined);
  const [refusal, setRefusal] = useState<RebindRefusal | undefined>(undefined);
  const [settledIds, setSettledIds] = useState<readonly string[]>([]);
  const [adoptedId, setAdoptedId] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const startingRef = useRef(false);
  const onBoundRef = useLatestRef(onBound);
  const openUrlRef = useLatestRef(openUrl);
  const localeRef = useLatestRef(locale);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  // Adopt an open attempt rediscovered via `GET /api/remote-access/rebind` directly into `claimId`
  // state so it keeps polling to its terminal result even if a later refresh sees healthy
  // credentials first and clears `initialAttempt` / `enabled`.
  const adoptable = enabled && claimId === null && phase === 'idle' && initialAttempt
    && !ENDED.has(initialAttempt.state) && !settledIds.includes(initialAttempt.claimId)
    ? initialAttempt
    : null;
  if (adoptable && adoptable.claimId !== adoptedId) {
    setAdoptedId(adoptable.claimId);
    setClaimId(adoptable.claimId);
    const nextPhase = phaseFromState(adoptable.state);
    setPhase(nextPhase);
    setUserUrl(nextPhase === 'waiting' || nextPhase === 'retrying' ? adoptable.userUrl : undefined);
    setRefusal(undefined);
  }

  const effectivePhase: DamagedSignInView['phase'] = claimId !== null ? phase : enabled ? phase : 'idle';
  const effectiveUserUrl = claimId !== null && (effectivePhase === 'waiting' || effectivePhase === 'retrying')
    ? (userUrl ?? (initialAttempt?.claimId === claimId ? initialAttempt.userUrl : undefined))
    : undefined;
  const effectiveRefusal = effectivePhase === 'idle' ? refusal : undefined;

  const claimIdRef = useLatestRef(claimId);
  const effectivePhaseRef = useLatestRef(effectivePhase);
  const effectiveUserUrlRef = useLatestRef(effectiveUserUrl);

  const markSettled = useCallback((id: string) => {
    setSettledIds((prev) => (prev.includes(id) ? prev : [...prev, id]));
  }, []);

  const applyAttempt = useCallback((attempt: SignInAttempt): boolean => {
    if (attempt.state === 'bound') {
      markSettled(attempt.claimId);
      setClaimId(null);
      setUserUrl(undefined);
      setPhase('idle');
      setRefusal(undefined);
      onBoundRef.current(attempt.healthReconnect === true);
      return true;
    }
    if (attempt.state === 'declined' || attempt.state === 'error') {
      markSettled(attempt.claimId);
      setClaimId(null);
      setUserUrl(undefined);
      setPhase('idle');
      setRefusal(rebindRefusal(
        attempt.code ?? (attempt.state === 'declined' ? 'declined' : undefined),
        attempt.retryAfterSeconds,
        { confirmingEmail: attempt.confirmingEmail },
      ));
      return true;
    }
    const nextPhase = phaseFromState(attempt.state);
    setClaimId(attempt.claimId);
    setPhase(nextPhase);
    setUserUrl(nextPhase === 'waiting' || nextPhase === 'retrying' ? attempt.userUrl : undefined);
    return false;
  }, [markSettled, onBoundRef]);

  // Follow any active claim until its terminal result, independently of `enabled`, so a concurrent
  // page refresh observing repaired credentials cannot drop `bound` / `health_reconnect`.
  useEffect(() => {
    if (!claimId) return undefined;
    let alive = true;
    let timer: number | undefined;
    let reading = false;
    const schedule = () => {
      if (!alive) return;
      timer = window.setTimeout(() => { void tick(); }, POLL_MS);
    };
    const tick = async () => {
      if (!alive || reading) return;
      reading = true;
      window.clearTimeout(timer);
      let done = false;
      try {
        const next = await api.damagedSignInState(claimId);
        if (!alive) return;
        done = applyAttempt(next);
      } catch (error) {
        if (!alive) return;
        if (error instanceof DevicesApiError) {
          markSettled(claimId);
          setClaimId(null);
          setUserUrl(undefined);
          setPhase('idle');
          const seconds = typeof error.body.retry_after_seconds === 'number' ? error.body.retry_after_seconds : undefined;
          const confirmingEmail = typeof error.body.confirming_account_email === 'string' ? error.body.confirming_account_email : undefined;
          setRefusal(rebindRefusal(error.code, seconds, { confirmingEmail }));
          done = true;
        }
        // LostAnswer says nothing about the attempt: keep polling.
      } finally {
        reading = false;
      }
      if (!done && alive) schedule();
    };
    schedule();
    const stopReactivated = onPageReactivated(() => { void tick(); });
    return () => {
      alive = false;
      window.clearTimeout(timer);
      stopReactivated();
    };
  }, [applyAttempt, claimId, markSettled]);

  const start = useCallback(async () => {
    if (!enabled || startingRef.current || effectivePhaseRef.current !== 'idle') return;
    startingRef.current = true;
    setPhase('starting');
    setRefusal(undefined);
    // In plain browsers, reserve a new tab synchronously while transient user activation is active
    // so a slow claim-start request is not blocked by popup blockers. In Avibe Desktop, only
    // http(s) URLs hand off to the system browser, so Desktop opens the final `userUrl` directly.
    let reservedTab: Window | null = null;
    if (!hasDesktopClient()) {
      reservedTab = openLinkInNewContext('about:blank');
      if (reservedTab) {
        try { reservedTab.opener = null; } catch { /* ignore cross-origin or frozen window */ }
      }
    }
    const deliverUrl = (url: string) => {
      if (reservedTab && !reservedTab.closed) {
        const tab = reservedTab;
        reservedTab = null;
        try {
          tab.location.replace(url);
          return;
        } catch {
          try { tab.close(); } catch { /* ignore */ }
        }
      }
      openUrlRef.current(url);
    };
    const closeReserved = () => {
      if (reservedTab && !reservedTab.closed) {
        try { reservedTab.close(); } catch { /* ignore */ }
      }
      reservedTab = null;
    };
    try {
      const started = await api.startDamagedSignIn(claimLocale(localeRef.current));
      if (!mountedRef.current) {
        closeReserved();
        return;
      }
      setClaimId(started.claimId);
      setUserUrl(started.userUrl);
      setPhase('waiting');
      deliverUrl(started.userUrl);
    } catch (error) {
      if (!mountedRef.current) {
        closeReserved();
        return;
      }
      if (error instanceof DevicesApiError && error.code === 'claim_in_progress' && typeof error.body.claim_id === 'string' && error.body.claim_id) {
        const existingId = error.body.claim_id;
        try {
          const existing = await api.damagedSignInState(existingId);
          if (!mountedRef.current) {
            closeReserved();
            return;
          }
          const ended = applyAttempt(existing);
          if (!ended && existing.userUrl) deliverUrl(existing.userUrl);
          else closeReserved();
          return;
        } catch (readError) {
          closeReserved();
          if (!mountedRef.current) return;
          setPhase('idle');
          const seconds = readError instanceof DevicesApiError && typeof readError.body.retry_after_seconds === 'number'
            ? readError.body.retry_after_seconds
            : undefined;
          const confirmingEmail = readError instanceof DevicesApiError && typeof readError.body.confirming_account_email === 'string'
            ? readError.body.confirming_account_email
            : undefined;
          setRefusal(rebindRefusal(readError instanceof DevicesApiError ? readError.code : undefined, seconds, { confirmingEmail }));
          return;
        }
      }
      closeReserved();
      setPhase('idle');
      if (error instanceof DevicesApiError) {
        const seconds = typeof error.body.retry_after_seconds === 'number' ? error.body.retry_after_seconds : undefined;
        const confirmingEmail = typeof error.body.confirming_account_email === 'string' ? error.body.confirming_account_email : undefined;
        setRefusal(rebindRefusal(error.code, seconds, { confirmingEmail }));
      } else {
        setRefusal(rebindRefusal(error instanceof LostAnswer ? 'no_answer' : undefined));
      }
    } finally {
      startingRef.current = false;
    }
  }, [applyAttempt, effectivePhaseRef, enabled, localeRef, openUrlRef]);

  const openAgain = useCallback(() => {
    const url = effectiveUserUrlRef.current;
    if (url) openUrlRef.current(url);
  }, [effectiveUserUrlRef, openUrlRef]);

  const cancel = useCallback(async () => {
    const id = claimIdRef.current;
    const current = effectivePhaseRef.current;
    if (!id || (current !== 'waiting' && current !== 'retrying')) return;
    setPhase('cancelling');
    setUserUrl(undefined);
    try {
      await api.cancelDamagedSignIn(id);
    } catch {
      // Polling reads the real end state (including if binding already started).
    }
  }, [claimIdRef, effectivePhaseRef]);

  // Memoize `view` so callers (notably `DevicesPage`'s `reach` useMemo) keep referential stability
  // across unrelated renders when no sign-in state changed.
  const view = useMemo<DamagedSignInView>(() => ({
    phase: effectivePhase,
    ...(effectiveUserUrl ? { userUrl: effectiveUserUrl } : {}),
    ...(effectiveRefusal ? { refusal: effectiveRefusal } : {}),
  }), [effectivePhase, effectiveRefusal, effectiveUserUrl]);

  return {
    view,
    start,
    openAgain,
    cancel,
    setRefusal,
  };
}
