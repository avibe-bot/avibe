// In-place sign-in recovery for a damaged binding (`GET /api/remote-access/rebind` reports
// `binding_state: "needs_reentry"` with `can_sign_in: true`). Starts a login claim, opens
// `user_url` in a new tab (or the system browser inside Avibe Desktop), follows an open attempt
// across reloads/revisits, and reports `bound` (with optional `health_reconnect`) or a refusal.
import { useCallback, useEffect, useRef, useState } from 'react';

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

  const mountedRef = useRef(true);
  const startingRef = useRef(false);
  const onBoundRef = useLatestRef(onBound);
  const openUrlRef = useLatestRef(openUrl);
  const localeRef = useLatestRef(locale);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  // Derive an open attempt rediscovered via `GET /api/remote-access/rebind` without synchronous
  // setState in effects. Once a claim settles locally, it is never re-adopted from stale overview.
  const adopted = enabled && claimId === null && phase === 'idle' && initialAttempt
    && !ENDED.has(initialAttempt.state) && !settledIds.includes(initialAttempt.claimId)
    ? initialAttempt
    : null;

  const activeClaimId = enabled ? (claimId ?? adopted?.claimId ?? null) : null;
  const effectivePhase: DamagedSignInView['phase'] = !enabled
    ? 'idle'
    : claimId !== null
      ? phase
      : adopted
        ? phaseFromState(adopted.state)
        : phase;
  const effectiveUserUrl = !enabled
    ? undefined
    : claimId !== null
      ? (userUrl ?? (initialAttempt?.claimId === claimId && (effectivePhase === 'waiting' || effectivePhase === 'retrying') ? initialAttempt.userUrl : undefined))
      : adopted && (effectivePhase === 'waiting' || effectivePhase === 'retrying')
        ? adopted.userUrl
        : undefined;
  const effectiveRefusal = enabled && effectivePhase === 'idle' ? refusal : undefined;

  const activeClaimIdRef = useLatestRef(activeClaimId);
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
      ));
      return true;
    }
    const nextPhase = phaseFromState(attempt.state);
    setClaimId(attempt.claimId);
    setPhase(nextPhase);
    setUserUrl(nextPhase === 'waiting' || nextPhase === 'retrying' ? attempt.userUrl : undefined);
    return false;
  }, [markSettled, onBoundRef]);

  // Follow the active attempt until it ends; re-check immediately when the person returns from avibe.bot.
  useEffect(() => {
    if (!enabled || !activeClaimId) return undefined;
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
        const next = await api.damagedSignInState(activeClaimId);
        if (!alive) return;
        done = applyAttempt(next);
      } catch (error) {
        if (!alive) return;
        if (error instanceof DevicesApiError) {
          markSettled(activeClaimId);
          setClaimId(null);
          setUserUrl(undefined);
          setPhase('idle');
          const seconds = typeof error.body.retry_after_seconds === 'number' ? error.body.retry_after_seconds : undefined;
          setRefusal(rebindRefusal(error.code, seconds));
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
  }, [activeClaimId, applyAttempt, enabled, markSettled]);

  const start = useCallback(async () => {
    if (!enabled || startingRef.current || effectivePhaseRef.current !== 'idle') return;
    startingRef.current = true;
    setPhase('starting');
    setRefusal(undefined);
    try {
      const started = await api.startDamagedSignIn(claimLocale(localeRef.current));
      if (!mountedRef.current) return;
      setClaimId(started.claimId);
      setUserUrl(started.userUrl);
      setPhase('waiting');
      openUrlRef.current(started.userUrl);
    } catch (error) {
      if (!mountedRef.current) return;
      if (error instanceof DevicesApiError && error.code === 'claim_in_progress' && typeof error.body.claim_id === 'string' && error.body.claim_id) {
        const existingId = error.body.claim_id;
        try {
          const existing = await api.damagedSignInState(existingId);
          if (!mountedRef.current) return;
          const ended = applyAttempt(existing);
          if (!ended && existing.userUrl) openUrlRef.current(existing.userUrl);
          return;
        } catch (readError) {
          if (!mountedRef.current) return;
          setPhase('idle');
          const seconds = readError instanceof DevicesApiError && typeof readError.body.retry_after_seconds === 'number'
            ? readError.body.retry_after_seconds
            : undefined;
          setRefusal(rebindRefusal(readError instanceof DevicesApiError ? readError.code : undefined, seconds));
          return;
        }
      }
      setPhase('idle');
      if (error instanceof DevicesApiError) {
        const seconds = typeof error.body.retry_after_seconds === 'number' ? error.body.retry_after_seconds : undefined;
        setRefusal(rebindRefusal(error.code, seconds));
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
    const id = activeClaimIdRef.current;
    const current = effectivePhaseRef.current;
    if (!id || (current !== 'waiting' && current !== 'retrying')) return;
    setClaimId(id);
    setPhase('cancelling');
    setUserUrl(undefined);
    try {
      await api.cancelDamagedSignIn(id);
    } catch {
      // Polling reads the real end state (including if binding already started).
    }
  }, [activeClaimIdRef, effectivePhaseRef]);

  return {
    view: {
      phase: effectivePhase,
      ...(effectiveUserUrl ? { userUrl: effectiveUserUrl } : {}),
      ...(effectiveRefusal ? { refusal: effectiveRefusal } : {}),
    },
    start,
    openAgain,
    cancel,
    setRefusal,
  };
}
