// Browser extension (#4862), design rounds 2–3: the extension's own popup, the tab request card in
// the chat, the records the instance writes into the chat while a browser is handed over, and the
// browser's detail in Settings › Devices. None of it exists yet. The popup is the extension's own
// interface (Chrome draws only its frame); it uses Avibe's tokens and primitives so it reads as Avibe.
// Every request shown names the instance, Session, and Agent it came from (`TabRequest`), so a view
// never shows one request's identity for another. Contract: docs/plans/device-browser-extension.md.
// Every name, address, and site here is made up (example.test, sample instances).
import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AppWindow,
  Ban,
  Building2,
  Check,
  Download,
  Globe,
  Hand,
  Info,
  KeyRound,
  Lock,
  Zap,
  LogOut,
  MessageSquare,
  MousePointerClick,
  Power,
  RefreshCw,
  ShieldAlert,
  TriangleAlert,
  Undo2,
  ArrowRight,
  ChevronDown,
  UserRound,
  UserRoundCog,
  WifiOff,
  X,
} from 'lucide-react';

import logo from '@/assets/logo.png';
import { BrowserInstanceRow } from '@/components/BrowserInstanceRow';
import { StatusDot } from '@/components/SidebarStatusRow';
import { BrowserKeyConfirmationActions } from '@/components/BrowserKeyConfirmationActions';
import { ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { ContextMenuItem } from '@/components/ui/context-menu';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ActivityCard, ActivityChip } from '@/components/workbench/AgentActivityGroup';
import type { ActivityRow } from '@/lib/agentActivity';
import { cn } from '@/lib/utils';

import {
  ACCOUNT,
  BROWSER,
  MAX,
  ORG,
  REQUEST_MAX,
  REQUEST_ORG,
  DIRECT_USE,
  STUDIO,
  endReasonCopy,
  usePrototype,
  type Instance,
  type InstanceKind,
  type RequestCause,
  type TabRequest,
  type Text,
} from './browser-extension-data';
import { useDraft } from './draft';

type T = ReturnType<typeof useDraft>;

const say = (t: T, text: Text) => t(text.zh, text.en);
const hostOf = (origin: string) => new URL(origin).host;
const stepsEn = (count: number) => `${count} ${count === 1 ? 'step' : 'steps'}`;

/* ------------------------------------------------------------------ */
/* Popup building blocks                                               */
/* ------------------------------------------------------------------ */

/** The popup as Chrome shows it under the toolbar icon: Chrome draws the frame, the extension the rest. */
function Popup({ children, signedIn = true, accountMenu = false }: { children: ReactNode; signedIn?: boolean; accountMenu?: boolean }) {
  return (
    <div className="flex min-h-full w-full flex-col bg-background text-foreground">
      <header className="flex items-center gap-2.5 border-b border-border px-4 py-3">
        <img src={logo} alt="" className="size-6 rounded-md" />
        <span className="text-sm font-semibold">Avibe</span>
        {signedIn && <AccountMenu open={accountMenu} />}
      </header>
      <div className="flex flex-1 flex-col gap-4 px-4 py-4">{children}</div>
      <footer className="flex items-center border-t border-border px-4 py-2.5 text-xs text-muted"><span className="ml-auto">v1.0.0</span></footer>
    </div>
  );
}

/** What turning on use without asking means, on one screen. Every place that can turn it on shows it first: the
 *  popup, and Settings › Devices on the Web, Avibe Desktop and the iPhone App (owner, 2026-12-11 17:15). */
function DirectRisks() {
  const t = useDraft();
  return (
    <ul className="flex flex-col gap-2.5 text-xs leading-5">
      <li className="flex gap-2"><TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-gold-ink" /><span>{t('它会用你在网站上的登录身份；网页内容也可能误导它。', 'It uses your sign-ins on websites, and a web page can mislead it.')}</span></li>
      <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-muted" /><span className="text-muted">{t('付款、改密码、两步验证会停下等你；发送、删除会先问你；密码和卡号不会被截图或读取。', 'It stops and waits for you at a payment, a password change, or two-step verification, and asks before sending or deleting. Passwords and card numbers are never captured or read.')}</span></li>
      <li className="flex gap-2"><Power className="mt-0.5 size-3.5 shrink-0 text-muted" /><span className="text-muted">{t('随时可以在这里或「设置 › 设备」关掉。', 'Turn it off any time, here or in Settings › Devices.')}</span></li>
    </ul>
  );
}

/** The signed-in account in the header (owner, 2026-12-11 15:22): it opens the account actions that
 *  the separate manage page used to hold. A frame passes `open` to draw the menu shown. */
function AccountMenu({ open: initial = false }: { open?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  const [open, setOpen] = useState(initial);
  const choose = (action: string) => () => {
    setOpen(false);
    proto.on(action)?.();
  };
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button type="button" className="-mr-1.5 ml-auto flex min-w-0 items-center gap-1.5 rounded-md px-1.5 py-1 text-xs text-muted hover:bg-field hover:text-foreground data-[state=open]:bg-field data-[state=open]:text-foreground">
          <UserRound className="size-3.5 shrink-0" />
          <span className="truncate">{ACCOUNT}</span>
          <ChevronDown className="size-3 shrink-0" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-56 p-1.5" role="menu">
        <ContextMenuItem icon={<UserRoundCog className="size-3.5" />} label={t('切换账号', 'Switch account')} onClick={choose('switch-account')} />
        <ContextMenuItem danger icon={<LogOut className="size-3.5" />} label={t('退出并断开全部', 'Sign out and disconnect all')} onClick={choose('sign-out')} />
      </PopoverContent>
    </Popover>
  );
}

function Title({ children, sub }: { children: ReactNode; sub?: ReactNode }) {
  return (
    <div>
      <h1 className="text-base font-semibold leading-snug">{children}</h1>
      {sub && <p className="mt-1.5 text-xs leading-5 text-muted">{sub}</p>}
    </div>
  );
}

export function BrowserKeyChangePopup({ expanded }: { expanded: boolean }) {
  const { t } = useTranslation();
  return <Popup>
    <Title>{t('browserExtensionPopup.reconnectConfirmationTitle')}</Title>
    <div className="flex flex-col gap-2">
      <div className="text-2xs font-medium uppercase tracking-wide text-muted">{t('browserExtensionPopup.instances')}</div>
      <div className="overflow-hidden rounded-xl border border-edge bg-surface">
        <BrowserInstanceRow
          name={MAX.name}
          kindLabel={t('browserExtensionPopup.personal')}
          origin="https://max-personal-browser-instance.example.test"
          icon={<UserRound className="size-4" />}
          status={t('browserExtensionPopup.instanceKeyChanged')}
          action={!expanded && <Button size="compact" variant="outline">{t('browserExtensionPopup.reviewInstanceKey')}</Button>}
        />
        {expanded && <BrowserKeyConfirmationActions explanation={t('browserExtensionPopup.instanceKeyChangeHelp')}
          confirmLabel={t('browserExtensionPopup.confirmInstanceKey')} declineLabel={t('browserExtensionPopup.notNow')} />}
      </div>
    </div>
  </Popup>;
}

/** New devices need a yes there, and this Chrome has none yet: it asks again by itself, so there is nothing to press.
 *  `ended`: refused, or signed out there. Then he links it again. */
export function BrowserWaitsPopup({ ended = false }: { ended?: boolean }) {
  const { t } = useTranslation();
  return <Popup>
    <Title sub={ended ? t('browserExtensionPopup.noInstanceHelp') : undefined}>{t('browserExtensionPopup.noInstance')}</Title>
    <div className="flex flex-col gap-2">
      <div className="text-2xs font-medium uppercase tracking-wide text-muted">{t('browserExtensionPopup.instances')}</div>
      <div className="overflow-hidden rounded-xl border border-edge bg-surface">
        <BrowserInstanceRow name={MAX.name} kindLabel={t('browserExtensionPopup.personal')} origin="https://max-app.avibe.bot"
          icon={<UserRound className="size-4" />} status={t(ended ? 'browserExtensionPopup.linkEnded' : 'browserExtensionPopup.newDeviceWaits')}
          action={ended && <Button size="compact" variant="outline">{t('browserExtensionPopup.connect')}</Button>} />
      </div>
    </div>
  </Popup>;
}

function Note({ children, tone = 'plain', icon }: { children: ReactNode; tone?: 'plain' | 'warning' | 'turn'; icon?: ReactNode }) {
  return (
    <div
      className={cn(
        'flex gap-2.5 rounded-lg border px-3 py-2.5 text-xs leading-5',
        tone === 'warning' ? 'border-gold/40 bg-gold-soft text-foreground' : tone === 'turn' ? 'border-cyan/40 bg-cyan-soft text-foreground' : 'border-edge bg-field text-muted',
      )}
    >
      <span className={cn('mt-0.5 shrink-0', tone === 'warning' ? 'text-gold-ink' : tone === 'turn' ? 'text-cyan-ink' : 'text-muted')}>{icon ?? <Info className="size-3.5" />}</span>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

const kindLabel = (t: T, kind: InstanceKind) => (kind === 'personal' ? t('个人', 'Personal') : t('组织', 'Organization'));

type RowStatus = 'online' | 'offline' | 'update-instance' | 'failed' | 'none';

/** One instance: its name, whose it is, and the full origin the extension talks to. */
function InstanceRow({ instance, status = 'none', action, children, check, className }: { instance: Instance; status?: RowStatus; action?: ReactNode; children?: ReactNode; check?: { checked: boolean; onChange?: () => void }; className?: string }) {
  const t = useDraft();
  return (
    <div className={cn('flex items-center gap-3 px-3 py-2.5', className)}>
      {check && <Checkbox checked={check.checked} onCheckedChange={check.onChange} label={instance.name} />}
      <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-field text-muted">
        {instance.kind === 'personal' ? <UserRound className="size-4" /> : <Building2 className="size-4" />}
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="truncate text-sm font-medium">{instance.name}</span>
          <Badge variant="secondary">{kindLabel(t, instance.kind)}</Badge>
        </div>
        <div className="mt-0.5 truncate font-mono text-2xs text-muted">{instance.origin}</div>
        {status === 'offline' && (
          <div className="mt-1 flex items-center gap-1.5 text-2xs text-muted"><StatusDot tone="stopped" />{t('离线：这个实例的 Agent 暂时请求不到', 'Offline: its Agents cannot ask right now')}</div>
        )}
        {status === 'online' && <div className="mt-1 flex items-center gap-1.5 text-2xs text-muted"><StatusDot tone="running" />{t('已连接', 'Connected')}</div>}
        {status === 'update-instance' && (
          <div className="mt-1 flex items-center gap-1.5 text-2xs text-gold-ink"><TriangleAlert className="size-3" />{t('这个实例的 Avibe 需要更新', 'This instance needs an Avibe update')}</div>
        )}
        {status === 'failed' && (
          <div className="mt-1 flex items-start gap-1.5 text-2xs leading-4 text-gold-ink"><TriangleAlert className="mt-px size-3 shrink-0" />{t('没连上：实例的身份校验没通过。扩展不会改用不加密的连接。', 'Not connected: the instance’s identity check failed. The extension never falls back to an unencrypted link.')}</div>
        )}
        {children}
      </div>
      {action}
    </div>
  );
}

/** A connected instance on the popup's main view (owner, 2026-12-11 15:22: no separate manage page).
 *  Disconnect shows on hover or keyboard focus, and always on touch screens. The instance using the
 *  browser is marked, and its Disconnect first says in one line that the browser is taken back too;
 *  other instances disconnect at once. The button floats over the row's right edge, so a hidden one
 *  takes no room from the name. `reveal` and `confirming` let a frame draw those moments. */
function ConnectedRow({ instance, status = 'online', holder, reveal = false, confirming = false }: { instance: Instance; status?: RowStatus; holder?: TabRequest; reveal?: boolean; confirming?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  const holding = holder?.instance.id === instance.id;
  const [asking, setAsking] = useState(holding && confirming);
  const disconnect = proto.on('disconnect', instance.id);
  return (
    <InstanceRow
      className="group/row relative"
      instance={instance}
      status={status}
      action={!asking && (
        <Button
          size="compact"
          variant="outline"
          className={cn('absolute right-3 top-2.5', !reveal && 'opacity-0 group-hover/row:opacity-100 group-focus-within/row:opacity-100 pointer-coarse:opacity-100')}
          onClick={holding ? () => setAsking(true) : disconnect}
        >
          {t('断开', 'Disconnect')}
        </Button>
      )}
    >
      {holding && holder && (
        <div className="mt-1.5 rounded-md bg-cyan-soft px-2 py-1 text-2xs leading-4 text-foreground">
          <span className="font-medium text-cyan-ink">{t('正在使用这个浏览器', 'Using this browser')}</span>
          {` · ${say(t, holder.session)} · ${holder.agent}`}
        </div>
      )}
      {asking && (
        <div className="mt-2 flex flex-col gap-2">
          <p className="text-2xs leading-4 text-foreground">{t('断开会同时收回标签页。', 'Disconnecting also takes back your tabs.')}</p>
          <div className="flex gap-2">
            <Button size="xs" variant="outline" onClick={disconnect}>{t('断开并收回', 'Disconnect and take back')}</Button>
            <Button size="xs" variant="ghost" onClick={() => setAsking(false)}>{t('取消', 'Cancel')}</Button>
          </div>
        </div>
      )}
    </InstanceRow>
  );
}

function List({ children }: { children: ReactNode }) {
  return <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface">{children}</div>;
}

function SectionLabel({ children }: { children: ReactNode }) {
  return <div className="text-2xs font-medium uppercase tracking-wide text-muted">{children}</div>;
}

/** How long a waiting request stays valid: its own expiry time, a countdown only near the end. */
function Validity({ request }: { request: TabRequest }) {
  const t = useDraft();
  if (request.expiringIn !== undefined) {
    return <span className="font-medium text-gold-ink">{t(`还剩 ${request.expiringIn} 分钟，${request.expiresAt} 过期`, `${request.expiringIn} min left, expires ${request.expiresAt}`)}</span>;
  }
  return <span>{t(`${request.expiresAt} 前有效`, `valid until ${request.expiresAt}`)}</span>;
}

/** Who is asking: the instance with its origin, the Session title, and the Agent. */
function Requester({ request, ask = true, validity = true }: { request: TabRequest; ask?: boolean; validity?: boolean }) {
  const t = useDraft();
  const { instance } = request;
  return (
    <div className="flex flex-col gap-2.5">
      <div className="flex items-center gap-2 text-xs text-muted">
        {instance.kind === 'personal' ? <UserRound className="size-3.5 shrink-0" /> : <Building2 className="size-3.5 shrink-0" />}
        <span className="font-medium text-foreground">{instance.name}</span>
        <span className="truncate font-mono text-2xs">{instance.origin}</span>
      </div>
      <div>
        <div className="text-sm font-semibold leading-snug">{say(t, request.session)}</div>
        <div className="mt-0.5 text-xs text-muted">{t(`${request.agent} · ${request.when.zh}请求`, `${request.agent} · asked ${request.when.en}`)}{validity && <> · <Validity request={request} /></>}</div>
      </div>
      {ask && request.ask && <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-foreground"><span className="text-muted">{t('Agent 说：', 'The Agent says: ')}</span>{say(t, request.ask)}</div>}
    </div>
  );
}

/** The tab the popup was opened on: what would be handed over. */
function ThisTab({ title, origin, tag }: { title: string; origin: string; tag?: string }) {
  return (
    <div className="flex items-center gap-2.5 rounded-lg border border-edge bg-surface px-3 py-2">
      <Globe className="size-4 shrink-0 text-muted" />
      <div className="min-w-0 flex-1">
        <div className="truncate text-xs font-medium">{title}</div>
        <div className="truncate font-mono text-2xs text-muted">{origin}</div>
      </div>
      {tag && <Badge variant="outline">{tag}</Badge>}
    </div>
  );
}

/** "Use this browser without asking" (owner, 2026-12-10 15:12/15:18): one standing switch per
 *  browser, off by default, the same in the popup, in Settings › Devices, and on the iPhone. */
function DirectUseRow({ on, compact = false }: { on: boolean; compact?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  return (
    <div className={cn('flex items-start gap-3', compact ? '' : 'rounded-xl border border-edge bg-surface px-3 py-2.5')}>
      <Zap className={cn('mt-0.5 size-4 shrink-0', on ? 'text-gold-ink' : 'text-muted')} />
      <div className="min-w-0 flex-1">
        <div className="text-xs font-medium">{t('免确认使用这个浏览器', 'Use this browser without asking')}</div>
        <div className="mt-0.5 text-2xs leading-4 text-muted">{t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time.')}</div>
      </div>
      <ToggleSwitch enabled={on} onClick={proto.on(on ? 'direct-off' : 'direct-on') ?? (() => undefined)} label={t('免确认使用这个浏览器', 'Use this browser without asking')} />
    </div>
  );
}

/** What an Agent may do with a handed-over tab, said the same way wherever it is promised. */
function scopeCopy(t: T) {
  return t(
    '交出后：这个标签页归 Agent 用，Chrome 顶部会提示正在调试（点那里的「取消」也会收回）。Agent 可以在交出的页面上读取、截图、点击、输入和滚动，从这里打开新页面，把文件下载到这台电脑，包括已登录的网站；不能上传文件，也不能执行脚本。密码和卡号不会被截图或读取，遮不住时 Agent 停下来交给你。发送或删除前先在会话里问你；付款、改密码、两步验证，Agent 做到那一步就停下，页面留给你来完成。Agent 做完会交还，你随时可以收回。',
    'After you hand it over: the Agent uses this tab, and Chrome shows a debugging bar at the top (its Cancel also takes the tab back). On the pages you handed over the Agent can read, take screenshots, click, type, and scroll, open new pages from there, and download files to this computer, including on signed-in sites; it cannot upload files or run scripts. Passwords and card numbers are never captured or read; if one cannot be hidden, the Agent stops and leaves it to you. It asks in the chat before sending or deleting; at a payment, a password change, or two-step verification it stops and leaves the page for you to finish. The Agent hands it back when done, and you can take it back any time.',
  );
}

const BILLING_TAB = { zh: '账单与发票 · Example Cloud', en: 'Billing and invoices · Example Cloud', origin: 'https://billing.example.test/invoices' };

/* ------------------------------------------------------------------ */
/* Popup states                                                        */
/* ------------------------------------------------------------------ */

export type PopupState =
  | 'signed-out'
  | 'connect'
  | 'connect-result'
  | 'not-connected'
  | 'idle'
  | 'new-instance'
  | 'switch-account'
  | 'request'
  | 'request-gone'
  | 'cannot-hand-over'
  | 'two-requests'
  | 'active'
  | 'active-waiting'
  | 'direct-confirm'
  | 'direct-active'
  | 'your-turn'
  | 'ended'
  | 'restored'
  | 'blocked'
  | 'update'
  | 'unsupported';

/** The popup. `active` is the request whose hand-over is live or just ended, `pending` the requests
 *  this browser can still answer, and `gone` a request that ended while the popup showed it. A
 *  prototype provides them through its driver; a frame passes them, or gets the sample defaults. */
export function ExtensionPopup({ state, active, pending, gone, direct, partial = false, reveal, confirming = false, accountMenu = false }: { state: PopupState; active?: TabRequest; pending?: TabRequest[]; gone?: TabRequest; direct?: boolean; partial?: boolean; reveal?: string; confirming?: boolean; accountMenu?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  const lease = active ?? proto.active;
  const waiting = pending ?? proto.pending ?? (state === 'request' || state === 'cannot-hand-over' ? [REQUEST_MAX] : state === 'two-requests' ? [REQUEST_MAX, REQUEST_ORG] : state === 'active-waiting' ? [REQUEST_ORG] : []);
  const lost = gone ?? proto.gone ?? REQUEST_ORG;
  const directOn = direct ?? proto.direct;
  const chosen = proto.selected ?? [MAX.id, ORG.id];
  // Which instances are connected or failed: the prototype's, or the frame's (`partial`: CoinSummer failed).
  const linked = proto.linked ?? (partial ? [MAX.id] : [MAX.id, ORG.id]);
  const failed = proto.failed ?? (partial ? [ORG.id] : []);
  const offline = proto.offline ?? (!proto.driven && !partial ? [ORG.id] : []);
  const avibeOld = proto.avibeOld ?? [];
  // The frame's sample: CoinSummer needs a newer extension, Max an Avibe update.
  const extOld = proto.extOld ?? [ORG.id];
  const updateAvibe = proto.avibeOld ?? [MAX.id];
  // Requests from other chats while the browser is in use (handed over or without asking): listed, and
  // can only be declined until the use ends.
  const stillWaiting = (lease: TabRequest) => waiting.length > 0 && (
    <div className="flex flex-col gap-2 border-t border-border pt-3">
      <SectionLabel>{t(`还在等的请求 · ${waiting.length}`, `Still waiting · ${waiting.length}`)}</SectionLabel>
      {waiting.map((request) => (
        <div key={request.id} className="flex flex-col gap-2.5 rounded-xl border border-edge bg-surface p-3">
          <Requester request={request} ask={false} />
          <div className="flex items-center gap-2">
            <Button size="sm" variant="outline" className="flex-1" disabled>{t('交出这个标签页', 'Hand over this tab')}</Button>
            <Button size="sm" variant="ghost" onClick={proto.on('decline', request.id)}>{t('拒绝', 'Decline')}</Button>
          </div>
          <p className="text-2xs leading-4 text-muted">{t(`浏览器正交给「${say(t, lease.session)}」。收回后，这个请求没过期就能交出，仍要你点。`, `The browser is with “${say(t, lease.session)}”. Once you take it back, this request can be handed over if it has not expired; it still takes your click.`)}</p>
        </div>
      ))}
    </div>
  );
  // The connected instances while a hand-over is live: the holder is marked, and disconnecting it says
  // first that the browser is taken back too.
  const inUseInstances = (holder: TabRequest) => (
    <>
      <SectionLabel>{t('实例', 'Instances')}</SectionLabel>
      <List>
        {[MAX, ORG].filter((instance) => linked.includes(instance.id)).map((instance) => (
          <ConnectedRow key={instance.id} instance={instance} holder={holder} reveal={reveal === instance.id} confirming={confirming} />
        ))}
      </List>
    </>
  );

  switch (state) {
    case 'signed-out':
      return (
        <Popup signedIn={false}>
          <Title sub={t('Agent 在会话里请求，你在要交出的标签页上点一下，它才读得到。', 'An Agent asks in its chat. It can read a tab only after you hand it over.')}>
            {t('让你的 Agent 读你选的标签页', 'Let your Agents read a tab you choose')}
          </Title>
          <ul className="flex flex-col gap-2 text-xs leading-5 text-muted">
            <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('只读得到你交出的标签页，随时收回', 'It can read only the tabs you hand over, and you can take them back any time')}</li>
            <li className="flex gap-2"><Lock className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('你在各网站的登录状态只留在这台电脑上', 'Your sign-ins to websites stay on this computer')}</li>
            <li className="flex gap-2"><MousePointerClick className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('每一步都写进会话记录', 'Every step is written into the chat')}</li>
          </ul>
          <Button variant="brand" className="w-full" onClick={proto.on('sign-in')}>{t('登录 Avibe 账号', 'Sign in to Avibe')}</Button>
          <p className="text-2xs leading-4 text-muted">{t('在 avibe.bot 登录。账号只用来找到你的实例，页面内容不经过账号服务。', 'You sign in at avibe.bot. The account only finds your instances; page content never goes through it.')}</p>
        </Popup>
      );

    case 'connect':
      return (
        <Popup>
          <Title sub={t(`以 ${ACCOUNT} 连接。确认后，这些实例里的 Agent 可以请求这个浏览器的标签页；每次交出仍要你点一下。`, `As ${ACCOUNT}. Agents on these instances can then ask for a tab in this browser; each hand-over still takes your click.`)}>
            {t('把这个浏览器连接到', 'Connect this browser to')}
          </Title>
          <List>
            {[MAX, ORG].map((instance) => (
              <InstanceRow key={instance.id} instance={instance} check={{ checked: chosen.includes(instance.id), onChange: proto.on('toggle-select', instance.id) }} />
            ))}
          </List>
          <div className="flex gap-2">
            <Button variant="brand" className="flex-1" disabled={chosen.length === 0} onClick={proto.on('connect-all')}>{t(`连接所选（${chosen.length}）`, `Connect selected (${chosen.length})`)}</Button>
            <Button variant="ghost" onClick={proto.on('not-now')}>{t('暂不', 'Not now')}</Button>
          </div>
          <SecurityLine />
        </Popup>
      );

    case 'connect-result': {
      // A frame shows CoinSummer failing its identity check; the prototype reports its own result.
      const resultFailed = proto.driven ? failed : chosen.filter((id) => id === ORG.id);
      const resultLinked = chosen.filter((id) => !resultFailed.includes(id));
      return (
        <Popup>
          <Title sub={t('一个没连上不影响另一个。', 'One failing does not affect the other.')}>
            {resultFailed.length > 0
              ? t(`连上 ${resultLinked.length} 个，${resultFailed.length} 个没连上`, `${resultLinked.length} connected, ${resultFailed.length} not connected`)
              : t(`连上 ${resultLinked.length} 个`, `${resultLinked.length} connected`)}
          </Title>
          <List>
            {[MAX, ORG].filter((instance) => chosen.includes(instance.id)).map((instance) => (
              resultFailed.includes(instance.id)
                ? <InstanceRow key={instance.id} instance={instance} status="failed" action={<Button size="compact" variant="outline" onClick={proto.on('retry', instance.id)}><RefreshCw />{t('重试', 'Retry')}</Button>} />
                : <InstanceRow key={instance.id} instance={instance} status="online" />
            ))}
          </List>
          <p className="text-2xs leading-4 text-muted">{t('一直不通过，可能是这个实例换了身份密钥还没登记，或者网络里有人冒充它。请联系这个实例的管理员。', 'If it keeps failing, the instance may have changed its identity key without registering it, or something on the network is posing as it. Ask that instance’s admin.')}</p>
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );
    }

    case 'not-connected':
      return (
        <Popup>
          <Title sub={t('连接之前，Agent 请求不到这个浏览器。', 'Until you connect, no Agent can ask for this browser.')}>{t('还没有连接实例', 'No instance connected')}</Title>
          <List>
            <InstanceRow instance={MAX} />
            <InstanceRow instance={ORG} />
          </List>
          <Button variant="brand" className="w-full" onClick={proto.on('connect-all')}>{t('连接实例', 'Connect instances')}</Button>
        </Popup>
      );

    case 'idle':
    case 'new-instance':
      return (
        <Popup accountMenu={accountMenu}>
          {state === 'new-instance' && (
            <div className="flex flex-col gap-2.5 rounded-xl border border-cyan/40 bg-cyan-soft p-3">
              <div className="text-xs font-medium">{t('你的账号加入了一个新实例', 'Your account joined a new instance')}</div>
              <div className="rounded-lg bg-surface"><InstanceRow instance={STUDIO} /></div>
              <div className="flex gap-2">
                <Button size="xs" variant="default" onClick={proto.on('connect-new')}>{t('连接', 'Connect')}</Button>
                <Button size="xs" variant="ghost" onClick={proto.on('skip-new')}>{t('不连接', 'Don’t connect')}</Button>
              </div>
            </div>
          )}
          <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed border-edge px-4 py-5 text-center">
            <AppWindow className="size-5 text-muted" />
            <div className="text-sm font-medium">{t('没有 Agent 在请求标签页', 'No Agent is asking for a tab')}</div>
            <p className="text-xs leading-5 text-muted">{t('Agent 在会话里请求后，到要交出的标签页上再点开这里。', 'When an Agent asks in a chat, open this again on the tab you want to hand over.')}</p>
          </div>
          <DirectUseRow on={directOn} />
          <SectionLabel>{t('实例', 'Instances')}</SectionLabel>
          <List>
            {[MAX, ORG, ...(linked.includes(STUDIO.id) ? [STUDIO] : [])].map((instance) => {
              if (failed.includes(instance.id)) return <InstanceRow key={instance.id} instance={instance} status="failed" action={<Button size="compact" variant="outline" onClick={proto.on('retry', instance.id)}><RefreshCw />{t('重试', 'Retry')}</Button>} />;
              if (!linked.includes(instance.id)) return <InstanceRow key={instance.id} instance={instance} action={<Button size="compact" variant="default" onClick={proto.on('connect-one', instance.id)}>{t('连接', 'Connect')}</Button>} />;
              // An instance whose Avibe is older than the extension cannot be used until it is updated there.
              if (avibeOld.includes(instance.id)) return <InstanceRow key={instance.id} instance={instance} status="update-instance" />;
              // A frame shows CoinSummer offline; the prototype says which instances are.
              return <ConnectedRow key={instance.id} instance={instance} status={offline.includes(instance.id) ? 'offline' : 'online'} reveal={reveal === instance.id} />;
            })}
          </List>
          {avibeOld.length > 0 && <p className="text-2xs leading-4 text-muted">{t('Max 的 Avibe 版本比扩展旧：在那台电脑上更新 Avibe 后就能用。更新扩展不会改变这一行。', 'Max runs an older Avibe than this extension: update Avibe on that computer and it works again. Updating the extension does not change this row.')}</p>}
        </Popup>
      );

    case 'direct-confirm':
      return (
        <Popup>
          <div className="flex size-10 items-center justify-center rounded-xl bg-gold-soft text-gold-ink"><Zap className="size-5" /></div>
          <Title sub={t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time.')}>
            {t('免确认使用这个浏览器？', 'Use this browser without asking?')}
          </Title>
          <DirectRisks />
          <div className="flex gap-2">
            <Button variant="brand-gold" className="flex-1" onClick={proto.on('direct-confirm')}>{t('打开免确认', 'Turn on')}</Button>
            <Button variant="ghost" onClick={proto.on('back')}>{t('取消', 'Cancel')}</Button>
          </div>
        </Popup>
      );

    case 'direct-active': {
      const user = active ?? (proto.driven ? proto.active : DIRECT_USE);
      return (
        <Popup>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="warning"><Zap className="size-3" />{t('Agent 正在使用 · 免确认', 'An Agent is using it · without asking')}</Badge>
            <span className="text-xs text-muted">{t(`${proto.since} 起`, `since ${proto.since}`)}</span>
          </div>
          <div>
            <div className="text-xs text-muted">{t('来自', 'From')}</div>
            <div className="mt-0.5 text-sm font-semibold">{say(t, user.session)}</div>
            <div className="mt-0.5 text-xs text-muted">{user.agent} · {user.instance.name} · <span className="font-mono text-2xs">{hostOf(user.instance.origin)}</span></div>
          </div>
          <div className="flex flex-col gap-1.5">
            <SectionLabel>{t('Agent 新开的标签页', 'Tabs the Agent opened')}</SectionLabel>
            {proto.tabs ? proto.tabs.map((tab) => <ThisTab key={tab.origin} title={tab.title} origin={tab.origin} />) : <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} />}
          </div>
          <p className="text-xs leading-5 text-muted">{t('你自己打开的标签页不在里面。Agent 做完会自动交还。', 'Tabs you opened yourself are not included. It is handed back when the Agent is done.')}</p>
          <Button variant="outline" className="w-full" onClick={proto.on('take-back-popup', user.id)}><Undo2 className="size-4" />{t('停止并收回', 'Stop and take back')}</Button>
          <DirectUseRow on compact />
          {stillWaiting(user)}
          {inUseInstances(user)}
        </Popup>
      );
    }

    case 'switch-account':
      return (
        <Popup>
          <Title sub={t(`现在登录的是 ${ACCOUNT}。切换账号会先退出它：这个浏览器和 ${linked.length} 个已连接实例的连接都删掉，正在进行的交出随即收回。`, `You are signed in as ${ACCOUNT}. Switching signs it out first: this browser’s links to its ${linked.length} connected ${linked.length === 1 ? 'instance' : 'instances'} are deleted, and a hand-over in progress is taken back.`)}>
            {t('切换账号？', 'Switch account?')}
          </Title>
          <Note>{t('新账号登录后会列出它的实例，你再逐个确认连接；旧账号的实例不会带过去。', 'After you sign in, the new account’s instances are listed for you to confirm one by one; nothing carries over from the old account.')}</Note>
          <div className="flex gap-2">
            <Button variant="default" className="flex-1" onClick={proto.on('switch-account-confirm')}>{t('退出并切换账号', 'Sign out and switch')}</Button>
            <Button variant="ghost" onClick={proto.on('back')}>{t('取消', 'Cancel')}</Button>
          </div>
        </Popup>
      );

    case 'request':
    case 'two-requests': {
      if (waiting.length <= 1) {
        const request = waiting[0] ?? REQUEST_MAX;
        return (
          <Popup>
            <SectionLabel>{t('请求这个标签页', 'Asking for this tab')}</SectionLabel>
            <Requester request={request} />
            <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} />
            <Note>{scopeCopy(t)}</Note>
            <div className="flex gap-2">
              <Button variant="brand" className="flex-1" onClick={proto.on('hand-over', request.id)}>{t('交出这个标签页', 'Hand over this tab')}</Button>
              <Button variant="ghost" onClick={proto.on('decline', request.id)}>{t('拒绝', 'Decline')}</Button>
            </div>
          </Popup>
        );
      }
      return (
        <Popup>
          <Title sub={t('一次只交给一个会话。交出一个后，另一个仍可拒绝；收回后，没过期的那个可以再交出。', 'One chat at a time. After you hand over one, you can still decline the other; once you take the tab back, the other can be handed over if it has not expired.')}>
            {t(`${waiting.length} 个请求，交给哪一个？`, `${waiting.length} requests: which one gets this tab?`)}
          </Title>
          <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} tag={t('这个标签页', 'This tab')} />
          {waiting.map((request, index) => (
            <div key={request.id} className="flex flex-col gap-3 rounded-xl border border-edge bg-surface p-3">
              <Requester request={request} ask={false} />
              <div className="flex gap-2">
                <Button size="sm" variant={index === 0 ? 'brand' : 'outline'} className="flex-1" onClick={proto.on('hand-over', request.id)}>{t('交出这个标签页', 'Hand over this tab')}</Button>
                <Button size="sm" variant="ghost" onClick={proto.on('decline', request.id)}>{t('拒绝', 'Decline')}</Button>
              </div>
            </div>
          ))}
          <p className="text-2xs leading-4 text-muted">{t('交出后 Agent 能做什么，和单个请求时一样：发送、删除先在会话里问你；付款、改密码、两步验证停下等你来完成。', 'What the Agent can do is the same as for one request: it asks in the chat before sending or deleting, and stops at a payment, a password change, or two-step verification for you to finish.')}</p>
        </Popup>
      );
    }

    case 'request-gone':
      return (
        <Popup>
          <div className="flex size-10 items-center justify-center rounded-xl bg-field text-muted"><X className="size-5" /></div>
          <Title sub={t('你点之前，这个请求被会话取消了，或者过了有效期。什么也没交出，这个标签页还在你这里。', 'Before your click arrived, the chat cancelled this request or it expired. Nothing was handed over; the tab is still yours.')}>
            {t('这个请求已经结束', 'This request has ended')}
          </Title>
          <div className="rounded-xl border border-edge bg-surface p-3"><Requester request={lost} ask={false} validity={false} /></div>
          <p className="text-2xs leading-4 text-muted">{t('Agent 还需要的话，会在会话里重新请求，你再点一次才会交出。', 'If the Agent still needs a tab, it asks again in the chat, and nothing is handed over until you click again.')}</p>
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );

    case 'cannot-hand-over':
      return (
        <Popup>
          <SectionLabel>{t('请求这个标签页', 'Asking for this tab')}</SectionLabel>
          <Requester request={waiting[0] ?? REQUEST_MAX} ask={false} />
          <ThisTab title={t('扩展程序', 'Extensions')} origin="chrome://extensions" />
          <Note tone="warning" icon={<TriangleAlert className="size-3.5" />}>
            <div className="font-medium">{t('这个标签页不能交出', 'This tab cannot be handed over')}</div>
            <div className="mt-0.5 text-muted">{t('Chrome 自己的页面（chrome://）、应用商店页面，以及开着开发者工具的标签页，扩展都不能操作。到要用的网页标签页上再点开这里。', 'Chrome’s own pages (chrome://), store pages, and tabs with Developer Tools open cannot be operated by extensions. Open this again on the web page you want to hand over.')}</div>
          </Note>
          <Button variant="ghost" className="self-start" onClick={proto.on('decline', (waiting[0] ?? REQUEST_MAX).id)}>{t('拒绝这个请求', 'Decline the request')}</Button>
        </Popup>
      );

    case 'active':
    case 'active-waiting':
    case 'your-turn': {
      return (
        <Popup>
          <div className="flex items-center gap-2">
            <Badge variant="success">{t('已交出', 'Handed over')}</Badge>
            <span className="text-xs text-muted">{t(`${proto.since} 起`, `since ${proto.since}`)}</span>
          </div>
          <div>
            <div className="text-sm font-semibold">{say(t, lease.session)}</div>
            <div className="mt-0.5 text-xs text-muted">{lease.agent} · {lease.instance.name} · <span className="font-mono text-2xs">{hostOf(lease.instance.origin)}</span></div>
          </div>
          {state === 'your-turn' && (
            <Note tone="turn" icon={<KeyRound className="size-3.5" />}>
              <div className="font-medium">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
              <div className="mt-0.5 text-muted">{t('在那个窗口里自己完成，再回会话让 Agent 继续。Agent 不会输入验证码、密码或人机验证。你回复之前，浏览器一直留给 Agent；30 分钟没有回复会自动收回。', 'Finish it yourself in that window, then tell the Agent in the chat to go on. The Agent never enters codes, passwords, or CAPTCHAs. The browser stays with the Agent until you reply; after 30 minutes with no reply it is taken back.')}</div>
              <Button size="compact" variant="ghost" className="-ml-2 mt-1 text-cyan-ink" onClick={proto.on('open-chat')}><MessageSquare />{t('回到会话', 'Back to the chat')}</Button>
            </Note>
          )}
          <div className="flex flex-col gap-1.5">
            <SectionLabel>{t('交给 Agent 的标签页', 'Tabs the Agent has')}</SectionLabel>
            {proto.tabs ? proto.tabs.map((tab) => <ThisTab key={tab.origin} title={tab.title} origin={tab.origin} tag={tab.popup ? t('弹出窗口', 'Pop-up') : undefined} />) : (
              <>
                <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} />
                <ThisTab title={t('登录 · Example Accounts', 'Sign in · Example Accounts')} origin="https://accounts.example.test/oauth" tag={t('弹出窗口', 'Pop-up')} />
              </>
            )}
          </div>
          {state !== 'your-turn' && proto.downloaded && (
            <div className="flex items-center gap-2 text-xs text-muted">
              <Download className="size-3.5 shrink-0" />
              <span className="truncate">{t('已下载到这台电脑：invoice-2026-11.pdf', 'Downloaded to this computer: invoice-2026-11.pdf')}</span>
            </div>
          )}
          <p className="text-xs leading-5 text-muted">{t('不限时。Agent 做完会交还，你随时可以收回。', 'No time limit. The Agent hands it back when done, and you can take it back any time.')}</p>
          <Button variant="outline" className="w-full" onClick={proto.on('take-back-popup', lease.id)}><Undo2 className="size-4" />{t('收回', 'Take back')}</Button>
          <p className="text-2xs leading-4 text-muted">{t('关掉这些标签页、点 Chrome 调试提示上的「取消」，也会收回。', 'Closing these tabs, or Cancel on Chrome’s debugging bar, also takes it back.')}</p>
          {state === 'active-waiting' && stillWaiting(lease)}
          {inUseInstances(lease)}
        </Popup>
      );
    }

    case 'ended': {
      const reason = endReasonCopy(t)[proto.endReason ?? 4];
      // Closed tabs (3) or a closed Chrome (7) leave no tabs to keep.
      const tabsKept = ![3, 7].includes(proto.endReason ?? 4);
      return (
        <Popup>
          <div className="flex flex-col items-center gap-2 py-2 text-center">
            <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
            <div className="text-base font-semibold">{t('已收回', 'Taken back')}</div>
            <p className="text-xs leading-5 text-muted">{reason.popup}{tabsKept && t('标签页都还在你这里。', ' The tabs stay with you.')}</p>
          </div>
          <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-muted">
            {t(`${lease.session.zh} · ${lease.agent} · ${lease.instance.name} · ${proto.span.from}–${proto.span.to} · ${proto.span.steps} 步。会话里也记下了这次结束。`, `${lease.session.en} · ${lease.agent} · ${lease.instance.name} · ${proto.span.from}–${proto.span.to} · ${stepsEn(proto.span.steps)}. The chat records the end too.`)}
          </div>
          {waiting.length > 0 && <p className="text-center text-2xs leading-4 text-muted">{t(`还有 ${waiting.length} 个请求在等，再点开扩展就能回应。`, `${waiting.length} more ${waiting.length === 1 ? 'request is' : 'requests are'} waiting; open the extension again to answer.`)}</p>}
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );
    }

    case 'restored':
      return (
        <Popup>
          <Note tone="warning" icon={<RefreshCw className="size-3.5" />}>
            <div className="font-medium">{t('Chrome 关闭时，上次交出已经结束', 'The last hand-over ended when Chrome closed')}</div>
            <div className="mt-0.5 text-muted">{t('Chrome 恢复了上次交给 Agent 的标签页，但它们没有交给任何会话。Agent 要重新请求，你再点一下才会开始。', 'Chrome restored the tabs the Agent had last time, but they are not handed to any chat. An Agent has to ask again, and nothing starts until you click.')}</div>
          </Note>
          <SectionLabel>{t('已连接的实例', 'Connected instances')}</SectionLabel>
          <List>
            <InstanceRow instance={MAX} status="online" />
            <InstanceRow instance={ORG} status="online" />
          </List>
        </Popup>
      );

    case 'blocked':
      return (
        <Popup>
          <div className="flex size-10 items-center justify-center rounded-xl bg-gold-soft text-gold-ink"><ShieldAlert className="size-5" /></div>
          <Title sub={t('这个 Chrome 由你的组织管理，策略不允许扩展使用调试权限，所以 Agent 不能操作这里的标签页。已连接的实例会把这个浏览器显示为「被组织策略限制」。', 'Your organization manages this Chrome, and its policy does not let extensions use the debugger, so Agents cannot work in its tabs. Connected instances show this browser as “Blocked by your organization”.')}>
            {t('被组织策略限制', 'Blocked by your organization')}
          </Title>
          <Note>{t('需要的话，请 IT 管理员允许 Avibe 扩展，或者用一个不受管理的 Chrome 个人资料。', 'If you need it, ask your IT admin to allow the Avibe extension, or use a Chrome profile your organization does not manage.')}</Note>
        </Popup>
      );

    case 'update':
      return (
        <Popup>
          <Note tone="warning" icon={<TriangleAlert className="size-3.5" />}>
            <div className="font-medium">{t('扩展需要更新', 'The extension needs an update')}</div>
            <div className="mt-0.5 text-muted">{(() => {
              const names = [MAX, ORG].filter((each) => extOld.includes(each.id)).map((each) => each.name).join(t('、', ' and '));
              return t(`${names} 用的版本比这个扩展新。更新前，这个实例的 Agent 请求不到标签页。`, `${names} runs a newer version than this extension. Until you update, its Agents cannot ask for a tab.`);
            })()}</div>
          </Note>
          <Button variant="default" className="w-full" onClick={proto.on('update')}><RefreshCw className="size-4" />{t('更新扩展', 'Update the extension')}</Button>
          <SectionLabel>{t('已连接的实例', 'Connected instances')}</SectionLabel>
          <List>
            {[MAX, ORG].filter((each) => linked.includes(each.id)).map((each) => (
              <InstanceRow key={each.id} instance={each} status={updateAvibe.includes(each.id) ? 'update-instance' : 'online'} />
            ))}
          </List>
          {updateAvibe.length > 0 && <p className="text-2xs leading-4 text-muted">{t('Max 的 Avibe 版本比扩展旧：在那台电脑上更新 Avibe 后就能用。', 'Max runs an older Avibe than this extension: update Avibe on that computer and it works again.')}</p>}
        </Popup>
      );

    case 'unsupported':
      return (
        <Popup signedIn={false}>
          <div className="flex size-10 items-center justify-center rounded-xl bg-field text-muted"><Ban className="size-5" /></div>
          <Title sub={t('这是 Microsoft Edge。Avibe 扩展要装在 Chrome 里：请在 Chrome 安装它，再登录。', 'This is Microsoft Edge. The Avibe extension works in Chrome: install it in Chrome and sign in there.')}>
            {t('Avibe 扩展只能装在 Chrome 上', 'The Avibe extension works in Chrome')}
          </Title>
        </Popup>
      );
  }
}

/** The connection security line (owner, 2026-12-10: application-layer end-to-end encryption, with
 *  instance keys the account service signs and the extension pins). It promises page content only,
 *  and only toward the instance a tab is handed to: the network still sees that a connection exists. */
function SecurityLine() {
  const t = useDraft();
  return (
    <div className="flex items-start gap-2 text-2xs leading-4 text-muted">
      <Lock className="mt-px size-3 shrink-0" />
      <span>{t('页面内容会加密传到你交出标签页的那个实例。Agent 读到的内容，可能会发给它用的 AI 模型服务。', 'Page content is encrypted on its way to the instance. What the Agent reads there can go to the AI model service it uses.')}</span>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Chat: the tab request card                                          */
/* ------------------------------------------------------------------ */

/** The card's line for the group: the first site, and how many tabs. */
function tabsText(t: T, tabs?: { origin: string }[]): string {
  if (!tabs) return t('billing.example.test 等 2 个标签页', 'billing.example.test and 1 more tab');
  const host = tabs[0] ? hostOf(tabs[0].origin) : 'billing.example.test';
  return tabs.length > 1 ? t(`${host} 等 ${tabs.length} 个标签页`, `${host} and ${tabs.length - 1} more`) : host;
}

export type TabCardState =
  | 'waiting'
  | 'expiring'
  | 'active'
  | 'ended'
  | 'cancelled'
  | 'declined'
  | 'expired'
  | 'no-browser'
  | 'connected'
  | 'offline'
  | 'busy'
  | 'update'
  | 'blocked';

/** The card the instance writes into the chat when an Agent asks for a tab (like the Health request
 *  card): one per request, it follows the request and then the lease to its end. Its expiry is the
 *  request's own (`TabRequest.expiresAt`), the same time the popup shows. */
export function TabRequestCard({ state, request = REQUEST_MAX, cause, old = 'extension' }: {
  state: TabCardState;
  request?: TabRequest;
  /** Why a request was cancelled when the chat did not cancel it. */
  cause?: RequestCause;
  /** Which side of a version mismatch is behind. */
  old?: 'extension' | 'instance';
}) {
  const t = useDraft();
  const proto = usePrototype();
  const reason = endReasonCopy(t)[proto.endReason ?? 0];
  const badge: Record<TabCardState, { variant: 'info' | 'success' | 'secondary' | 'warning'; text: string }> = {
    waiting: { variant: 'info', text: t('等你交出', 'Waiting for you') },
    expiring: { variant: 'info', text: t('等你交出', 'Waiting for you') },
    active: { variant: 'success', text: t('使用中', 'In use') },
    ended: { variant: 'secondary', text: t('已收回', 'Taken back') },
    cancelled: { variant: 'secondary', text: t('已取消', 'Cancelled') },
    declined: { variant: 'secondary', text: t('已拒绝', 'Declined') },
    expired: { variant: 'secondary', text: t('已过期', 'Expired') },
    'no-browser': { variant: 'info', text: t('需要 Chrome', 'Needs Chrome') },
    connected: { variant: 'success', text: t('已连接', 'Connected') },
    offline: { variant: 'warning', text: t('浏览器不在线', 'Browser offline') },
    busy: { variant: 'warning', text: t('浏览器在用', 'Browser in use') },
    update: { variant: 'warning', text: t('需要更新', 'Update needed') },
    blocked: { variant: 'warning', text: t('被组织策略限制', 'Blocked by organization') },
  };
  const main: Partial<Record<TabCardState, string>> = {
    active: tabsText(t, proto.tabs),
    ended: tabsText(t, proto.tabs),
    'no-browser': t('这件事需要用你的 Chrome', 'This needs your Chrome'),
  };
  const note: Record<TabCardState, ReactNode> = {
    waiting: t(`在 Chrome 打开要交出的标签页，点 Avibe 扩展图标，选「交出这个标签页」。${request.expiresAt} 前有效。`, `In Chrome, open the tab to hand over, click the Avibe extension icon, and choose “Hand over this tab”. Valid until ${request.expiresAt}.`),
    expiring: <span className="font-medium text-gold-ink">{t(`还剩 ${request.expiringIn ?? 1} 分钟：${request.expiresAt} 前没有交出，请求就过期。`, `${request.expiringIn ?? 1} min left: the request expires at ${request.expiresAt} unless you hand over a tab.`)}</span>,
    active: t(`${proto.since} 交出 · 不限时 · Agent 做完会交还，你随时可以收回`, `Handed over at ${proto.since} · no time limit · the Agent hands it back when done; take it back any time`),
    ended: t(`${reason.short} · ${proto.span.from}–${proto.span.to} · ${proto.span.steps} 步`, `${reason.short} · ${proto.span.from}–${proto.span.to} · ${stepsEn(proto.span.steps)}`),
    cancelled: cause === 'disconnected'
      ? t('浏览器已断开，请求随即取消，什么也没交出。', 'The browser was disconnected, so the request was cancelled; nothing was handed over.')
      : cause === 'offline'
        ? t('浏览器或实例不在线了，请求随即取消，什么也没交出；不会排队等它回来。', 'The browser or the instance went offline, so the request was cancelled; nothing was handed over and nothing waits for it to return.')
        : cause === 'direct'
          ? t('这个会话改为免确认使用浏览器，请求随即取消，不用再交出。', 'This chat now uses the browser without asking, so the request was cancelled; there is nothing to hand over.')
        : cause === 'update'
          ? t('版本需要更新，请求随即取消，什么也没交出。更新后再让 Agent 试一次。', 'A version needs updating, so the request was cancelled; nothing was handed over. Ask the Agent again after the update.')
          : t('请求已取消，什么也没交出。之后在 Chrome 里点这个请求不会生效。', 'The request was cancelled and nothing was handed over. Clicking it in Chrome afterwards has no effect.'),
    declined: t('你在 Chrome 里拒绝了这次请求。', 'You declined this request in Chrome.'),
    expired: t(`${request.expiresAt} 前没有交出，请求已过期。`, `Nothing was handed over by ${request.expiresAt}; the request expired.`),
    'no-browser': t('在 Chrome 安装 Avibe 扩展，登录并连接后，Agent 接着做。', 'Install the Avibe extension in Chrome, sign in, and connect; the Agent then carries on.'),
    connected: t(`Avibe 扩展已连接到 ${MAX.name}，Agent 接着做。`, `The Avibe extension is connected to ${MAX.name}; the Agent carries on.`),
    offline: t('Chrome 没有打开、扩展没连上，或者那台电脑在睡眠。这次请求没有发出，也不排队等待；浏览器回来后让 Agent 再试。', 'Chrome is not open, the extension is not connected, or that computer is asleep. The request was not sent and is not queued; ask the Agent again once the browser is back.'),
    busy: t('另一个会话正在用这个浏览器。那边收回后，你才能在 Chrome 里交出。', 'Another chat is using this browser. You can hand over a tab once that one is taken back.'),
    update: old === 'instance'
      ? t('这个实例的 Avibe 比扩展旧，更新 Avibe 后再试。', 'This instance runs an older Avibe than the extension. Update Avibe, then try again.')
      : t('那台电脑上的 Avibe 扩展版本太旧，在 Chrome 里更新扩展后再试。', 'The Avibe extension on that computer is too old. Update it in Chrome, then try again.'),
    blocked: t('那台电脑的 Chrome 由组织管理，策略不允许扩展使用调试权限。', 'Chrome on that computer is managed, and its policy does not allow the debugger permission.'),
  };
  const action: Partial<Record<TabCardState, ReactNode>> = {
    waiting: <Button size="compact" variant="ghost" onClick={proto.on('cancel-request', request.id)}>{t('取消请求', 'Cancel request')}</Button>,
    expiring: <Button size="compact" variant="ghost" onClick={proto.on('cancel-request', request.id)}>{t('取消请求', 'Cancel request')}</Button>,
    active: <Button size="compact" variant="outline" onClick={proto.on('take-back-chat', request.id)}><Undo2 />{t('收回', 'Take back')}</Button>,
    'no-browser': <Button size="compact" variant="brand" onClick={proto.on('install')}>{t('安装 Avibe 扩展', 'Install the Avibe extension')}</Button>,
  };
  const live = state === 'waiting' || state === 'expiring' || state === 'active' || state === 'no-browser';
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className={cn('flex size-9 shrink-0 items-center justify-center rounded-lg', live ? 'bg-cyan-soft text-cyan-ink' : 'bg-field text-muted')}>
        {state === 'offline' ? <WifiOff className="size-4" /> : state === 'blocked' ? <ShieldAlert className="size-4" /> : state === 'connected' ? <Check className="size-4" /> : <AppWindow className="size-4" />}
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t('浏览器标签页', 'Browser tab')}</span>
          <Badge variant={badge[state].variant}>{badge[state].text}</Badge>
        </div>
        <span className="text-health-metric font-semibold text-foreground">{main[state] ?? BROWSER}</span>
        <span className="text-xs leading-5 text-muted">{note[state]}</span>
        {(state === 'waiting' || state === 'expiring') && (
          <span className="text-xs leading-5 text-muted">
            {t('不在电脑前？', 'Away from the computer? ')}
            <button type="button" className="font-medium text-primary-ink underline-offset-4 hover:underline" onClick={proto.on('open-direct-setting')}>{t('在「设置 › 设备」里打开免确认', 'Turn on use without asking in Settings › Devices')}</button>
            {t('，Agent 会自己新开标签页。', ', and the Agent opens its own tabs.')}
          </span>
        )}
      </div>
      {action[state]}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Chat: records the instance writes while the browser is handed over  */
/* ------------------------------------------------------------------ */

type Mark = 'signIn' | 'payment' | 'firstVisit' | 'popup';

/** One step of a hand-over: a tool call with its device, site and target, or a narration line (a stop
 *  for you, your reply). Drawn as rows of the shipped Activity panel (ui/design: chat/agent-activity). */
type Step = { tool?: string; target?: string; site?: string; marks?: Mark[]; say?: string };

/** The steps of one hand-over, as the instance recorded them (the Agent cannot write these), drawn in
 *  the shipped Activity panel (ActivityChip; ActivityCard while it is still going) so it reads like
 *  every other piece of work in the chat: header with the step count and time, Tools, close and fold;
 *  one row per step with its action, device, site and target. A reply of yours starts a new segment
 *  of the same record, never a second record. */
export function BrowserStepsRecord({ variant = 'steps', count, direct = false, live = false, durationMs }: {
  /** `lease`: one hand-over that downloads the invoice and then, after your reply, goes on to pay. */
  variant?: 'steps' | 'payment' | 'lease';
  /** Only the first `count` steps, as they arrive. */
  count?: number;
  /** The Agent opened its own new tabs (use without asking). */
  direct?: boolean;
  /** Still going: the live card with its running clock. */
  live?: boolean;
  /** How long the settled hand-over ran, so the panel matches the end record. */
  durationMs?: number;
}) {
  const t = useDraft();
  const proto = usePrototype();
  // The panel's × turns Agent Activity off, as in the shipped chat.
  const disableActivity = proto.on('activity-off') ?? (() => undefined);
  const [expanded, setExpanded] = useState(true);
  const [tools, setTools] = useState(true);
  const markText: Record<Mark, string> = {
    signIn: t('登录页', 'sign-in page'), payment: t('付款页', 'payment page'), firstVisit: t('首次访问', 'first visit'), popup: t('弹出窗口', 'pop-up'),
  };
  const invoice: Step[] = [
    { tool: 'browser.snapshot', site: 'billing.example.test', target: t('发票列表', 'Invoice list') },
    { tool: 'browser.click', site: 'billing.example.test', target: t('「11 月」', '“November”') },
    { tool: 'browser.open', site: 'accounts.example.test', target: t('登录弹出窗口', 'Sign-in pop-up'), marks: ['popup', 'signIn', 'firstVisit'] },
    { say: t('停下：两步验证要你来完成。', 'Stopped: the two-step verification is yours to finish.') },
    { say: t('你回复「好了，继续」。', 'You replied “done, go on”.') },
    { tool: 'browser.download', site: 'billing.example.test', target: 'invoice-2026-11.pdf · 284 KB' },
  ];
  const yearly: Step = { say: t('你回复「顺便改成年付」。', 'You replied “switch to yearly while you are there”.') };
  const payment: Step[] = [
    { tool: 'browser.open', site: 'billing.example.test', target: t('套餐页', 'Plan page') },
    { tool: 'browser.click', site: 'billing.example.test', target: t('「升级到年付」', '“Switch to yearly”') },
    { tool: 'browser.open', site: 'pay.example.test', target: t('结账页 · 没有提交', 'Checkout · nothing submitted'), marks: ['payment', 'firstVisit'] },
    { say: t('停下：付款要你来完成，结账页留着。', 'Stopped: the payment is yours to finish; checkout is left open.') },
    { say: t('你回复「付好了」。', 'You replied “paid”.') },
    { tool: 'browser.snapshot', site: 'pay.example.test', target: t('付款结果 · 订单 A-2291', 'Payment result · order A-2291') },
  ];
  const steps = variant === 'payment' ? payment : variant === 'lease' ? [...invoice, yearly, ...payment] : invoice;
  const shown = steps.slice(0, count ?? steps.length);
  const opening = direct
    ? t(`免确认：在 ${BROWSER} 新开标签页，先看发票列表。`, `Without asking: opened a new tab in ${BROWSER}; checking the invoice list first.`)
    : t(`收到 ${BROWSER} 交出的标签页，先看发票列表。`, `Received the tab handed over in ${BROWSER}; checking the invoice list first.`);
  const at = (index: number) => new Date(Date.UTC(2026, 11, 11, 3, 2, index * 6)).toISOString();
  const row = (index: number, kind: ActivityRow['kind'], text: string): ActivityRow => ({ id: `browser-step-${index}`, kind, text, created_at: at(index) });
  const rows: ActivityRow[] = [
    row(0, 'assistant', opening),
    ...shown.map((step, index) => step.tool
      ? row(index + 1, 'tool_call', `\`${step.tool}\` \`${JSON.stringify({
        [t('设备', 'device')]: BROWSER,
        [t('站点', 'site')]: step.site,
        [t('目标', 'target')]: step.target,
        ...(step.marks ? { [t('标记', 'marks')]: step.marks.map((mark) => markText[mark]).join(' · ') } : {}),
      })}\``)
      : row(index + 1, 'assistant', step.say ?? '')),
    ...(variant !== 'steps' && shown.length === steps.length
      ? [row(steps.length + 1, 'assistant', t('付款是你自己完成的，Agent 没有提交。扣款以商家和银行的记录为准。', 'You made the payment yourself; the Agent submitted nothing. The merchant’s and bank’s records decide whether it was charged.'))]
      : []),
  ];
  const counted = shown.filter((step) => step.tool).length;
  if (live) {
    return <ActivityCard rows={rows} startedAtMs={null} expanded={expanded} onToggleExpanded={() => setExpanded((open) => !open)} showToolCalls={tools} onToggleTools={() => setTools((on) => !on)} onDisableActivity={disableActivity} />;
  }
  return (
    <ActivityChip
      group={{ id: 'browser-lease', anchorMessageId: null, anchorPosition: 'after', open: false, status: 'done', steps: counted, durationMs: durationMs ?? counted * 6_000, rows }}
      expanded={expanded}
      loading={false}
      onToggleGroup={() => setExpanded((open) => !open)}
      showToolCalls={tools}
      onToggleTools={() => setTools((on) => !on)}
      onDisableActivity={disableActivity}
    />
  );
}

/** The system row that closes a lease in the chat, written by the instance from the same end event
 *  that turns the card to “Taken back”. */
export function LeaseEndRecord({ reason: index, steps = 14, from = '11:02', to = '11:31' }: { reason?: number; steps?: number; from?: string; to?: string }) {
  const t = useDraft();
  const proto = usePrototype();
  const reason = endReasonCopy(t)[index ?? proto.endReason ?? 0];
  return (
    <div className="flex items-start gap-3 px-1 text-xs leading-5 text-muted">
      <span className="mt-0.5 shrink-0">{reason.icon}</span>
      <div className="min-w-0 flex-1">
        <span className="text-foreground">{reason.chat}</span>
        <span className="ml-1.5">{t(`${from}–${to} · ${steps} 步`, `${from}–${to} · ${stepsEn(steps)}`)}</span>
      </div>
      <span className="shrink-0 font-mono text-2xs">{to}</span>
    </div>
  );
}

/** The Agent stopped at a sign-in, two-step check, or CAPTCHA: the instance tells you, not the Agent. */
export function YourTurnRecord({ kind = 'verify' }: { kind?: 'verify' | 'payment' }) {
  const t = useDraft();
  return (
    <div className="flex items-start gap-3 rounded-xl border border-cyan/40 bg-cyan-soft px-3.5 py-3">
      <Hand className="mt-0.5 size-4 shrink-0 text-cyan-ink" />
      <div className="min-w-0 flex-1 text-xs leading-5">
        {kind === 'payment' ? (
          <>
            <div className="font-medium text-foreground">{t('需要你来完成：pay.example.test 的付款（¥12,960）', 'Yours to finish: the payment on pay.example.test (¥12,960)')}</div>
            <div className="text-muted">{t('结账页在 Chrome 里开着。付款、改密码和两步验证必须你在场，Agent 不会提交。付好后在这里回复，Agent 再继续；30 分钟没有回复，浏览器会自动收回。', 'Checkout is left open in Chrome. Payments, password changes, and two-step verification need you there; the Agent never submits them. Reply here when done and the Agent goes on; with no reply for 30 minutes, the browser is taken back.')}</div>
          </>
        ) : (
          <>
            <div className="font-medium text-foreground">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
            <div className="text-muted">{t('在 Chrome 的弹出窗口里自己完成，然后在这里回复，Agent 再继续；30 分钟没有回复，浏览器会自动收回。Agent 不输入密码、验证码或人机验证。', 'Finish it yourself in the pop-up in Chrome, then reply here and the Agent goes on; with no reply for 30 minutes, the browser is taken back. Agents never enter passwords, codes, or CAPTCHAs.')}</div>
          </>
        )}
      </div>
    </div>
  );
}

/** A download landed on the user's own device, never on the instance. */
export function DownloadRecord() {
  const t = useDraft();
  return (
    <div className="flex items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-muted"><Download className="size-4" /></div>
      <div className="min-w-0 flex-1 text-xs leading-5">
        <div className="font-medium text-foreground">invoice-2026-11.pdf · 284 KB</div>
        <div className="text-muted">{t(`已下载到 ${BROWSER} 的「下载」文件夹。文件留在那台电脑上，没有传到实例。`, `Saved to Downloads on ${BROWSER}. The file stays on that computer; it was not sent to the instance.`)}</div>
      </div>
    </div>
  );
}

/** The live hand-over above the composer while this chat holds the browser. No time limit (owner,
 *  2026-12-10 15:12): it ends when the Agent finishes or someone takes it back. */
export function LeaseBar({ direct = false }: { direct?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  const count = proto.tabs?.length ?? 2;
  return (
    <div className="mx-auto flex w-fit max-w-full items-center gap-2.5 rounded-full border border-edge bg-background py-1.5 pl-3.5 pr-1.5 shadow-elevation-1">
      <StatusDot tone="running" />
      {direct ? <Zap className="size-3.5 shrink-0 text-gold-ink" /> : <Globe className="size-3.5 shrink-0 text-mint-ink" />}
      <span className="min-w-0 truncate text-xs text-foreground">
        {direct
          ? t(`${BROWSER} · 免确认 · ${count} 个标签页`, `${BROWSER} · without asking · ${count} ${count === 1 ? 'tab' : 'tabs'}`)
          : t(`${BROWSER} · ${count} 个标签页`, `${BROWSER} · ${count} ${count === 1 ? 'tab' : 'tabs'}`)}
      </span>
      <Button size="2xs" variant="ghost" className="rounded-full text-muted" onClick={proto.on('take-back-chat', proto.active.id)}>{t('收回', 'Take back')}</Button>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* How a hand-over ends: the extension's line and the chat's record    */
/* ------------------------------------------------------------------ */

export function EndReasons() {
  const t = useDraft();
  const reasons = endReasonCopy(t);
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface">
      <div className="grid grid-cols-(--browser-end-reasons-columns) gap-3 border-b border-border bg-field px-3.5 py-2 text-2xs font-medium uppercase tracking-wide text-muted">
        <span />
        <span>{t('扩展里', 'In the extension')}</span>
        <span>{t('会话记录里（卡片摘要）', 'In the chat record (card summary)')}</span>
      </div>
      {reasons.map((reason, index) => (
        <div key={index} className="grid grid-cols-(--browser-end-reasons-columns) items-start gap-3 border-b border-border px-3.5 py-2.5 text-xs leading-5 last:border-b-0">
          <span className="mt-0.5 text-muted">{reason.icon}</span>
          <span className="text-foreground">{reason.popup}{reason.only && <span className="mt-0.5 block text-2xs text-muted">{t('只在免确认时', 'Only when using without asking')}</span>}</span>
          <span className="text-muted">{reason.chat}<span className="mt-0.5 block text-2xs">{t(`卡片：${reason.short}`, `Card: ${reason.short}`)}</span></span>
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Settings › Devices: what the shipped detail cannot say yet          */
/* ------------------------------------------------------------------ */

/** The two rows the shipped device detail lacks for a browser, drawn inside it through
 *  `DevicesPageView`'s `proposal.detailFunctions`, with the detail's own row spacing: the "Browser tabs"
 *  capability with the hand-over in progress and Take back, and the "use without asking" switch
 *  (the same one as in the popup). */
export function BrowserDetailFunctions({ inUse = true, direct = false, confirm = false }: { inUse?: boolean; direct?: boolean; /** A frame draws the risk confirmation open. */ confirm?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  // Turning it on here explains the same risks first, as the popup does.
  const [confirming, setConfirming] = useState(confirm);
  return (
    <>
      <div className="px-6 py-2.5 max-md:px-5">
        <div className="flex items-center gap-3">
          <AppWindow className="size-4 shrink-0 text-muted" />
          <div className="min-w-0 flex-1">
            <div className="text-device-row font-medium text-foreground">{t('浏览器标签页', 'Browser tabs')}</div>
            <div className="text-device-meta leading-relaxed text-muted">
              {inUse
                ? t('「整理 11 月报销」· Vibey 正在使用 · 2 个标签页', '“November expenses” · Vibey is using it · 2 tabs')
                : t('Agent 请求后，你在 Chrome 里交出标签页才会使用', 'Used only after an Agent asks and you hand over a tab in Chrome')}
            </div>
          </div>
          {inUse ? <Button size="compact" variant="outline"><Undo2 />{t('收回', 'Take back')}</Button> : <span className="shrink-0 text-device-body text-muted">{t('空闲', 'Idle')}</span>}
        </div>
      </div>
      <div className="px-6 py-2.5 max-md:px-5">
        <div className="flex items-center gap-3">
          <Zap className={cn('size-4 shrink-0', direct ? 'text-gold-ink' : 'text-muted')} />
          <div className="min-w-0 flex-1">
            <div className="text-device-row font-medium text-foreground">{t('免确认使用这个浏览器', 'Use this browser without asking')}</div>
            <div className="text-device-meta leading-relaxed text-muted">
              {direct
                ? t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点；付款、改密码、两步验证会停下等你。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click; it stops for payments, password changes, and two-step verification.')
                : t('关闭：Agent 只能请你交出已打开的标签页。', 'Off: Agents can only ask you to hand over a tab you have open.')}
            </div>
          </div>
          <ToggleSwitch enabled={direct || confirming} onClick={direct ? proto.on('direct-off') ?? (() => undefined) : () => setConfirming((open) => !open)} label={t('免确认使用这个浏览器', 'Use this browser without asking')} />
        </div>
        {confirming && !direct && (
          <div className="ml-7 mt-3 flex flex-col gap-3 rounded-lg border border-gold/40 bg-gold-soft px-3 py-3">
            <div className="text-xs font-medium text-foreground">{t('免确认使用这个浏览器？', 'Use this browser without asking?')}</div>
            <DirectRisks />
            <div className="flex gap-2">
              <Button size="sm" variant="brand-gold" onClick={() => { setConfirming(false); proto.on('direct-confirm')?.(); }}>{t('打开免确认', 'Turn on')}</Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirming(false)}>{t('取消', 'Cancel')}</Button>
            </div>
          </div>
        )}
      </div>
    </>
  );
}

/** The last row of Settings › Computer Use when Chrome with the extension runs on this same Mac
 *  (owner, 2026-12-10 15:20): a link to the browser's detail, never a second switch. */
export function ComputerUseBrowserLink({ direct }: { direct: boolean }) {
  const t = useDraft();
  return (
    <button type="button" className="flex w-full items-center gap-3 rounded-xl border border-edge bg-surface px-5 py-3 text-left text-device-row text-foreground hover:bg-field/60">
      <Globe className="size-4 shrink-0 text-muted" />
      <span className="min-w-0 flex-1">
        {t('这台电脑上的 Chrome：', 'Chrome on this computer: ')}
        <span className={direct ? 'font-medium text-gold-ink' : 'text-muted'}>{direct ? t('已开启免确认使用', 'use without asking is on') : t('未开启', 'use without asking is off')}</span>
      </span>
      <ArrowRight className="size-4 shrink-0 text-muted" />
    </button>
  );
}

/** Chrome's toolbar icon (decided 2026-12-10 15:18): one dot while a request can be answered here;
 *  no count, instance, or chat, and no system notification. */
export function ToolbarIcon({ dot }: { dot: boolean }) {
  const t = useDraft();
  return (
    <div className="flex items-center gap-2 rounded-full bg-field px-3 py-1.5">
      <span className="min-w-0 flex-1 truncate font-mono text-xs text-muted">https://billing.example.test/invoices</span>
      <span className="relative rounded-md p-1" aria-label={dot ? t('Avibe：有请求可以回应', 'Avibe: a request can be answered') : 'Avibe'}>
        <img src={logo} alt="" className="size-5 rounded" />
        {dot && <span className="absolute right-0.5 top-0.5 size-2 rounded-full bg-cyan ring-2 ring-field" />}
      </span>
    </div>
  );
}

/** The body of the proposed "Browser" option in the shipped 「添加设备」, drawn inside it through
 *  `DevicesPageView`'s `proposal.addOption` (the second way in; the first is the chat card), laid out
 *  like the shipped "Another computer" option: a store button, three steps, and one note. */
export function AddBrowserBody() {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-5 md:flex-row md:items-start">
      <div className="flex shrink-0 flex-col gap-2">
        <Button variant="secondary" size="sm"><Download />{t('安装 Avibe 扩展', 'Install the Avibe extension')}</Button>
        <span className="text-center font-mono text-2xs text-muted">{t('Chrome 应用商店', 'Chrome Web Store')}</span>
      </div>
      <div className="min-w-0 flex-1">
        <ol className="flex list-decimal flex-col gap-1.5 pl-4 text-device-row leading-relaxed text-foreground">
          <li>{t('在要用的电脑上，给 Chrome 安装 Avibe 扩展。', 'On the computer you want to use, add the Avibe extension to Chrome.')}</li>
          <li>{t(`点扩展图标，用 ${ACCOUNT} 登录。`, `Click its icon and sign in as ${ACCOUNT}.`)}</li>
          <li>{t(`勾选 ${MAX.name}，点「连接所选」，它会出现在这个列表里。`, `Tick ${MAX.name} and press “Connect selected”; it appears in this list.`)}</li>
        </ol>
        <p className="mt-2.5 text-device-meta leading-relaxed text-muted">{t('需要电脑上的 Chrome；手机浏览器装不了扩展。', 'It needs Chrome on a computer; phone browsers cannot add extensions.')}</p>
      </div>
    </div>
  );
}
