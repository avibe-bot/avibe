import { Suspense, useCallback, useEffect, useState } from 'react';

import { ErrorBoundary } from './ui/error-boundary';
import { preloadableLazy } from '@/lib/preloadableLazy';
import { isNativeShell } from '@/lib/native';
import { isRealMobileSafari, isStandalonePwa } from '@/lib/platform';

const STORAGE_KEY = 'vibe-remote-a2hs';

const LazyInstallHintPopover = preloadableLazy(() =>
  import('./InstallHintPopover').then((module) => module.InstallHintPopover),
);

// Only real iOS Safari can "Add to Home Screen": IM in-app webviews and alt
// browsers (CriOS/FxiOS/etc.) don't expose Safari's share flow, so the nudge
// would give impossible steps to exactly the IM-launched users this app targets.
// isRealMobileSafari() (shared in lib/platform) encodes that filter.
function shouldShowHint(): boolean {
  if (typeof window === 'undefined' || !window.matchMedia) return false;
  if (isNativeShell()) return false;
  if (!window.matchMedia('(max-width: 767px)').matches) return false;
  if (!isRealMobileSafari()) return false;
  return !isStandalonePwa();
}

// Top-right nudge to install the app to the iOS Home Screen (standalone PWA),
// which removes Safari's chrome and the keyboard whitespace/accessory issues.
// The ✕ collapses it to a persistent gold dot (we keep nudging rather than
// dismissing for good); both the bar and the dot open a popover with the
// Share → Add to Home Screen steps. Mounted in both the brand header and the
// chat header (only one renders at a time) so chat-first / IM-launched users
// see it too. Self-gates to null off iOS Safari / when installed.
export const InstallHint: React.FC = () => {
  const [visible, setVisible] = useState(false);
  const [initialCollapsed, setInitialCollapsed] = useState(false);

  useEffect(() => {
    setVisible(shouldShowHint());
    try {
      setInitialCollapsed(window.localStorage.getItem(STORAGE_KEY) === 'dot');
    } catch {
      /* private mode / storage blocked — keep it expanded */
    }
  }, []);

  const handleCollapse = useCallback(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, 'dot');
    } catch {
      /* ignore */
    }
  }, []);

  if (!visible) return null;

  return (
    <ErrorBoundary
      variant="inline"
      onError={() => LazyInstallHintPopover.reset()}
      fallback={() => null}
    >
      <Suspense fallback={null}>
        <LazyInstallHintPopover
          initialCollapsed={initialCollapsed}
          onCollapse={handleCollapse}
        />
      </Suspense>
    </ErrorBoundary>
  );
};
