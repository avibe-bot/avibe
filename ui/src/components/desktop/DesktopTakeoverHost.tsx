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
  formatRefusalOutcomeMessage,
  isPreStopFailedRestored,
  isTakeoverUnsupportedPlatform,
  notifyDesktopTakeoverStatusChanged,
  OPEN_DESKTOP_TAKEOVER_EVENT,
  unrecoveredFallbackTranslationKey,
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
  const tRef = useRef(t);
  const showToastRef = useRef(showToast);

  useEffect(() => {
    tRef.current = t;
    showToastRef.current = showToast;
  }, [t, showToast]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Depend only on `remote` (not `t` or `showToast`) so switching UI language
  // never re-runs the initial offer check or re-opens a declined dialog.
  useEffect(() => {
    if (remote || !isDesktopShell()) return;
    const actions = desktopMigrationActions();
    if (!actions) return;

    let active = true;
    void actions.status().then((status) => {
      if (!active || !mountedRef.current) return;
      if (isTakeoverUnsupportedPlatform(status)) return;

      const translate = tRef.current;
      if (status.last_outcome && !outcomeConsumedRef.current) {
        if (status.last_outcome.code === 'succeeded') {
          outcomeConsumedRef.current = true;
          showToastRef.current(translate('desktopTakeover.toast.finished'), 'success');
          void actions.ackOutcome(status.last_outcome_id).catch(() => {});
          notifyDesktopTakeoverStatusChanged();
          return;
        }
        if (status.last_outcome.code === 'failed_restored') {
          outcomeConsumedRef.current = true;
          const message = isPreStopFailedRestored(status.last_outcome)
            ? translate('desktopTakeover.dialog.refused.generic')
            : translate('desktopTakeover.dialog.failedRestored');
          setMode({ kind: 'failed', message });
          void actions.ackOutcome(status.last_outcome_id).catch(() => {});
          return;
        }
        if (status.last_outcome.code === 'refused_target_changed') {
          outcomeConsumedRef.current = true;
          setMode({ kind: 'refused', message: formatRefusalOutcomeMessage(translate, status.last_outcome) });
          void actions.ackOutcome(status.last_outcome_id).catch(() => {});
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
  }, [remote]);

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
      const translate = tRef.current;
      if (outcome.code === 'succeeded') {
        setMode(null);
        showToastRef.current(translate('desktopTakeover.toast.finished'), 'success');
        void actions.ackOutcome().catch(() => {});
        notifyDesktopTakeoverStatusChanged();
        return;
      }
      if (outcome.code === 'failed_restored') {
        const message = isPreStopFailedRestored(outcome)
          ? translate('desktopTakeover.dialog.refused.generic')
          : translate('desktopTakeover.dialog.failedRestored');
        setMode({ kind: 'failed', message });
        notifyDesktopTakeoverStatusChanged();
        return;
      }
      if (outcome.code === 'failed_restore_incomplete') {
        // Leave `checking` even if bootstrap navigation failed or did not replace
        // this page, showing the honest unrecovered guidance with a Close exit.
        setMode({ kind: 'failed', message: translate(unrecoveredFallbackTranslationKey(outcome)) });
        notifyDesktopTakeoverStatusChanged();
        return;
      }
      setMode({ kind: 'refused', message: formatRefusalOutcomeMessage(translate, outcome) });
      notifyDesktopTakeoverStatusChanged();
    }).catch(() => {
      if (!mountedRef.current) return;
      setMode({ kind: 'refused', message: tRef.current('desktopTakeover.dialog.refused.generic') });
      notifyDesktopTakeoverStatusChanged();
    }).finally(() => {
      busyRef.current = false;
    });
  }, []);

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
