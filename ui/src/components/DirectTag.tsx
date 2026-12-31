import { useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';

import { pageVia, subscribePageVia } from '../lib/liveStreamVia';
import { isAndroidNativeShell, nativeDirectPathKind, nativeDirectPathReported, onNativeDirectPreference } from '../lib/native';
import { directTagKind } from '../lib/remoteAccessDirect';

const unknown = () => null;

// The App's path, as its latest status said (`direct` version 3); null in a browser.
const subscribeAppPath = (onChange: () => void) => onNativeDirectPreference(() => onChange());

// A small tag beside the instance name while this page runs through the instance's direct ingress,
// as the instance itself said of its live stream and of its latest request (the stream is a
// connection of its own, so one does not speak for the other), naming the App's kind of path:
// 「直连」 only for an IPv4 or IPv6 address, 「中继」 through the relay. A relayed path is never
// called direct. Android only connects to LAN addresses, so the same ingress evidence suffices
// when its bridge does not report a path. Other shells must keep the path current (`direct` v3).
// (ui/design: mobile-app/direct-tag).
export const DirectTag: React.FC = () => {
  const { t } = useTranslation();
  const via = useSyncExternalStore(subscribePageVia, pageVia, unknown);
  const appPath = useSyncExternalStore(subscribeAppPath, nativeDirectPathKind, unknown);
  const kind = directTagKind(via, appPath, nativeDirectPathReported(), isAndroidNativeShell());
  if (kind === 'direct') {
    return (
      <span className="shrink-0 whitespace-nowrap rounded-full border border-mint/30 bg-mint-soft px-1.5 text-2xs font-semibold text-mint-ink">
        {t('appShell.directTag')}
      </span>
    );
  }
  if (kind === 'relay') {
    return (
      <span className="shrink-0 whitespace-nowrap rounded-full border border-border bg-surface px-1.5 text-2xs font-semibold text-muted">
        {t('appShell.relayTag')}
      </span>
    );
  }
  return null;
};
