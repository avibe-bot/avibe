import { Suspense, lazy, useCallback, useContext, useEffect } from 'react';
import { Navigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Cpu } from 'lucide-react';
import clsx from 'clsx';

import { withCopy } from '@/i18n/surfaceCopy';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useStandaloneAppTab } from '@/context/StandaloneAppTabContext';
import { WindowManagerContext } from '@/context/WindowManagerContext';
import { isNativeAppWindow } from '@/lib/desktopShell';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { MobileAppHeader } from '@/components/apps/MobileAppHeader';
import { useModelHubCapability } from '@/components/settings/models/useModelHubCapability';
import { AppBodyLoading } from './AppBodyLoading';
import { requestNativeWindowClose } from './appLaunchProtocol';

// Loads SettingsModelsPage together with the lazy `settings` copy surface so
// opening Model Hub from the App Library, Dock, or `/apps/models` renders
// localized copy even when Settings has never been visited in this tab.
const SettingsModelsPage = lazy(() =>
  withCopy('settings', () => import('../components/settings/models/SettingsModelsPage'))
    .then((m) => ({ default: m.SettingsModelsPage })),
);

export const ModelHubApp: React.FC<{ windowed?: boolean; windowId?: string }> = ({
  windowed = false,
  windowId,
}) => {
  const { t } = useTranslation();
  const { capabilities, provisional } = useInstanceAuthorization();
  const modelHubEnabled = useModelHubCapability();
  const standalone = useStandaloneAppTab();
  const isDesktop = useIsDesktop();
  const nativeWindow = isNativeAppWindow();
  const wm = useContext(WindowManagerContext);
  const closeWindow = wm?.close;
  const minimizeWindow = wm?.minimize;

  const isWorkbenchWindow = windowed && !standalone;
  const mobileRoute = !windowed && !standalone && !isDesktop;
  const loading = provisional || modelHubEnabled === null;
  const allowed = !loading && capabilities.can_manage_instance && modelHubEnabled === true;

  useEffect(() => {
    if (loading || allowed) return;
    if (isWorkbenchWindow && windowId && closeWindow) {
      closeWindow(windowId);
    } else if (nativeWindow) {
      requestNativeWindowClose();
    }
  }, [allowed, closeWindow, isWorkbenchWindow, loading, nativeWindow, windowId]);

  const handleBeforeNavigate = useCallback(() => {
    if (isWorkbenchWindow && windowId && minimizeWindow) {
      minimizeWindow(windowId);
    }
  }, [isWorkbenchWindow, minimizeWindow, windowId]);

  if (loading) {
    return <AppBodyLoading />;
  }

  if (!allowed) {
    return isWorkbenchWindow || nativeWindow ? null : <Navigate to="/" replace />;
  }

  return (
    <div className="flex h-full min-h-0 w-full flex-col overflow-hidden bg-background">
      {mobileRoute && <MobileAppHeader title={t('apps.modelHub.label')} icon={Cpu} />}
      <div className={clsx('min-h-0 flex-1 overflow-y-auto', isWorkbenchWindow && 'model-hub-window-body')}>
        <div className="min-h-full w-full px-4 pb-[calc(1.25rem+env(safe-area-inset-bottom))] pt-5 md:px-7 md:pb-7 md:pt-6">
          <Suspense fallback={<AppBodyLoading />}>
            <SettingsModelsPage
              windowed={isWorkbenchWindow}
              onBeforeNavigate={isWorkbenchWindow ? handleBeforeNavigate : undefined}
            />
          </Suspense>
        </div>
      </div>
    </div>
  );
};
