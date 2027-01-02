// Changing this Avibe's domain (ui/design: settings/devices-rename/*), opened from 「连接方式」.
// The old name stops working at once and is kept for this account until the day avibe.bot gives;
// afterwards it may lead to someone else. A view: props only.
import { useState } from 'react';
import { LoaderCircle, RotateCcw } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '../ui/dialog';
import { DomainField } from '../DomainField';
import { validDomainName } from '../domainName';
import { KeptTail } from '../ui/kept-tail';
import { longDay } from './format';
import { prefixOf } from './rules';
import { renameRefusalText } from './texts';
import type { AddressState, RenameStep, RetiredName } from './types';

export type RenameActions = {
  onRenameNameChange?: (name: string) => void;
  onRenameContinue?: () => void;
  onRenameConfirm?: () => void;
  /** Close without changing anything (or leave the done dialog afterwards). */
  onRenameClose?: () => void;
};

const RETRYABLE = new Set(['unavailable', 'confirmation_expired', 'operation_in_progress', 'address_changed', 'unknown']);

function Consequences({ host, address, onHostComputer }: { host: string; address: AddressState; onHostComputer: boolean }) {
  const { t, i18n } = useTranslation();
  const date = address.releaseAtIfChangedNow ? longDay(address.releaseAtIfChangedNow, i18n.language) : null;
  const kept = date
    ? t('devices.rename.keptUntil', { host, date })
    : t('devices.rename.keptPlain', { host });
  const items = [
    t(onHostComputer ? 'devices.rename.signedOutLocal' : 'devices.rename.signedOut'),
    t('devices.rename.links'),
    address.healthConnected ? t('devices.rename.health') : null,
    kept,
  ].filter((each): each is string => each !== null);
  return (
    <div className="rounded-lg bg-field px-4 py-3">
      <div className="text-[12px] font-semibold text-foreground">{t('devices.rename.after')}</div>
      <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-[12px] leading-relaxed text-muted">
        {items.map((item) => <li key={item}><KeptTail text={item} /></li>)}
      </ul>
    </div>
  );
}

/** Shown once the rename is done: the new address in the title, and at most one secondary line on
 *  the old name (hidden if its release day has already passed). */
function DoneDialog({ title, oldHost, retired, now, onClose }: {
  title: string; oldHost: string; retired: RetiredName | null; now: number; onClose?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const releaseMs = retired?.releaseAt ? Date.parse(retired.releaseAt) : NaN;
  const keptText = Number.isFinite(releaseMs)
    ? releaseMs <= now
      ? null
      : t('devices.rename.doneKeptUntil', { host: oldHost, date: longDay(retired!.releaseAt!, i18n.language) })
    : t('devices.rename.doneKeptPlain', { host: oldHost });
  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose?.(); }}>
      <DialogContent className="max-w-lg content-start" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle className="text-balance">{title}</DialogTitle>
          {keptText && <DialogDescription><KeptTail text={keptText} /></DialogDescription>}
        </DialogHeader>
        <DialogFooter>
          <Button variant="default" onClick={onClose}>{t('common.done')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function RenameDialogs({ host, rename, address, onHostComputer = false, now, rebindOffered = true, actions }: {
  /** The domain now. */
  host: string;
  rename: RenameStep;
  address: AddressState;
  /** Opened directly on loopback on the computer running Avibe (`readerPrincipal === 'local'`). */
  onHostComputer?: boolean;
  /** Current clock epoch ms (for comparing `releaseAt`). Defaults to `Date.now()`. */
  now?: number;
  /** This instance has binding again: a refusal may point there. */
  rebindOffered?: boolean;
  actions: RenameActions;
}) {
  const { t, i18n } = useTranslation();
  const [mountNow] = useState(() => Date.now());
  const clockMs = now ?? mountNow;
  const close = (open: boolean) => { if (!open) actions.onRenameClose?.(); };
  if (rename.step === 'done') {
    return (
      <DoneDialog
        title={t('devices.rename.doneTitle', { host: rename.hostname })}
        oldHost={rename.previous}
        retired={rename.retired}
        now={clockMs}
        onClose={actions.onRenameClose}
      />
    );
  }
  if (rename.step === 'pending') {
    return (
      <Dialog open onOpenChange={close}>
        <DialogContent className="max-w-md" closeLabel={t('common.close')}>
          <DialogHeader>
            <DialogTitle className="text-balance">{t('devices.rename.pendingTitle', { host: rename.hostname })}</DialogTitle>
            <DialogDescription>
              <KeptTail text={t(rename.isReturn ? 'devices.rename.pendingBodyReturn' : 'devices.rename.pendingBody')} />
            </DialogDescription>
          </DialogHeader>
          <div role="status" className="flex items-center gap-2 text-[12px] text-muted">
            <LoaderCircle className="size-4 motion-safe:animate-spin" />
            {t('devices.rename.pending')}
          </div>
        </DialogContent>
      </Dialog>
    );
  }
  if (rename.step === 'confirm') {
    const waiting = rename.countdown > 0;
    const date = rename.releaseAt ? longDay(rename.releaseAt, i18n.language) : null;
    const body = date
      ? t(onHostComputer ? 'devices.rename.confirmBodyLocal' : 'devices.rename.confirmBody', { host, date })
      : t(onHostComputer ? 'devices.rename.confirmBodyLocalPlain' : 'devices.rename.confirmBodyPlain', { host });
    return (
      <Dialog open onOpenChange={close}>
        <DialogContent className="max-w-md" closeLabel={t('common.close')}>
          <DialogHeader>
            <DialogTitle className="text-balance">{t('devices.rename.confirmTitle', { host: rename.hostname })}</DialogTitle>
            <DialogDescription><KeptTail text={body} /></DialogDescription>
          </DialogHeader>
          {rename.refusal && (
            <p role="alert" className="text-[12px] leading-relaxed text-destructive-ink">
              <KeptTail text={renameRefusalText(t, i18n.language, rename.refusal, rebindOffered, clockMs)} />
            </p>
          )}
          <DialogFooter>
            <Button variant="ghost" onClick={actions.onRenameClose}>{t('common.cancel')}</Button>
            <Button variant="destructive" disabled={waiting || rename.busy} onClick={actions.onRenameConfirm}>
              {waiting ? t('devices.rename.confirmCountdown', { seconds: rename.countdown }) : t('devices.rename.confirm')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );
  }
  const { refusal } = rename;
  // A refusal about the name or the Avibe itself stops here until the name changes; one about the
  // moment (avibe.bot out of reach, an expired confirmation) can simply be tried again.
  const blocking = Boolean(refusal) && !RETRYABLE.has(refusal!.code);
  const reclaiming = address.retired.some((each) => prefixOf(each.hostname) === rename.name);
  const reason = refusal ? renameRefusalText(t, i18n.language, refusal, rebindOffered, clockMs) : null;
  return (
    <Dialog open onOpenChange={close}>
      <DialogContent className="max-w-xl content-start" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t('devices.rename.title')}</DialogTitle>
          <DialogDescription>{t('devices.rename.current', { host })}</DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-2">
          {/* The same field, and the same clean-up, as claiming this computer's domain. */}
          <DomainField
            name={rename.name}
            // A refusal (「已被占用」 among them) is said once, in its sentence below.
            check={rename.name && !validDomainName(rename.name, reclaiming) ? 'invalid' : null}
            readOnly={!actions.onRenameNameChange}
            onChange={actions.onRenameNameChange}
            label={t('devices.rename.newName')}
          />
          {reason && (
            <span role="alert" className="text-[11px] leading-relaxed text-destructive-ink">
              <KeptTail text={rename.earlier ? t('devices.rename.earlierFailed', { reason }) : reason} />
            </span>
          )}
          {reclaiming && !refusal && <span className="text-[11px] leading-relaxed text-mint-ink">{t('devices.rename.reclaiming')}</span>}
          {address.retired.length > 0 && (
            <div className="flex flex-col gap-1.5">
              <span className="text-[11px] text-muted">{t('devices.rename.takeBack')}</span>
              <div className="flex flex-wrap gap-2">
                {address.retired.map((each) => {
                  const name = prefixOf(each.hostname);
                  const picked = name === rename.name;
                  const releaseMs = each.releaseAt ? Date.parse(each.releaseAt) : NaN;
                  const future = Number.isFinite(releaseMs) && releaseMs > clockMs;
                  return (
                    <button
                      key={each.hostname}
                      type="button"
                      aria-pressed={picked}
                      onClick={() => actions.onRenameNameChange?.(name)}
                      className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-[12px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${picked ? 'border-mint bg-mint-soft text-mint-ink' : 'border-edge text-foreground'}`}
                    >
                      <RotateCcw className="size-3" />
                      <span className="font-mono">{name}</span>
                      {future && <span className="text-muted">{t('devices.rename.until', { date: longDay(each.releaseAt!, i18n.language) })}</span>}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
        {/* While refused, what renaming would do is folded away: nothing below can be acted on. */}
        {!blocking && <Consequences host={host} address={address} onHostComputer={onHostComputer} />}
        {/* DOM order puts Continue before Cancel for keyboard/screen-reader flow (field → 「改名后」 → 继续 → 取消)
            while keeping Cancel left of Continue on desktop and Continue above Cancel on phone. */}
        <DialogFooter className="flex-col sm:flex-row-reverse sm:justify-start">
          <Button variant="default" disabled={blocking || !validDomainName(rename.name, reclaiming) || rename.busy} onClick={actions.onRenameContinue}>
            {reclaiming ? t('devices.rename.takeBackAction') : t('common.continue')}
          </Button>
          <Button variant="ghost" onClick={actions.onRenameClose}>{t('common.cancel')}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
