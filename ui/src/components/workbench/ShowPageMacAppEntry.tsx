import { useCallback, useEffect, useRef, useState } from 'react';
import { Check, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useMacShowApp } from '../../lib/macShowApp';
import { Button } from '../ui/button';

/** The macOS branch of the existing share panel, independent of the iOS guide. */
export function ShowPageMacAppEntry({ sessionId, open }: { sessionId: string; open: boolean }) {
  const { t } = useTranslation();
  const app = useMacShowApp();
  const [busy, setBusy] = useState(false);
  const [installed, setInstalled] = useState<boolean | null>(null);
  const [failed, setFailed] = useState(false);
  const [readFailed, setReadFailed] = useState(false);
  const sequence = useRef(0);
  const operation = useRef(0);
  const status = app.status;
  const [previousOpen, setPreviousOpen] = useState(open);
  // Adjust on the existing visibility input before committing the reopened
  // panel; keep the closing frame and any user operation intact.
  if (previousOpen !== open) {
    setPreviousOpen(open);
    if (open) {
      setInstalled(null);
      setReadFailed(false);
    }
  }

  const refresh = useCallback(() => {
    const current = ++sequence.current;
    return status(sessionId).then((value) => {
      if (sequence.current === current) {
        setInstalled(value);
        setFailed(false);
      }
    }, () => {
      if (sequence.current === current) {
        setReadFailed(true);
        setFailed(false);
      }
    });
  }, [sessionId, status]);

  useEffect(() => {
    return () => { ++operation.current; };
  }, [sessionId]);

  useEffect(() => {
    if (open) {
      void refresh();
    }
    return () => { ++sequence.current; };
  }, [open, refresh]);

  async function install() {
    if (!open || busy || installed === null) return;
    const current = ++sequence.current;
    const action = ++operation.current;
    setBusy(true);
    setFailed(false);
    try {
      await app.install(sessionId, installed);
      if (sequence.current === current) setInstalled(true);
    } catch {
      if (sequence.current === current) setFailed(true);
    } finally {
      // Closing invalidates reads, but the user's operation still owns busy.
      if (operation.current === action) setBusy(false);
    }
  }

  const loading = installed === null && !readFailed;
  const action = <Button type="button" variant="outline" size="sm"
        className={installed ? 'h-auto min-h-7 whitespace-normal px-2.5' : 'h-7 px-2.5'}
        disabled={busy || loading} onClick={() => {
          if (readFailed) {
            setInstalled(null);
            setReadFailed(false);
            void refresh();
          } else {
            void install();
          }
        }}>
        {busy || loading ? <Loader2 aria-hidden className="mr-1.5 size-3.5 animate-spin" /> : null}
        {t(loading ? 'common.loading' : readFailed ? 'common.retry' : busy ? 'chat.showPage.macAppInstalling'
          : installed ? 'chat.showPage.macAppReveal' : 'chat.showPage.macAppInstall')}
      </Button>;

  return (
    <div className="space-y-2 pt-2">
      {installed ? <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-foreground">
          <Check className="size-3.5 shrink-0 text-cyan-ink" />
          {t('chat.showPage.macAppInstalled')}
        </span>
        {action}
      </div> : <>
        <p className="text-xs leading-relaxed text-muted">{t('chat.showPage.macAppBody')}</p>
        {action}
      </>}
      {failed && !loading ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
        {t('chat.showPage.macAppInstallFailed')}
      </p> : null}
      {readFailed ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
        {t('chat.showPage.loadError')}
      </p> : null}
    </div>
  );
}
