import { Suspense, useCallback, useEffect, useLayoutEffect, useRef } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { resolvePath, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import type { Navigator } from 'react-router-dom';

import { RouteSurfaceActivityBoundary } from '@/components/RouteSurfaceActivityBoundary';
import { ErrorBoundary } from '@/components/ui/error-boundary';
import { preloadableLazy } from '@/lib/preloadableLazy';
import {
  isSettingsEntryPath,
  locationPath,
  settingsOverlayStateForOrigin,
  useSettingsOverlayOrigin,
} from '@/lib/settingsOverlay';

export const LazySettingsOverlayDialog = preloadableLazy(() =>
  import('./SettingsOverlayDialog').then((module) => module.SettingsOverlayDialog),
);

type SettingsOverlayRouteSurfaceProps = {
  children: ReactNode;
  fallbackElement: ReactElement;
};

export const SettingsOverlayRouteSurface = ({
  children,
  fallbackElement,
}: SettingsOverlayRouteSurfaceProps) => {
  const location = useLocation();
  const navigate = useNavigate();
  const origin = useSettingsOverlayOrigin(location);
  const settingsSurfaceOpen = isSettingsEntryPath(location.pathname) && origin !== null;
  const lastFocusRef = useRef<HTMLElement | null>(null);
  const settingsSurfaceOpenRef = useRef(settingsSurfaceOpen);
  const locationRef = useRef(location);
  const settingsVisitRef = useRef(0);
  const focusFrameRef = useRef<number | null>(null);
  useLayoutEffect(() => {
    settingsSurfaceOpenRef.current = settingsSurfaceOpen;
    locationRef.current = location;
  }, [location, settingsSurfaceOpen]);
  useEffect(() => {
    const onFocusIn = (event: FocusEvent) => {
      if (event.target instanceof HTMLElement && !event.target.closest('[data-settings-overlay]')) {
        lastFocusRef.current = event.target;
      }
    };
    document.addEventListener('focusin', onFocusIn);
    return () => document.removeEventListener('focusin', onFocusIn);
  }, []);
  useEffect(() => () => {
    if (focusFrameRef.current !== null) window.cancelAnimationFrame(focusFrameRef.current);
  }, []);
  // The route this surface renders behind any overlay — the retained origin
  // while Settings is open, the foreground route otherwise.
  const backgroundLocation = settingsSurfaceOpen ? origin.location : location;
  // A retained route replacing itself while Settings is open — a command route
  // like /apps/show/:id opening its window and handing back to the canvas —
  // moves the origin this surface returns to. The rewrite has to reach the
  // recorded history index as well as the recorded location, because that index
  // names the entry the origin was READ from and that entry still holds what
  // was there before. Left in place it outranks the rewrite: the exit prefers
  // its history pop, lands on the old entry, and re-runs the command the user
  // has already moved on from. Dropped, the exit replaces forward onto where
  // the origin now is, which is the only thing the rewrite ever claimed.
  //
  // Unconditional, including a rewrite that only carries new state. An origin
  // that has been rewritten is not that entry any more in either case, and one
  // rule for both is what makes this surface's answer the same one a browser
  // with a real history stack gives.
  const replaceBackground = useCallback<Navigator['replace']>((to, state) => {
    if (!origin) return;
    const path = resolvePath(to, origin.location.pathname);
    const nextOrigin = {
      ...origin,
      historyIndex: null,
      location: {
        ...origin.location,
        ...path,
        state,
      },
    };
    navigate(locationPath(location), {
      replace: true,
      state: settingsOverlayStateForOrigin(nextOrigin, location.state),
    });
  }, [location, navigate, origin]);

  return (
    <>
      <div
        className={settingsSurfaceOpen ? 'hidden' : 'contents'}
        aria-hidden={settingsSurfaceOpen || undefined}
        inert={settingsSurfaceOpen || undefined}
      >
        <RouteSurfaceActivityBoundary
          active={!settingsSurfaceOpen}
          inactiveReplace={replaceBackground}
        >
          <Routes location={backgroundLocation}>
            {children}
            <Route path="*" element={fallbackElement} />
          </Routes>
        </RouteSurfaceActivityBoundary>
      </div>
      {settingsSurfaceOpen ? (
        <ErrorBoundary variant="page" onError={() => LazySettingsOverlayDialog.reset()}>
          <Suspense fallback={null}>
            <LazySettingsOverlayDialog
              origin={origin}
              lastFocusRef={lastFocusRef}
              settingsSurfaceOpenRef={settingsSurfaceOpenRef}
              locationRef={locationRef}
              settingsVisitRef={settingsVisitRef}
              focusFrameRef={focusFrameRef}
              fallbackElement={fallbackElement}
            >
              {children}
            </LazySettingsOverlayDialog>
          </Suspense>
        </ErrorBoundary>
      ) : null}
    </>
  );
};
