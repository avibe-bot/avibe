import { useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronRight, Globe, Laptop, Plus, RefreshCw, UsersRound } from 'lucide-react';
import { Button } from '../components/ui/button';
import { Skeleton } from '../components/ui/skeleton';
import { LineGlyph, StatusDot } from '../components/SidebarStatusRow';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '../components/ui/dialog';
import { cn } from '../lib/utils';
import { InstanceVersion } from '../components/InstanceVersion';
import type { DesktopClientState, Instance } from './bridge';

export interface InstanceSwitcherViewProps {
  state: DesktopClientState;
  localInstanceId: string | null;
  busy: boolean;
  pendingId: string | null;
  failure: { instanceId: string; message: string } | null;
  onSelect: (id: string) => void;
  onLocal: () => void;
  onRetrySwitch?: () => void;
  returningLocal?: boolean;
  switchError?: string | null;
  onCancel: () => void;
  onRefresh: () => void;
  onConsent: (approve: boolean) => void;
  onSignOut: () => void;
  onAdd: () => void;
  consentError?: string | null;
  /** Proposal (ui/design: desktop/bind-in-instances/*): this computer's binding, under its own row.
   *  `dim` greys the row while the binding cannot be confirmed. */
  thisComputer?: { line: ReactNode; dim?: boolean } | null;
}

/** ui/design: desktop/instances/instances-*, switching-*, offline-*, consent-*; desktop/status-dots/*.
 * Native owns identity and recency. Keep catalog order; never infer identity from a URL or name. */
export function InstanceSwitcherView({ state, localInstanceId, busy, pendingId, failure,
  onSelect, onLocal, onRetrySwitch, returningLocal, switchError, onCancel, onRefresh, onConsent, onSignOut, onAdd, consentError, thisComputer }: InstanceSwitcherViewProps) {
  const { t } = useTranslation();
  const backButton = useRef<HTMLButtonElement>(null);
  const current = state.connection.committed;
  const currentRemote = current.kind === 'remote';
  // Native validates account, ID and origin; a raw catalog match cannot replace that proof.
  const currentItem = currentRemote ? state.current_instance ?? null : null;
  const unreachable = state.connection.status === 'remote_unreachable';
  const blocked = busy || !!pendingId;
  const progress = !state.consent ? state.instance_switch : null;
  const name = progress?.name ?? t('desktopAccount.switchInstanceFallback');
  const phaseText = progress ? t(`desktopAccount.switchPhase.${progress.phase}`, { name }) : null;
  const switchFailed = !!progress?.error_code;
  const retry = !!progress && (progress.slow || switchFailed) && progress.retryable;
  const recovery = !!progress && (progress.slow || switchFailed || progress.retrying);
  const switchMessage = switchFailed
    ? progress.error_code === 'instance_switch_timeout' || progress.error_code === 'instance_navigation_timeout'
      ? t('desktopAccount.switchTimedOut', { name })
      : t('desktopAccount.switchFailed', { name })
    : progress?.slow ? t('desktopAccount.switchSlow', { name }) : phaseText;
  const localItem = localInstanceId ? state.catalog.instances.find((item) => item.id === localInstanceId) : null;
  const others = state.catalog.instances.filter((item) => currentRemote ? item.id !== current.instance_id : item.id !== localInstanceId);
  // The current row's dot is the connection's, as the sidebar's bottom row shows it: connected,
  // unreachable, or switching. Every other row's dot is the catalog's (`catalogDot`).
  const currentDot = (opening = false): Dot => state.connection.status === 'switching' || opening ? { tone: 'connecting', label: t('desktopClient.connecting') }
    : unreachable ? { tone: 'stopped', label: t('desktopClient.disconnected') } : { tone: 'running', label: t('desktopClient.connected') };
  const catalogDot = (opening: boolean, available: boolean | undefined): Dot | null => opening ? { tone: 'connecting' }
    : available === false ? { tone: 'stopped' } : available ? { tone: 'running', label: t('desktopAccount.online') } : null;
  const detail = (item: Instance) => [!item.available && t('desktopAccount.offline'), item.relationship === 'shared' && (item.owner_email ? t('desktopAccount.sharedBy', { owner: item.owner_email }) : t('desktopAccount.shared')), item.host].filter(Boolean).join(' · ');
  // This computer always opens, so its row is never offline: listed among the others, a catalog
  // entry that reports it reachable draws the green dot, and anything else leaves the column empty.
  const localRow = (selected: boolean) => {
    const opening = pendingId === 'local';
    return <InstanceRow key="local" id="local" name={state.local.slug ?? t('desktopClient.thisDevice')}
      version={localItem?.version} detail={thisComputer && localItem?.host ? `${localItem.host} · ${t('desktopClient.thisDevice')}` : localItem?.host ?? (state.local.slug ? t('desktopClient.thisDevice') : '')} relationship="owner" selected={selected}
      opening={opening} dot={selected ? currentDot(opening) : catalogDot(opening, localItem?.available ? true : undefined)} disabled={blocked}
      error={failure?.instanceId === 'local' ? failure.message : null} onClick={selected && failure?.instanceId !== 'local' ? onCancel : onLocal} />;
  };
  const local = (selected: boolean) => thisComputer
    ? <div key="local" data-this-computer className={cn(thisComputer.dim && '[&_[data-instance-row]]:opacity-60')}>{localRow(selected)}{thisComputer.line}</div>
    : localRow(selected);
  // The current remote reads offline only when the connection says so; its catalog entry, if any, does not decide.
  const remoteRow = (item: Instance, selected = false) => {
    const opening = pendingId === item.id;
    const offline = selected ? unreachable : !item.available;
    return <InstanceRow key={item.id} id={item.id} name={selected ? current.name : item.name} version={item.version} detail={detail({ ...item, available: !offline })} relationship={item.relationship} selected={selected}
      offline={offline} opening={opening} announceOpening={!progress} dot={selected ? currentDot(opening) : catalogDot(opening, item.available)} disabled={blocked}
      error={failure?.instanceId === item.id ? failure.message : null} onClick={() => selected && failure?.instanceId !== item.id ? onCancel() : onSelect(item.id)} />;
  };
  return <div data-instance-switcher className="mx-auto w-full max-w-2xl pt-6">
    <div className="mb-6 flex items-center justify-between gap-4"><h1 className="text-2xl font-semibold tracking-tight">{t('desktopAccount.instancesTitle')}</h1>
      <Button variant="ghost" size="icon" aria-label={t('desktopAccount.refreshInstances')} disabled={blocked} onClick={onRefresh}><RefreshCw className={cn('size-4', state.catalog.status === 'loading' && 'animate-spin')} /></Button>
    </div>
    {progress && <div className="mb-5 text-sm" data-instance-switch-progress>
      {switchFailed ? <div role="alert">
        <p className="break-words font-medium text-destructive-ink [overflow-wrap:anywhere]">{switchMessage}</p>
        {switchError && <p className="mt-2 break-words text-muted [overflow-wrap:anywhere]">{switchError}</p>}
      </div> : <p role="status" className="break-words font-medium text-foreground [overflow-wrap:anywhere]">{switchMessage}</p>}
      {progress.slow && !switchFailed && <p className="mt-2 break-words text-muted [overflow-wrap:anywhere]">{phaseText}</p>}
      {recovery && <div className="mt-3 flex flex-wrap gap-2">
        {retry && <Button variant="outline" disabled={returningLocal} onClick={(event) => {
          if (event.currentTarget === document.activeElement) backButton.current?.focus();
          if (onRetrySwitch) onRetrySwitch();
          else onSelect(progress.instance_id);
        }}>{t('common.retry')}</Button>}
        <Button ref={backButton} variant="outline" disabled={returningLocal} onClick={onLocal}>{t('desktopAccount.backLocal')}</Button>
      </div>}
    </div>}
    {unreachable && !recovery && <div role="alert" className="mb-5 text-sm text-destructive-ink"><p className="break-words font-medium [overflow-wrap:anywhere]">{t('desktopAccount.unreachable', { name: current.name })}</p><p className="mt-2 text-muted">{t('desktopAccount.offlineInstructions')}</p><Button variant="outline" className="mt-3" disabled={pendingId === 'local'} onClick={onLocal}>{t('desktopAccount.backLocal')}</Button></div>}
    <div data-instance-list aria-busy={!!pendingId} className="relative space-y-6">
      <section aria-label={t('desktopAccount.currentlyUsing')}><h2 className="mb-2 text-sm font-medium text-muted">{t('desktopAccount.currentlyUsing')}</h2>
        <div className="overflow-hidden rounded-xl border border-mint/40 bg-surface">
          {!currentRemote ? local(true) : currentItem ? remoteRow(currentItem, true) : <InstanceRow id={current.instance_id} name={current.name} detail={current.canonical_origin} selected offline={unreachable} dot={currentDot()} disabled={blocked} onClick={onCancel} />}
        </div>
      </section>
      <section aria-label={t('desktopAccount.otherInstances')}><h2 className="mb-2 text-sm font-medium text-muted">{t('desktopAccount.otherInstances')}</h2>
        {state.catalog.status === 'loading' && !others.length && <div className="mb-3 space-y-3" aria-label={t('desktopAccount.loading')}><Skeleton className="h-20 w-full rounded-xl" /><Skeleton className="h-20 w-full rounded-xl" /></div>}
        {state.catalog.status === 'error' && <p role="alert" className="mb-3 text-sm text-destructive-ink">{t('desktopAccount.catalogError')}</p>}
        {(others.length > 0 || currentRemote) ? <div data-other-instances className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface">
          {others.map((item) => item.id === localInstanceId ? local(false) : remoteRow(item))}
          {currentRemote && !others.some((item) => item.id === localInstanceId) && local(false)}
        </div> : state.catalog.status !== 'loading' && state.catalog.status !== 'error' && <p className="rounded-xl border border-edge bg-surface p-4 text-sm text-muted">{t('desktopAccount.emptyBody')}</p>}
      </section>
      {pendingId && <div data-instance-mask aria-hidden="true" className="absolute inset-0 rounded-xl bg-background/40" />}
    </div>
    <div className="mt-6 space-y-3">
      <Button variant="ghost" disabled={blocked} className="h-auto w-full justify-start gap-3 rounded-xl border border-edge bg-surface p-4 [--press-scale:1]" onClick={onAdd}><Plus className="size-5 text-muted" /><span className="flex-1 text-left">{t('desktopAccount.addInstance')}</span><ChevronRight className="size-4 text-muted" /></Button>
    </div>
    <section aria-label={t('desktopAccount.accountTitle')} className="mt-6" data-instance-account>
      <h2 className="mb-2 text-sm font-medium text-muted">{t('desktopAccount.accountTitle')}</h2>
      <div className="rounded-xl border border-edge bg-surface p-4">
        <p className="text-xs text-muted">{t('desktopAccount.currentAccount')}</p>
        <p className="mt-2 break-words text-sm font-semibold [overflow-wrap:anywhere]">{state.account.identity?.email ?? state.account.email ?? t('desktopAccount.accountTitle')}</p>
        <Button variant="outline" disabled={blocked} className="mt-5 w-full [--press-scale:1]" onClick={onSignOut}>{t('desktopClient.signOut')}</Button>
      </div>
    </section>
    <Dialog open={!!state.consent} onOpenChange={(open) => { if (!open) { if (busy) onCancel(); else onConsent(false); } }}>
      {state.consent && <DialogContent closeLabel={t('common.close')} onEscapeKeyDown={(event) => { event.preventDefault(); event.stopPropagation(); if (busy) onCancel(); else onConsent(false); }}>
        <DialogHeader><DialogTitle>{t('desktopAccount.consentTitle', { name: state.consent.instance_name })}</DialogTitle><DialogDescription>{t('desktopAccount.consentBody', { name: state.consent.instance_name })}</DialogDescription></DialogHeader>
        <div className="break-words text-sm leading-6 text-muted [overflow-wrap:anywhere]"><p>{state.consent.host}</p><ConsentExtras scope={state.consent.scope} /></div>
        {consentError && <p role="alert" className="text-sm text-destructive-ink">{consentError}</p>}
        <DialogFooter><Button variant="outline" disabled={busy} onClick={() => onConsent(false)}>{t('desktopAccount.deny')}</Button><Button variant="brand" disabled={busy} onClick={() => onConsent(true)}>{t('desktopAccount.allow')}</Button></DialogFooter>
      </DialogContent>}
    </Dialog>
  </div>;
}

/** The run-status dot, the App's (`ui/src/mobile/InstanceList.tsx`): gold while connecting, grey
 * when offline, green when reachable; a row without that fact has none. Its label is what a screen
 * reader hears for it (none where the row's text already says it). */
type Dot = { tone: 'running' | 'stopped' | 'connecting'; label?: string };

/** The name's type, which the dot's column shares so both start on the same baseline. */
const NAME_TYPE = 'text-sm font-semibold';

function InstanceRow({ id, name, version, detail, relationship, selected = false, offline = false, opening = false, announceOpening = true, dot, disabled, error, onClick }: {
  id: string; name: string; version?: string | null; detail: string; relationship?: 'owner' | 'shared'; selected?: boolean; offline?: boolean; opening?: boolean; announceOpening?: boolean; dot: Dot | null; disabled: boolean; error?: string | null; onClick: () => void;
}) {
  const { t } = useTranslation();
  const icon = relationship === 'shared' ? <UsersRound className="size-5" /> : relationship === 'owner' ? <Laptop className="size-5" /> : <Globe className="size-5" />;
  const content = <><span data-instance-icon={relationship ?? 'unknown'} className={cn('grid size-10 shrink-0 place-items-center rounded-xl', selected && !offline ? 'bg-mint-soft text-mint-ink' : 'bg-field text-muted')}>{icon}</span>
    <span className="flex min-w-0 flex-1 items-start gap-2">
      {/* A fixed column centred on the name's first line, kept when empty so names align. */}
      <LineGlyph text={name} className={cn('w-2', NAME_TYPE)}>{dot && <StatusDot tone={dot.tone} label={dot.label} />}</LineGlyph>
      <span className="min-w-0 flex-1"><span className="flex flex-wrap items-baseline gap-x-2"><span className={cn('min-w-0 break-words [overflow-wrap:anywhere]', NAME_TYPE, offline && 'text-muted')}>{name}</span><InstanceVersion version={version} /></span><span className="mt-1 block break-words text-xs font-normal leading-5 text-muted [overflow-wrap:anywhere]">{detail}</span>
        {opening && announceOpening && <span role="status" className="mt-1 block text-xs text-gold-ink">{t('desktopAccount.opening')}</span>}
        {error && <span role="alert" className="mt-2 block break-words text-sm font-normal leading-6 text-destructive-ink [overflow-wrap:anywhere]">{error}</span>}
      </span>
    </span></>;
  const slot = opening ? <RefreshCw className="size-4 animate-spin text-gold-ink" /> : selected ? <span aria-label={t('desktopAccount.current')} className="flex items-center gap-1 text-xs text-mint-ink"><Check className="size-4" />{t('desktopAccount.current')}</span> : offline ? null : <ChevronRight className="size-4 text-muted" />;
  const retry = !!error && !offline && !opening;
  return <div data-instance-id={id} data-instance-row className={cn('relative flex items-center gap-3', offline && 'text-muted', opening && 'z-10 bg-surface')}>
    {retry ? <><div className="flex min-w-0 flex-1 items-center gap-3 py-4 pl-4">{content}</div><div data-instance-action className="shrink-0 pr-4"><Button variant="outline" size="sm" disabled={disabled} onClick={onClick}>{t('common.retry')}</Button></div></>
      : <Button variant="ghost" className="h-auto min-h-20 w-full justify-start gap-3 whitespace-normal rounded-none p-4 text-left disabled:opacity-100 [--press-scale:1]" onClick={onClick} disabled={disabled || offline}>
        {content}<span data-instance-action className="shrink-0">{slot}</span>
      </Button>}
  </div>;
}

// Do not conceal additional permissions returned by a remote instance.
function ConsentExtras({ scope }: { scope: string }) {
  const { t, i18n } = useTranslation();
  const extras = [...new Set(scope.split(/\s+/).filter((token) => token && token !== 'openid' && token !== 'email'))];
  const known = extras.includes('profile') ? [t('desktopAccount.consentScopes.profile')] : [];
  const unknown = extras.filter((token) => token !== 'profile');
  const list = (items: string[]) => new Intl.ListFormat(i18n.language, { type: 'conjunction' }).format(items);
  return <>{known.length > 0 && <p className="mt-2">{t('desktopAccount.consentAlsoReceives', { items: list(known) })}</p>}{unknown.length > 0 && <p className="mt-2">{t('desktopAccount.consentAlsoOther', { items: list(unknown) })}</p>}</>;
}
