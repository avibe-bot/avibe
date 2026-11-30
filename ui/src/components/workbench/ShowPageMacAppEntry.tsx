import { useState } from 'react';
import { Check, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useMacShowApp } from '../../lib/macShowApp';
import { Button } from '../ui/button';

/** The macOS branch of the existing share panel, independent of the iOS guide. */
export function ShowPageMacAppEntry({ sessionId }: { sessionId: string }) {
  const { t } = useTranslation();
  const app = useMacShowApp();
  const [busy, setBusy] = useState(false);
  const [installed, setInstalled] = useState(false);
  const [failed, setFailed] = useState(false);

  async function install() {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      await app.install(sessionId, installed);
      setInstalled(true);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  const action = <Button type="button" variant="outline" size="sm"
        className={installed ? 'h-auto min-h-7 whitespace-normal px-2.5' : 'h-7 px-2.5'}
        disabled={busy} onClick={() => { void install(); }}>
        {busy ? <Loader2 aria-hidden className="mr-1.5 size-3.5 animate-spin" /> : null}
        {t(busy ? 'chat.showPage.macAppInstalling'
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
      {failed ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
        {t('chat.showPage.macAppInstallFailed')}
      </p> : null}
    </div>
  );
}
