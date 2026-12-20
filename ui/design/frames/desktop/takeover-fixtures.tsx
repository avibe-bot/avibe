// Thin fixture wrapper for `desktop/takeover/*` dialog frames, translating
// the refusal and restored-failure message props into the shipped dialog.
import { useTranslation } from 'react-i18next';

import { DesktopTakeoverDialog, type DesktopTakeoverDialogMode } from '@/components/desktop/DesktopTakeoverDialog';

export type TakeoverDialogFrameState = 'ask' | 'checking' | 'refused' | 'failed';

const noop = () => {};

export function ShippedTakeoverDialog({ state }: { state: TakeoverDialogFrameState }) {
  const { t } = useTranslation();
  const mode: DesktopTakeoverDialogMode =
    state === 'refused'
      ? { kind: 'refused', message: t('desktopTakeover.dialog.refused.databaseAhead') }
      : state === 'failed'
        ? { kind: 'failed', message: t('desktopTakeover.dialog.failedRestored') }
        : { kind: state };
  return <DesktopTakeoverDialog open mode={mode} onAccept={noop} onDecline={noop} onClose={noop} />;
}
