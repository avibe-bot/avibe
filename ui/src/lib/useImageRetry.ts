import * as React from 'react';

import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';

// Backoff after thumb + original both fail (e.g. macOS "Allow?" or waking disk).
// Three timed tries, then stop; returning to view/focus retries once at once.
const RETRY_DELAYS_MS = [5_000, 15_000, 45_000] as const;
const RETURN_RETRY_COOLDOWN_MS = 1_000;

type RetryState = { src: string; attempt: number; autoRetries: number; fallback: boolean; failed: boolean };
const idleRetry = (src: string): RetryState => ({ src, attempt: 0, autoRetries: 0, fallback: false, failed: false });

export function useImageRetry(src: string | null, thumbSrc?: string) {
  const routeActive = useRouteSurfaceActive();
  const keySrc = src ?? '';
  const hasThumb = Boolean(src && thumbSrc && thumbSrc !== src);
  const [state, setState] = React.useState<RetryState>(() => idleRetry(keySrc));
  const lastReturnRef = React.useRef<{ src: string; at: number } | null>(null);
  if (state.src !== keySrc) {
    setState(idleRetry(keySrc));
  }
  const cur = state.src === keySrc ? state : idleRetry(keySrc);

  React.useEffect(() => {
    lastReturnRef.current = null;
  }, [keySrc]);

  React.useEffect(() => {
    if (!src || !cur.failed || !routeActive) return;
    const retry = (auto: boolean) => setState((p) => (
      p.src === src && p.failed
        ? { src, attempt: p.attempt + 1, autoRetries: p.autoRetries + (auto ? 1 : 0), fallback: false, failed: false }
        : p
    ));
    const delay = RETRY_DELAYS_MS[cur.autoRetries];
    const timer = delay !== undefined ? window.setTimeout(() => retry(true), delay) : undefined;
    const onReturn = () => {
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      const last = lastReturnRef.current;
      if (last && last.src === src && now - last.at < RETURN_RETRY_COOLDOWN_MS) return;
      lastReturnRef.current = { src, at: now };
      retry(false);
    };
    document.addEventListener('visibilitychange', onReturn);
    window.addEventListener('focus', onReturn);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onReturn);
      window.removeEventListener('focus', onReturn);
    };
  }, [src, cur.failed, cur.autoRetries, routeActive]);

  const onError = React.useCallback(() => {
    if (!src) return;
    setState((p) => {
      const s = p.src === src ? p : idleRetry(src);
      return hasThumb && !s.fallback ? { ...s, fallback: true } : s.failed ? s : { ...s, failed: true };
    });
  }, [src, hasThumb]);

  const onLoad = React.useCallback(() => {
    if (!src) return;
    setState((p) => (p.src === src && p.failed ? { ...p, failed: false } : p));
  }, [src]);

  return { displaySrc: !src ? '' : cur.fallback || !hasThumb ? src : thumbSrc!, attempt: cur.attempt, onError, onLoad };
}
