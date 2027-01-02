import { useEffect, useState, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { Building2, Check, Globe, Hand, Lock, Undo2, UserRound, TriangleAlert, ChevronDown } from 'lucide-react';
import logo from '@/assets/logo.png';
import { BrowserInstanceRow } from '@/components/BrowserInstanceRow';
import { BrowserKeyConfirmationActions } from '@/components/BrowserKeyConfirmationActions';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { browserRelease, encryptedFixture, fixtureOrigin } from '../../config';
import { needsReconnectHeading, type InstanceRow, type Offer, type PopupCommand, type Snapshot, type Tab } from '../../lib/popup-state';
import { popupLanguage, t } from './copy';
import './style.css';

const time = (seconds: number) => new Intl.DateTimeFormat(popupLanguage, { timeStyle: 'short' }).format(seconds * 1000);
const issueText = {
  'tab-changed': t('tabChanged'), 'request-ended': t('requestEnded'), 'action-failed': t('actionFailed'),
  'consent-lost': t('browserConsentLost'), 'extension-updated': t('browserExtensionUpdated'),
};

function Title({ children, sub }: { children: ReactNode; sub?: ReactNode }) {
  return <div><h1 className="text-base font-semibold leading-snug">{children}</h1>
    {sub && <p className="mt-1.5 text-xs leading-5 text-muted">{sub}</p>}
  </div>;
}

function Note({ children }: { children: ReactNode }) {
  return <div role="status" className="flex gap-2.5 rounded-lg border border-gold/40 bg-gold-soft px-3 py-2.5 text-xs leading-5">
    <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-gold-ink" /><span>{children}</span>
  </div>;
}

function TabRow({ tab }: { tab: Tab }) {
  return <div className="flex items-center gap-2.5 rounded-lg border border-edge bg-surface px-3 py-2">
    <Globe className="size-4 shrink-0 text-muted" />
    <div className="min-w-0 flex-1"><div className="truncate text-xs font-medium">{tab.title}</div>
      <div className="truncate font-mono text-2xs text-muted">{new URL(tab.url).origin}</div>
    </div>
  </div>;
}

function Requester({ offer, expiry }: { offer: Offer; expiry?: boolean }) {
  return <div className="flex flex-col gap-2.5">
    <div className="flex items-center gap-2 text-xs text-muted">
      <span className="font-medium text-foreground">{offer.instanceName}</span>
      <span className="min-w-0 break-all font-mono text-2xs">{offer.origin}</span>
    </div>
    {(offer.chatTitle || offer.agentName || expiry) && <div>
      {offer.chatTitle && <div className="text-sm font-semibold leading-snug">{offer.chatTitle}</div>}
      <div className="mt-0.5 flex flex-wrap gap-x-2 text-xs text-muted">
        {offer.agentName && <span>{offer.agentName}</span>}{expiry && <span>{t('validUntil', { time: time(offer.expiresAt) })}</span>}
      </div>
    </div>}
  </div>;
}

function Row({ row, toggle, action }: { row: InstanceRow; toggle?: { value: boolean; change: () => void }; action?: ReactNode }) {
  const personal = row.kind === 'personal';
  const Icon = personal ? UserRound : Building2;
  const status = {
    available: '', connected: t('connected'), unavailable: t('unavailable'), 'route-unavailable': t('unavailable'),
    waits: t('newDeviceWaits'), 'link-ended': t('linkEnded'), 'identity-failed': t('identityFailed'),
    'key-changed': t('instanceKeyChanged'),
  }[row.status];
  return (
    <BrowserInstanceRow
      name={row.name}
      kindLabel={personal ? t('personal') : t('organization')}
      origin={row.origin}
      icon={<Icon className="size-4" />}
      selection={toggle && <Checkbox checked={toggle.value} disabled={row.status === 'unavailable' || row.status === 'key-changed'} label={row.name} onCheckedChange={toggle.change} />}
      status={status && <>
        {row.status === 'connected' && <span className="size-1.5 rounded-full bg-mint" />}{status}
      </>}
      action={action}
    />
  );
}

function Popup() {
  const [state, setState] = useState<Snapshot>();
  const [excluded, setExcluded] = useState<Set<string>>(new Set());
  const [windowId, setWindowId] = useState<number>();
  const [busy, setBusy] = useState(false);
  const [disconnecting, setDisconnecting] = useState<{ instanceId: string; generation: string }>();
  const [keyReview, setKeyReview] = useState<string>();
  const [switching, setSwitching] = useState(false);
  const [connectionResult, setConnectionResult] = useState(false);
  const [actionFailure, setActionFailure] = useState(false);
  const [snapshotFailure, setSnapshotFailure] = useState(false);

  async function send(message: PopupCommand) {
    const result: unknown = await chrome.runtime.sendMessage(message);
    if (result == null || result === false) throw new Error('The popup action failed');
    return result;
  }

  useEffect(() => {
    let closed = false;
    let serial = 0;
    let normalId: number | undefined;
    async function update() {
      const tick = ++serial;
      try {
        normalId ??= (await chrome.windows.getLastFocused({ windowTypes: ['normal'] })).id;
        if (normalId === undefined) throw new Error('Missing browser window');
        const next = await send({ type: 'snapshot', windowId: normalId }) as Snapshot;
        if (!closed && serial === tick) { setWindowId(normalId); setState(next); setSnapshotFailure(false); }
      } catch { if (!closed && serial === tick) setSnapshotFailure(true); }
    }
    function changed(message: { type?: string }, sender: chrome.runtime.MessageSender) {
      if (sender.id === chrome.runtime.id && message.type === 'browser-changed') void update();
    }
    chrome.runtime.onMessage.addListener(changed);
    void update();
    return () => { closed = true; chrome.runtime.onMessage.removeListener(changed); };
  }, []);

  async function act(message: PopupCommand) {
    if (busy) return;
    setBusy(true);
    setActionFailure(false);
    try {
      await send(message);
      if (windowId !== undefined) {
        try {
          setState(await send({ type: 'snapshot', windowId }) as Snapshot);
          setSnapshotFailure(false);
        } catch { setSnapshotFailure(true); }
      }
    } catch { setActionFailure(true); }
    finally { setBusy(false); }
  }

  const rows = state?.instances ?? [];
  const selectable = (row: InstanceRow) => row.status !== 'unavailable' && row.status !== 'key-changed' && !excluded.has(row.id);
  const selected = rows.filter(selectable)
    .map(({ id, origin, pin }) => ({ id, origin, pin }));
  const live = state?.active;
  const staged = state?.staged;
  const offers = state?.offers ?? [];
  const canOffer = state?.tab !== undefined && windowId !== undefined;
  // The window changes by itself when a request arrives or a handover ends. "Hand over" must not come to lie under a click
  // that was meant for another button, so it waits until the window has stood still for a moment.
  const layout = state && JSON.stringify([state.ended?.active.holdId, live?.holdId, staged?.requestId, state.issue, canOffer, offers.map((offer) => offer.requestId)]);
  const [stood, setStood] = useState<string>();
  useEffect(() => {
    if (layout === undefined || layout === stood) return;
    const timer = setTimeout(() => setStood(layout), stood === undefined ? 0 : 700);
    return () => clearTimeout(timer);
  }, [layout, stood]);
  const moved = stood !== undefined && layout !== stood;
  const setup = state?.account && !state.confirmedSetup && rows.length > 0;
  const idle = !setup && !live && !staged && offers.length === 0 && !state?.ended;
  const reconnectHeading = needsReconnectHeading(state);
  const connected = rows.filter((row) => row.status === 'connected').length;
  // Connected as far as he can: the rest is a yes somewhere else.
  const waits = !connected && rows.some((row) => row.status === 'waits');
  const showResult = idle && connectionResult && !reconnectHeading && !waits;
  const failed = rows.filter((row) => row.status === 'identity-failed' || row.status === 'link-ended').length;
  const action = (row: InstanceRow) => {
    if (row.status === 'key-changed' && row.confirmation && keyReview !== row.confirmation) {
      return <Button size="compact" variant="outline" disabled={busy} onClick={() => setKeyReview(row.confirmation)}>{t('reviewInstanceKey')}</Button>;
    }
    if (row.status === 'connected' && row.disconnectGeneration) {
      const target = { instanceId: row.id, generation: row.disconnectGeneration };
      if (live?.instanceId === row.id && disconnecting?.instanceId === row.id) return null;
      return <Button size="compact" variant="ghost" disabled={busy} onClick={() => {
        if (live?.instanceId === row.id) setDisconnecting(target);
        else void act({ type: 'disconnect', ...target });
      }}>{t('disconnect')}</Button>;
    }
    if (row.status === 'available' || row.status === 'link-ended' || row.status === 'identity-failed' || row.status === 'route-unavailable') return <Button size="compact" variant="outline" disabled={busy}
      onClick={() => void act({ type: 'connect', confirmed: [{ id: row.id, origin: row.origin, pin: row.pin }] })}>
      {row.status === 'available' || row.status === 'link-ended' ? t('connect') : t('retry')}
    </Button>;
    return null;
  };

  return <div className="flex min-h-full w-full flex-col bg-background text-foreground">
    <header className="flex items-center gap-2.5 border-b border-border px-4 py-3">
      <img src={logo} alt="" className="size-6 rounded-md" /><span className="text-sm font-semibold">Avibe</span>
      {state?.account && <Popover><PopoverTrigger asChild>
        <Button size="compact" variant="ghost" className="ml-auto min-w-0 text-xs text-muted"><UserRound />
          <span className="truncate">{state.account.email}</span><ChevronDown />
        </Button>
      </PopoverTrigger><PopoverContent align="end" className="w-56 p-1.5">
        <Button size="sm" variant="ghost" className="w-full justify-start" onClick={() => setSwitching(true)}>{t('switchAccount')}</Button>
        <Button size="sm" variant="ghost" className="w-full justify-start" onClick={() => { setConnectionResult(false); void act({ type: 'sign-out' }); }}>{t('signOut')}</Button>
      </PopoverContent></Popover>}
    </header>
    <main className="flex flex-1 flex-col gap-4 px-4 py-4">
      {(actionFailure || snapshotFailure) && <Note>{t('actionFailed')}</Note>}
      {state?.issue && <Note>{issueText[state.issue]}</Note>}
      {!state?.account && <>
        <Title sub={t('intro')}>{t('title')}</Title>
        <ul className="flex flex-col gap-2 text-xs leading-5 text-muted">
          <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('scope')}</li>
          <li className="flex gap-2"><Lock className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('privacy')}</li>
        </ul>
        <Button variant="brand" disabled={!state || busy} onClick={() => void act({ type: 'sign-in' })}>
          {t('signIn')}
        </Button>
        <p className="text-2xs leading-4 text-muted">{t('accountNote')}</p>
      </>}
      {state?.account && switching && <>
        <Title sub={t('accountSwitchHelp')}>{t('switchAccount')}</Title>
        <div className="flex gap-2"><Button className="flex-1" disabled={busy} onClick={async () => {
          setConnectionResult(false);
          await act({ type: 'sign-out' });
          setSwitching(false);
          await act({ type: 'sign-in' });
        }}>{t('accountSwitchAction')}</Button><Button variant="ghost" onClick={() => setSwitching(false)}>{t('cancel')}</Button></div>
      </>}
      {state?.account && !switching && <>
        {setup && <Title sub={t('consent')}>{t('setup')}</Title>}
        {showResult && <Title>{t(failed ? 'connectionResultPartial' : 'connectionResult', { connected, failed })}</Title>}
        {reconnectHeading && <Title>{t('reconnectConfirmationTitle')}</Title>}
        {idle && !showResult && !reconnectHeading && <Title sub={connected ? t('requestWait') : waits ? undefined : t('noInstanceHelp')}>
          {connected ? t('noRequest') : t('noInstance')}
        </Title>}
        {state.ended && !live && <div className="flex flex-col items-center gap-2 text-center">
          <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
          <Title sub={`${t(`ended.${state.ended.reason}`)} ${state.ended.reason === 'group-emptied' ? '' : t('keptTabs')}`}>{t('takenBack')}</Title>
          <Button className="w-full" onClick={() => { void act({ type: 'done' }); window.close(); }}>{t('done')}</Button>
        </div>}
        {live && <>
          <div className="flex items-center gap-2"><Badge variant="success">{t('handedOver')}</Badge>
            <span className="text-xs text-muted">{t('since', { time: time(live.startedAt / 1000) })}</span></div>
          <Requester offer={live} />
          <div className="flex flex-col gap-1.5"><Label>{t('agentTabs')}</Label>
            {state.tabs.map((tab) => <TabRow tab={tab} key={tab.id} />)}
          </div>
          <p className="text-xs leading-5 text-muted">{t('lease')}</p>
          {state.paused && <Note>{t('handoverPaused')}</Note>}
          {state.waiting && <Note>{t('handoverWaiting')}</Note>}
          <Button variant="outline" onClick={() => void act({ type: 'take-back', holdId: live.holdId })}><Undo2 />{t('takeBack')}</Button>
          {disconnecting?.instanceId === live.instanceId && <><Note>{t('disconnectHelp')}</Note><div className="flex gap-2">
            <Button onClick={() => { setDisconnecting(undefined); void act({ type: 'disconnect', ...disconnecting }); }}>{t('disconnectTakeBack')}</Button>
            <Button variant="ghost" onClick={() => setDisconnecting(undefined)}>{t('cancel')}</Button>
          </div></>}
        </>}
        {staged && <>
          <Note>{t('handoverConfirming')}</Note>
          <Button variant="outline" onClick={() => void act({ type: 'take-back', holdId: staged.requestId })}><Undo2 />{t('takeBack')}</Button>
        </>}
        {offers.length > 0 && <>
          <Label>{live ? t('stillWaiting') : offers.length === 1 ? t('request') : t('requestCount', { count: offers.length })}</Label>
          {!live && state.tab && <TabRow tab={state.tab} />}
          {!live && !canOffer && <Note>{t('cannotHandOver')}</Note>}
          {offers.map((offer) => <div key={`${offer.instanceId}:${offer.requestId}`} className="flex flex-col gap-2.5 rounded-xl border border-edge bg-surface p-3">
            <Requester offer={offer} expiry />
            <div className="flex gap-2">
              <Button size="sm" variant="brand" className="flex-1" disabled={busy || moved || !!live || !!staged || !canOffer}
                onClick={() => { if (canOffer) void act({ type: 'decide', offer, windowId, tab: state.tab }); }}>{t('handOver')}</Button>
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                if (windowId !== undefined) void act({ type: 'decide', offer, windowId });
              }}>{t('decline')}</Button>
            </div>
          </div>)}
          {!live && canOffer && <p className="text-xs leading-5 text-muted">{t('requestScope')}</p>}
        </>}
        {rows.length > 0 ? <div className="flex flex-col gap-2">
          {!setup && <Label>{t('instances')}</Label>}
          <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface">
            {rows.map((row) => <div key={row.id}><Row row={row} toggle={setup ? {
              value: selectable(row),
              change: () => setExcluded((previous) => {
                const next = new Set(previous);
                if (next.has(row.id)) next.delete(row.id); else next.add(row.id);
                return next;
              }),
            } : undefined} action={!setup || row.status === 'key-changed' ? action(row) : undefined} />
              {row.status === 'key-changed' && row.confirmation && keyReview === row.confirmation &&
                <BrowserKeyConfirmationActions
                  explanation={t('instanceKeyChangeHelp')} confirmLabel={t('confirmInstanceKey')} declineLabel={t('notNow')} busy={busy}
                  onConfirm={() => void act({ type: 'confirm-key', instanceId: row.id, confirmation: keyReview })}
                  onDecline={() => {
                    setKeyReview(undefined);
                    void act({ type: 'decline-key', instanceId: row.id, confirmation: keyReview });
                  }} />}
            </div>)}
          </div>
        </div> : <p className="text-xs text-muted">{t('noDirectory')}</p>}
        {showResult && <Button onClick={() => window.close()}>{t('done')}</Button>}
        {setup && <>
          <div className="flex gap-2">
            <Button variant="brand" className="flex-1" disabled={!selected.length || busy} onClick={async () => { await act({ type: 'connect', confirmed: selected }); setConnectionResult(true); }}>{t('connectSelected', { count: selected.length })}</Button>
            <Button variant="ghost" disabled={busy} onClick={() => void act({ type: 'not-now' })}>{t('notNow')}</Button>
          </div>
          <div className="flex gap-2 text-2xs leading-4 text-muted"><Lock className="mt-px size-3 shrink-0" />{t('encrypted')}</div>
        </>}
      </>}
    </main>
    <footer className="flex justify-end border-t border-border px-4 py-2.5 text-xs text-muted">v{chrome.runtime.getManifest().version}</footer>
  </div>;
}

function Label({ children }: { children: ReactNode }) {
  return <div className="text-2xs font-medium uppercase tracking-wide text-muted">{children}</div>;
}

if (browserRelease || fixtureOrigin || encryptedFixture) {
  document.documentElement.lang = popupLanguage;
  createRoot(document.getElementById('root')!).render(<Popup />);
}
