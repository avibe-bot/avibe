import clsx from 'clsx';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { APP_REGISTRY, type AppId } from '../../apps/registry';
import { MobileAppHeader } from './MobileAppHeader';

/** A built-in app that has no phone layout of its own, on its app route. On a phone the shell draws neither
 *  its brand bar nor its tab bar there, so the page holds the status bar clear, names the app and leads back.
 *  `phone` false: the body alone. The body keeps its place in the tree, so that a phone turned on its side or
 *  a window made narrow loses nothing in it. */
export function PhoneAppPage({ appId, phone = true, children }: { appId: AppId; phone?: boolean; children: ReactNode }) {
  const { t } = useTranslation();
  const { titleKey, icon, lockTheme } = APP_REGISTRY[appId];
  return (
    <div
      className={clsx('flex h-full min-h-0 w-full flex-col overflow-hidden bg-surface', phone && 'pb-[env(safe-area-inset-bottom)]')}
      data-theme={lockTheme}
    >
      {phone && <MobileAppHeader title={t(titleKey)} icon={icon} />}
      <div className="min-h-0 flex-1 overflow-hidden">{children}</div>
    </div>
  );
}
