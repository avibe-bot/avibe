import { useEffect, useState, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { Building2, Check, Globe, Hand, Lock, Undo2, UserRound, TriangleAlert, ChevronDown } from 'lucide-react';
import logo from '@/assets/logo.png';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { fixtureOrigin } from '../../config';
import type { InstanceRow, Offer, PopupCommand, Snapshot, Tab } from '../../lib/popup-state';
import { text } from './copy';
import './style.css';

const time = (seconds: number) => new Intl.DateTimeFormat(undefined, { timeStyle: 'short' }).format(seconds * 1000);
const issueText = {
  'tab-changed': text.tabChanged, 'request-ended': text.requestEnded,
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
        {offer.agentName && <span>{offer.agentName}</span>}{expiry && <span>{text.validUntil(time(offer.expiresAt))}</span>}
      </div>
    </div>}
  </div>;
}

function Row({ row, toggle, action }: { row: InstanceRow; toggle?: { value: boolean; change: () => void }; action?: ReactNode }) {
  const personal = row.kind === 'personal';
  const Icon = personal ? UserRound : Building2;
  const status = {
    available: '', connected: text.connected, unavailable: text.unavailable, 'identity-failed': text.identityFailed,
  }[row.status];
  return <div className="group flex items-center gap-3 px-3 py-2.5">
    {toggle && <Checkbox checked={toggle.value} disabled={row.status === 'unavailable'} label={row.name} onCheckedChange={toggle.change} />}
    <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-field text-muted"><Icon className="size-4" /></div>
    <div className="min-w-0 flex-1">
      <div className="flex items-center gap-1.5"><span className="truncate text-sm font-medium">{row.name}</span>
        <Badge variant="secondary">{personal ? text.personal : text.organization}</Badge>
      </div>
      <div className="mt-0.5 break-all font-mono text-2xs text-muted">{row.origin}</div>
      {status && <div className="mt-1 flex items-center gap-1.5 text-2xs text-muted">
        {row.status === 'connected' && <span className="size-1.5 rounded-full bg-mint" />}{status}
      </div>}
    </div>
    {action}
  </div>;
}

function Popup() {
  const [state, setState] = useState<Snapshot>();
  const [excluded, setExcluded] = useState<Set<string>>(new Set());
  const [windowId, setWindowId] = useState<number>();
  const [busy, setBusy] = useState(false);
  const [disconnecting, setDisconnecting] = useState<string>();
  const [switching, setSwitching] = useState(false);
  const [connectionResult, setConnectionResult] = useState(false);
  const [failure, setFailure] = useState(false);

  async function send(message: PopupCommand) {
    const result: unknown = await chrome.runtime.sendMessage(message);
    if (result == null) throw new Error('The popup action failed');
    return result;
  }

  useEffect(() => {
    if (!fixtureOrigin) return;
    let closed = false;
    let serial = 0;
    let normalId: number | undefined;
    async function update() {
      const tick = ++serial;
      try {
        normalId ??= (await chrome.windows.getLastFocused({ windowTypes: ['normal'] })).id;
        if (normalId === undefined) throw new Error('Missing browser window');
        const next = await send({ type: 'snapshot', windowId: normalId }) as Snapshot;
        if (!closed && serial === tick) { setWindowId(normalId); setState(next); setFailure(false); }
      } catch { if (!closed && serial === tick) setFailure(true); }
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
    try {
      await send(message);
      if (windowId !== undefined) setState(await send({ type: 'snapshot', windowId }) as Snapshot);
    } catch { setFailure(true); }
    finally { setBusy(false); }
  }

  const rows = state?.instances ?? [];
  const selected = rows.filter((row) => row.status !== 'unavailable' && !excluded.has(row.id))
    .map(({ id, origin }) => ({ id, origin }));
  const live = state?.active;
  const offers = state?.offers ?? [];
  const canOffer = state?.tab !== undefined && windowId !== undefined;
  const setup = state?.account && !state.confirmedSetup && rows.length > 0;
  const showResult = connectionResult && !setup && !live && !offers.length && !state?.ended;
  const action = (row: InstanceRow) => {
    if (row.status === 'connected') {
      if (live?.instanceId === row.id && disconnecting === row.id) return null;
      return <Button size="compact" variant="ghost" disabled={busy} onClick={() => {
        if (live?.instanceId === row.id) setDisconnecting(row.id);
        else void act({ type: 'disconnect', instanceId: row.id });
      }}>{text.disconnect}</Button>;
    }
    if (row.status === 'available' || row.status === 'identity-failed') return <Button size="compact" variant="outline" disabled={busy}
      onClick={() => void act({ type: 'connect', confirmed: [{ id: row.id, origin: row.origin }] })}>
      {row.status === 'identity-failed' ? text.retry : text.connect}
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
        <Button size="sm" variant="ghost" className="w-full justify-start" onClick={() => setSwitching(true)}>{text.switchAccount}</Button>
        <Button size="sm" variant="ghost" className="w-full justify-start" onClick={() => { setConnectionResult(false); void act({ type: 'sign-out' }); }}>{text.signOut}</Button>
      </PopoverContent></Popover>}
    </header>
    <main className="flex flex-1 flex-col gap-4 px-4 py-4">
      {failure && <Note>{text.actionFailed}</Note>}
      {state?.issue && <Note>{issueText[state.issue]}</Note>}
      {!state?.account && <>
        <Title sub={text.intro}>{text.title}</Title>
        <ul className="flex flex-col gap-2 text-xs leading-5 text-muted">
          <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{text.scope}</li>
          <li className="flex gap-2"><Lock className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{text.privacy}</li>
        </ul>
        <Button variant="brand" disabled={!state || busy} onClick={() => void act({ type: 'sign-in' })}>
          {text.signIn}
        </Button>
        <p className="text-2xs leading-4 text-muted">{text.accountNote}</p>
      </>}
      {state?.account && switching && <>
        <Title sub={text.accountSwitchHelp}>{text.switchAccount}</Title>
        <div className="flex gap-2"><Button className="flex-1" disabled={busy} onClick={async () => {
          setConnectionResult(false);
          await act({ type: 'sign-out' });
          setSwitching(false);
          await act({ type: 'sign-in' });
        }}>{text.accountSwitchAction}</Button><Button variant="ghost" onClick={() => setSwitching(false)}>{text.cancel}</Button></div>
      </>}
      {state?.account && !switching && <>
        {setup && <Title sub={text.consent}>{text.setup}</Title>}
        {showResult && <Title>{text.connectionResult(
          rows.filter((row) => row.status === 'connected').length, rows.filter((row) => row.status === 'identity-failed').length,
        )}</Title>}
        {!showResult && <Title sub={rows.some((row) => row.status === 'connected') ? text.requestWait : text.noInstanceHelp}>
          {rows.some((row) => row.status === 'connected') ? text.noRequest : text.noInstance}
        </Title>}
        {state.ended && !live && <div className="flex flex-col items-center gap-2 text-center">
          <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
          <Title sub={`${text.ended[state.ended.reason]} ${state.ended.reason === 'group-emptied' ? '' : text.keptTabs}`}>{text.takenBack}</Title>
          <Button className="w-full" onClick={() => { void act({ type: 'done' }); window.close(); }}>{text.done}</Button>
        </div>}
        {live && <>
          <div className="flex items-center gap-2"><Badge variant="success">{text.handedOver}</Badge>
            <span className="text-xs text-muted">{text.since(time(live.startedAt / 1000))}</span></div>
          <Requester offer={live} />
          <div className="flex flex-col gap-1.5"><Label>{text.agentTabs}</Label>
            {state.tabs.map((tab) => <TabRow tab={tab} key={tab.id} />)}
          </div>
          <p className="text-xs leading-5 text-muted">{text.lease}</p>
          <Button variant="outline" onClick={() => void act({ type: 'take-back', holdId: live.holdId })}><Undo2 />{text.takeBack}</Button>
          {disconnecting === live.instanceId && <><Note>{text.disconnectHelp}</Note><div className="flex gap-2">
            <Button onClick={() => { setDisconnecting(undefined); void act({ type: 'disconnect', instanceId: live.instanceId }); }}>{text.disconnectTakeBack}</Button>
            <Button variant="ghost" onClick={() => setDisconnecting(undefined)}>{text.cancel}</Button>
          </div></>}
        </>}
        {offers.length > 0 && !state.ended && <>
          <Label>{live ? text.stillWaiting : offers.length === 1 ? text.request : text.requestCount(offers.length)}</Label>
          {!live && state.tab && <TabRow tab={state.tab} />}
          {!live && !canOffer && <Note>{text.cannotHandOver}</Note>}
          {offers.map((offer) => <div key={`${offer.instanceId}:${offer.requestId}`} className="flex flex-col gap-2.5 rounded-xl border border-edge bg-surface p-3">
            <Requester offer={offer} expiry />
            <div className="flex gap-2">
              <Button size="sm" variant="brand" className="flex-1" disabled={busy || !!live || !canOffer}
                onClick={() => { if (canOffer) void act({ type: 'decide', offer, windowId, tab: state.tab }); }}>{text.handOver}</Button>
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                if (windowId !== undefined) void act({ type: 'decide', offer, windowId });
              }}>{text.decline}</Button>
            </div>
          </div>)}
          {!live && canOffer && <p className="text-xs leading-5 text-muted">{text.requestScope}</p>}
        </>}
        {rows.length > 0 ? <div className="flex flex-col gap-2">
          {!setup && <Label>{text.instances}</Label>}
          <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface">
            {rows.map((row) => <Row key={row.id} row={row} toggle={setup ? {
              value: row.status !== 'unavailable' && !excluded.has(row.id),
              change: () => setExcluded((previous) => {
                const next = new Set(previous);
                if (next.has(row.id)) next.delete(row.id); else next.add(row.id);
                return next;
              }),
            } : undefined} action={setup ? undefined : action(row)} />)}
          </div>
        </div> : <p className="text-xs text-muted">{text.noDirectory}</p>}
        {showResult && <Button onClick={() => window.close()}>{text.done}</Button>}
        {setup && <>
          <div className="flex gap-2">
            <Button variant="brand" className="flex-1" disabled={!selected.length || busy} onClick={async () => { await act({ type: 'connect', confirmed: selected }); setConnectionResult(true); }}>{text.connectSelected(selected.length)}</Button>
            <Button variant="ghost" disabled={busy} onClick={() => void act({ type: 'not-now' })}>{text.notNow}</Button>
          </div>
          <div className="flex gap-2 text-2xs leading-4 text-muted"><Lock className="mt-px size-3 shrink-0" />{text.encrypted}</div>
        </>}
      </>}
    </main>
    <footer className="flex justify-end border-t border-border px-4 py-2.5 text-xs text-muted">v{chrome.runtime.getManifest().version}</footer>
  </div>;
}

function Label({ children }: { children: ReactNode }) {
  return <div className="text-2xs font-medium uppercase tracking-wide text-muted">{children}</div>;
}

if (fixtureOrigin) createRoot(document.getElementById('root')!).render(<Popup />);
