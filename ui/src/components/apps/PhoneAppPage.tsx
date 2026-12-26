import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { APP_REGISTRY, type AppId } from '../../apps/registry';
import { MobileAppHeader } from './MobileAppHeader';

/** A built-in app that has no phone layout of its own, on a phone's app route: the shell draws neither its
 *  brand bar nor its tab bar there, so the page holds the status bar clear, names the app and leads back. */
export function PhoneAppPage({ appId, children }: { appId: AppId; children: ReactNode }) {
  const { t } = useTranslation();
  const { titleKey, icon } = APP_REGISTRY[appId];
  return (
    <div className="flex h-full min-h-0 w-full flex-col overflow-hidden bg-surface pb-[env(safe-area-inset-bottom)]">
      <MobileAppHeader title={t(titleKey)} icon={icon} />
      <div className="min-h-0 flex-1 overflow-hidden">{children}</div>
    </div>
  );
}
