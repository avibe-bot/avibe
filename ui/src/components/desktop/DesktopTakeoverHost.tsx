// Shell-wide coordinator for the CLI-to-Desktop Runtime take-over offer,
// completion toast, and restored-failure dialog (ui/design: desktop/takeover/*).
// Active only inside the local Desktop shell Workbench; remote instances,
// browsers, older shells, and unsupported platforms (Windows) are strict no-ops.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useToast } from '../../context/ToastContext';
import { desktopMigrationActions, isDesktopShell } from '../../lib/desktopShell';
import {
  isTakeoverUnsupportedPlatform,
  notifyDesktopTakeoverStatusChanged,
  OPEN_DESKTOP_TAKEOVER_EVENT,
  refusalOutcomeTranslationKey,
} from '../../lib/desktopTakeover';
import { DesktopTakeoverDialog, type DesktopTakeoverDialogMode } from './DesktopTakeoverDialog';

export function DesktopTakeoverHost() {
  const { t } = useTranslation();
  const { remote } = useInstanceAuthorization();
  const { showToast } = useToast();

  const [mode, setMode] = useState<DesktopTakeoverDialogMode | null>(null);
  const mountedRef = useRef(true);
  const outcomeConsumedRef = useRef(false);
  const busyRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (remote || !isDesktopShell()) return;
    const actions = desktopMigrationActions();
    if (!actions) return;

    let active = true;
    void actions.status().then((status) => {
      if (!active || !mountedRef.current) return;
      if (isTakeoverUnsupportedPlatform(status)) return;

      if (status.last_outcome && !outcomeConsumedRef.current) {
        if (status.last_outcome.code === 'succeeded') {
          outcomeConsumedRef.current = true;
          showToast(t('desktopTakeover.toast.finished'), 'success');
          void actions.ackOutcome().catch(() => {});
          notifyDesktopTakeoverStatusChanged();
          return;
        }
        if (status.last_outcome.code === 'failed_restored') {
          outcomeConsumedRef.current = true;
          setMode({ kind: 'failed', message: t('desktopTakeover.dialog.failedRestored') });
          void actions.ackOutcome().catch(() => {});
          return;
        }
        if (status.last_outcome.code === 'refused_target_changed') {
          outcomeConsumedRef.current = true;
          setMode({ kind: 'refused', message: t(refusalOutcomeTranslationKey(status.last_outcome)) });
          void actions.ackOutcome().catch(() => {});
          return;
        }
      }

      if (status.eligible && status.should_prompt && !status.in_progress && !status.refusal_code) {
        setMode((current) => current ?? { kind: 'ask' });
      }
    }).catch(() => {
      // Unknown commands or non-loopback rejections degrade silently.
    });

    return () => {
      active = false;
    };
  }, [remote, showToast, t]);

  useEffect(() => {
    if (remote || !isDesktopShell()) return;
    const onOpen = () => {
      setMode((current) => (current?.kind === 'checking' ? current : { kind: 'ask' }));
    };
    window.addEventListener(OPEN_DESKTOP_TAKEOVER_EVENT, onOpen);
    return () => {
      window.removeEventListener(OPEN_DESKTOP_TAKEOVER_EVENT, onOpen);
    };
  }, [remote]);

  const handleDecline = useCallback(() => {
    if (busyRef.current) return;
    const actions = desktopMigrationActions();
    setMode(null);
    if (!actions) return;
    void actions.dismiss()
      .catch(() => {})
      .finally(() => {
        notifyDesktopTakeoverStatusChanged();
      });
  }, []);

  const handleClose = useCallback(() => {
    if (busyRef.current) return;
    setMode((current) => (current?.kind === 'checking' ? current : null));
    notifyDesktopTakeoverStatusChanged();
  }, []);

  const handleAccept = useCallback(() => {
    if (busyRef.current) return;
    const actions = desktopMigrationActions();
    if (!actions) return;

    busyRef.current = true;
    setMode({ kind: 'checking' });

    void actions.start().then((outcome) => {
      if (!mountedRef.current) return;
      if (outcome.code === 'succeeded') {
        setMode(null);
        showToast(t('desktopTakeover.toast.finished'), 'success');
        void actions.ackOutcome().catch(() => {});
        notifyDesktopTakeoverStatusChanged();
        return;
      }
      if (outcome.code === 'failed_restored') {
        setMode({ kind: 'failed', message: t('desktopTakeover.dialog.failedRestored') });
        void actions.ackOutcome().catch(() => {});
        notifyDesktopTakeoverStatusChanged();
        return;
      }
      if (outcome.code === 'failed_restore_incomplete') {
        // The shell navigates the window to the bootstrap unrecovered card.
        return;
      }
      setMode({ kind: 'refused', message: t(refusalOutcomeTranslationKey(outcome)) });
      void actions.ackOutcome().catch(() => {});
      notifyDesktopTakeoverStatusChanged();
    }).catch(() => {
      if (!mountedRef.current) return;
      setMode({ kind: 'refused', message: t('desktopTakeover.dialog.refused.generic') });
      notifyDesktopTakeoverStatusChanged();
    }).finally(() => {
      busyRef.current = false;
    });
  }, [showToast, t]);

  if (!mode) return null;

  return (
    <DesktopTakeoverDialog
      open
      mode={mode}
      onAccept={handleAccept}
      onDecline={handleDecline}
      onClose={handleClose}
    />
  );
}
