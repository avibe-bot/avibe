// Back from avibe.bot, when more came of it than a new address of one's own (ui/design:
// settings/devices/claimed-*). The browser proved the computer, so nobody was asked again: this says
// what the terminal asks before it goes on. A view: props only.
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';
import { KeptTail } from '../ui/kept-tail';
import type { ClaimDone } from './types';

export function ClaimDoneDialog({ done, onClose }: { done: ClaimDone; onClose?: () => void }) {
  const { t } = useTranslation();
  const lines = [
    done.replaces && t(done.replacesPerhaps ? 'devices.claim.done.replacesPerhaps' : 'devices.claim.done.replaces', { computer: done.replaces }),
    done.shared ? t('devices.claim.done.shared') : t('devices.claim.done.alone'),
    done.organization && t('devices.claim.done.organization', { organization: done.organization }),
  ].filter((line): line is string => Boolean(line));
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose?.(); }}>
      <DialogContent className="max-w-md" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle className="text-balance">{t('devices.claim.done.title')}</DialogTitle>
          <DialogDescription className="[overflow-wrap:anywhere]">
            <KeptTail text={t('devices.claim.done.body', { host: done.host, email: done.email })} />
          </DialogDescription>
        </DialogHeader>
        <ul className="list-disc space-y-2 pl-5 text-sm leading-relaxed text-foreground marker:text-muted">
          {lines.map((line) => <li key={line} className="[overflow-wrap:anywhere]"><KeptTail text={line} /></li>)}
        </ul>
        <DialogFooter>
          <Button variant="default" onClick={onClose}>{t('common.done')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
