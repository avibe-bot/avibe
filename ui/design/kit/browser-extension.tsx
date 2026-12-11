// Browser extension (#4862), design rounds 2–3: the extension's own popup, the tab request card in
// the chat, the records the instance writes into the chat while a browser is handed over, and the
// browser's detail in Settings › Devices. None of it exists yet. The popup is the extension's own
// interface (Chrome draws only its frame); it uses Avibe's tokens and primitives so it reads as Avibe.
// Every request shown names the instance, Session, and Agent it came from (`TabRequest`), so a view
// never shows one request's identity for another. Contract: docs/plans/device-browser-extension.md.
// Every name, address, and site here is made up (example.test, sample instances).
import type { ReactNode } from 'react';
import {
  AppWindow,
  Ban,
  Building2,
  Check,
  CreditCard,
  Download,
  Eye,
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
  Sparkles,
  Trash2,
  TriangleAlert,
  Undo2,
  ArrowRight,
  UserRound,
  UserRoundCog,
  WifiOff,
  X,
} from 'lucide-react';

import logo from '@/assets/logo.png';
import { StatusDot } from '@/components/SidebarStatusRow';
import { ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { SegmentedRadio } from '@/components/ui/segmented';
import { cn } from '@/lib/utils';

import {
  ACCOUNT,
  BROWSER,
  MAX,
  ORG,
  REQUEST_MAX,
  REQUEST_ORG,
  DIRECT_OTHER,
  DIRECT_USE,
  STUDIO,
  endReasonCopy,
  usePrototype,
  type Instance,
  type InstanceKind,
  type TabRequest,
  type Text,
} from './browser-extension-data';
import { useDraft } from './draft';

type T = ReturnType<typeof useDraft>;

const say = (t: T, text: Text) => t(text.zh, text.en);
const hostOf = (origin: string) => new URL(origin).host;

/* ------------------------------------------------------------------ */
/* Popup building blocks                                               */
/* ------------------------------------------------------------------ */

/** The popup as Chrome shows it under the toolbar icon: Chrome draws the frame, the extension the rest. */
function Popup({ children, footer, signedIn = true }: { children: ReactNode; footer?: ReactNode; signedIn?: boolean }) {
  return (
    <div className="flex min-h-full w-full flex-col bg-background text-foreground">
      <header className="flex items-center gap-2.5 border-b border-border px-4 py-3">
        <img src={logo} alt="" className="size-6 rounded-md" />
        <span className="text-sm font-semibold">Avibe</span>
        {signedIn && (
          <span className="ml-auto flex min-w-0 items-center gap-1.5 text-xs text-muted">
            <UserRound className="size-3.5 shrink-0" />
            <span className="truncate">{ACCOUNT}</span>
          </span>
        )}
      </header>
      <div className="flex flex-1 flex-col gap-4 px-4 py-4">{children}</div>
      {footer && <footer className="flex items-center gap-3 border-t border-border px-4 py-2.5 text-xs text-muted">{footer}</footer>}
    </div>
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
function InstanceRow({ instance, status = 'none', action, children, check }: { instance: Instance; status?: RowStatus; action?: ReactNode; children?: ReactNode; check?: { checked: boolean; onChange?: () => void } }) {
  const t = useDraft();
  return (
    <div className="flex items-center gap-3 px-3 py-2.5">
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

const footerLinks = (t: T, manage = true) => (
  <>
    {manage && <span>{t('管理实例', 'Manage instances')}</span>}
    <span className="ml-auto">{t('扩展 1.0.0', 'Extension 1.0.0')}</span>
  </>
);

/** "Let Agents use this browser directly" (owner, 2026-12-10 15:12/15:18): one standing switch per
 *  browser, off by default, the same in the popup, in Settings › Devices, and on the iPhone. */
function DirectUseRow({ on, compact = false }: { on: boolean; compact?: boolean }) {
  const t = useDraft();
  const proto = usePrototype();
  return (
    <div className={cn('flex items-start gap-3', compact ? '' : 'rounded-xl border border-edge bg-surface px-3 py-2.5')}>
      <Zap className={cn('mt-0.5 size-4 shrink-0', on ? 'text-gold-ink' : 'text-muted')} />
      <div className="min-w-0 flex-1">
        <div className="text-xs font-medium">{t('允许 Agent 免确认使用这个浏览器', 'Let Agents use this browser without asking')}</div>
        <div className="mt-0.5 text-2xs leading-4 text-muted">{t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time.')}</div>
      </div>
      <ToggleSwitch enabled={on} onClick={proto.on(on ? 'direct-off' : 'direct-on') ?? (() => undefined)} label={t('允许 Agent 免确认使用这个浏览器', 'Let Agents use this browser without asking')} />
    </div>
  );
}

/** What an Agent may do with a handed-over tab, said the same way wherever it is promised. */
function scopeCopy(t: T) {
  return t(
    '交出后：这个标签页归 Agent 用，Chrome 顶部会提示正在调试（点那里的「取消」也会收回）。Agent 可以在交出的页面上读取、截图、点击、输入和滚动，从这里打开新页面，把文件下载到这台电脑，包括已登录的网站；不能上传文件，也不能执行脚本。发送或删除前先在会话里问你；付款、改密码、两步验证，Agent 做到那一步就停下，页面留给你来完成。Agent 做完会交还，你随时可以收回。',
    'After you hand it over: the Agent uses this tab, and Chrome shows a debugging bar at the top (its Cancel also takes the tab back). On the pages you handed over the Agent can read, take screenshots, click, type, and scroll, open new pages from there, and download files to this computer, including on signed-in sites; it cannot upload files or run scripts. It asks in the chat before sending or deleting; at a payment, a password change, or two-step verification it stops and leaves the page for you to finish. The Agent hands it back when done, and you can take it back any time.',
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
  | 'manage'
  | 'manage-in-use'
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
export function ExtensionPopup({ state, active, pending, gone, direct, partial = false }: { state: PopupState; active?: TabRequest; pending?: TabRequest[]; gone?: TabRequest; direct?: boolean; partial?: boolean }) {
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

  switch (state) {
    case 'signed-out':
      return (
        <Popup signedIn={false} footer={footerLinks(t, false)}>
          <Title sub={t('Agent 在会话里请求，你在要交出的标签页上点一下，它才开始用这个浏览器。', 'An Agent asks in its chat. It uses this browser only after you click on the tab you hand over.')}>
            {t('让你的 Agent 使用这个浏览器', 'Let your Agents use this browser')}
          </Title>
          <ul className="flex flex-col gap-2 text-xs leading-5 text-muted">
            <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('只操作你交出的标签页，随时收回', 'It works only in the tabs you hand over, and you can take them back any time')}</li>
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
        <Popup footer={footerLinks(t)}>
          <Title sub={t('每个实例分别连接，一个没连上不影响另一个。', 'Each instance connects on its own; one failing does not affect the other.')}>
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
        <Popup footer={footerLinks(t, false)}>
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
        <Popup footer={footerLinks(t)}>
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
            {[MAX, ORG].map((instance) => {
              if (failed.includes(instance.id)) return <InstanceRow key={instance.id} instance={instance} status="failed" action={<Button size="compact" variant="outline" onClick={proto.on('retry', instance.id)}><RefreshCw />{t('重试', 'Retry')}</Button>} />;
              if (!linked.includes(instance.id)) return <InstanceRow key={instance.id} instance={instance} action={<Button size="compact" variant="default" onClick={proto.on('connect-one', instance.id)}>{t('连接', 'Connect')}</Button>} />;
              // A frame shows CoinSummer offline; in the prototype every connected instance is online.
              return <InstanceRow key={instance.id} instance={instance} status={!proto.driven && !partial && instance.id === ORG.id ? 'offline' : 'online'} />;
            })}
          </List>
        </Popup>
      );

    case 'direct-confirm':
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex size-10 items-center justify-center rounded-xl bg-gold-soft text-gold-ink"><Zap className="size-5" /></div>
          <Title sub={t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click each time.')}>
            {t('允许 Agent 免确认使用这个浏览器？', 'Let Agents use this browser without asking?')}
          </Title>
          <ul className="flex flex-col gap-2.5 text-xs leading-5">
            <li className="flex gap-2"><TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-gold-ink" /><span>{t('它会用你在网站上的登录身份；网页内容也可能误导它。', 'It uses your sign-ins on websites, and a web page can mislead it.')}</span></li>
            <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-muted" /><span className="text-muted">{t('付款、改密码、两步验证会停下等你；发送、删除会先问你。', 'It stops and waits for you at a payment, a password change, or two-step verification, and asks before sending or deleting.')}</span></li>
            <li className="flex gap-2"><Power className="mt-0.5 size-3.5 shrink-0 text-muted" /><span className="text-muted">{t('随时可以在这里或「设置 › 设备」关掉。', 'Turn it off any time, here or in Settings › Devices.')}</span></li>
          </ul>
          <div className="flex gap-2">
            <Button variant="brand-gold" className="flex-1" onClick={proto.on('direct-confirm')}>{t('打开免确认', 'Turn on')}</Button>
            <Button variant="ghost" onClick={proto.on('back')}>{t('取消', 'Cancel')}</Button>
          </div>
        </Popup>
      );

    case 'direct-active': {
      const user = active ?? (proto.driven ? proto.active : DIRECT_USE);
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="warning"><Zap className="size-3" />{t('Agent 正在使用 · 免确认', 'An Agent is using it · without asking')}</Badge>
            <span className="text-xs text-muted">{t('11:02 起', 'since 11:02')}</span>
          </div>
          <div>
            <div className="text-xs text-muted">{t('来自', 'From')}</div>
            <div className="mt-0.5 text-sm font-semibold">{say(t, user.session)}</div>
            <div className="mt-0.5 text-xs text-muted">{user.agent} · {user.instance.name} · <span className="font-mono text-2xs">{hostOf(user.instance.origin)}</span></div>
            {user.triggeredBy && <div className="mt-0.5 text-xs text-muted">{t(`${user.triggeredBy.zh} 在群里让 ${user.agent} 用的 · 你在会话里允许了这一次`, `${user.triggeredBy.en} asked ${user.agent} in a group · you allowed it once in the chat`)}</div>}
          </div>
          <div className="flex flex-col gap-1.5">
            <SectionLabel>{t('Agent 新开的标签页', 'Tabs the Agent opened')}</SectionLabel>
            {proto.tabs ? proto.tabs.map((tab) => <ThisTab key={tab.origin} title={tab.title} origin={tab.origin} />) : <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} />}
          </div>
          <p className="text-xs leading-5 text-muted">{t('你自己打开的标签页不在里面。Agent 做完会自动交还。', 'Tabs you opened yourself are not included. It is handed back when the Agent is done.')}</p>
          <Button variant="outline" className="w-full" onClick={proto.on('take-back-popup', user.id)}><Undo2 className="size-4" />{t('停止并收回', 'Stop and take back')}</Button>
          <DirectUseRow on compact />
        </Popup>
      );
    }

    case 'manage':
    case 'manage-in-use': {
      const holder = state === 'manage-in-use' ? lease : undefined;
      const row = (instance: Instance, status: RowStatus) => {
        const holding = holder?.instance.id === instance.id;
        return (
          <InstanceRow
            key={instance.id}
            instance={instance}
            status={status}
            action={<Button size="compact" variant="outline" onClick={proto.on('disconnect', instance.id)}>{holding ? t('断开并收回', 'Disconnect') : t('断开', 'Disconnect')}</Button>}
          >
            {holding && holder && (
              <div className="mt-1.5 rounded-md bg-cyan-soft px-2 py-1 text-2xs leading-4 text-foreground">
                <span className="font-medium text-cyan-ink">{t('正在使用这个浏览器', 'Using this browser')}</span>
                {` · ${say(t, holder.session)} · ${holder.agent}`}
              </div>
            )}
          </InstanceRow>
        );
      };
      return (
        <Popup footer={footerLinks(t, false)}>
          <Title sub={t('断开后，那个实例删除这个浏览器的连接，它的 Agent 再也请求不到。其他实例不受影响。', 'Disconnecting deletes this browser’s link on that instance; its Agents can no longer ask. Other instances are not affected.')}>{t('管理实例', 'Manage instances')}</Title>
          <List>
            {row(MAX, 'online')}
            {row(ORG, state === 'manage-in-use' ? 'online' : 'offline')}
            <InstanceRow instance={STUDIO} action={<Button size="compact" variant="default" onClick={proto.on('connect-new')}>{t('连接', 'Connect')}</Button>} />
          </List>
          {holder && <p className="text-2xs leading-4 text-muted">{t(`断开 ${holder.instance.name} 会先收回正在进行的交出，标签页留在你这里。`, `Disconnecting ${holder.instance.name} first takes back the hand-over in progress; the tabs stay with you.`)}</p>}
          <div className="flex flex-col">
            <Button variant="ghost" className="justify-start gap-2 text-muted" onClick={proto.on('switch-account')}><UserRoundCog className="size-4" />{t('换一个账号', 'Use another account')}</Button>
            <Button variant="ghost" className="justify-start gap-2 text-muted" onClick={proto.on('sign-out')}><LogOut className="size-4" />{t('退出账号并断开全部实例', 'Sign out and disconnect all')}</Button>
          </div>
        </Popup>
      );
    }

    case 'switch-account':
      return (
        <Popup footer={footerLinks(t, false)}>
          <Title sub={t(`现在登录的是 ${ACCOUNT}。换账号会先退出它：这个浏览器和 2 个已连接实例的连接都删掉，正在进行的交出随即收回。`, `You are signed in as ${ACCOUNT}. Switching signs it out first: this browser’s links to its 2 connected instances are deleted, and a hand-over in progress is taken back.`)}>
            {t('换一个账号？', 'Use another account?')}
          </Title>
          <Note>{t('新账号登录后会列出它的实例，你再逐个确认连接；旧账号的实例不会带过去。', 'After you sign in, the new account’s instances are listed for you to confirm one by one; nothing carries over from the old account.')}</Note>
          <div className="flex gap-2">
            <Button variant="default" className="flex-1" onClick={proto.on('switch-account-confirm')}>{t('退出并换账号', 'Sign out and switch')}</Button>
            <Button variant="ghost" onClick={proto.on('back')}>{t('取消', 'Cancel')}</Button>
          </div>
        </Popup>
      );

    case 'request':
    case 'two-requests': {
      if (waiting.length <= 1) {
        const request = waiting[0] ?? REQUEST_MAX;
        return (
          <Popup footer={footerLinks(t)}>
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
        <Popup footer={footerLinks(t)}>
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
        <Popup footer={footerLinks(t)}>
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
        <Popup footer={footerLinks(t)}>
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
        <Popup footer={footerLinks(t)}>
          <div className="flex items-center gap-2">
            <Badge variant="success">{t('已交出', 'Handed over')}</Badge>
            <span className="text-xs text-muted">{t('11:02 起', 'since 11:02')}</span>
          </div>
          <div>
            <div className="text-sm font-semibold">{say(t, lease.session)}</div>
            <div className="mt-0.5 text-xs text-muted">{lease.agent} · {lease.instance.name} · <span className="font-mono text-2xs">{hostOf(lease.instance.origin)}</span></div>
          </div>
          {state === 'your-turn' && (
            <Note tone="turn" icon={<KeyRound className="size-3.5" />}>
              <div className="font-medium">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
              <div className="mt-0.5 text-muted">{t('在那个窗口里自己完成，再回会话让 Agent 继续。Agent 不会输入验证码、密码或人机验证。', 'Finish it yourself in that window, then tell the Agent in the chat to go on. The Agent never enters codes, passwords, or CAPTCHAs.')}</div>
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
          {state === 'active-waiting' && waiting.length > 0 && (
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
          )}
        </Popup>
      );
    }

    case 'ended': {
      const reason = endReasonCopy(t)[proto.endReason ?? 4];
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex flex-col items-center gap-2 py-2 text-center">
            <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
            <div className="text-base font-semibold">{t('已收回', 'Taken back')}</div>
            <p className="text-xs leading-5 text-muted">{reason.popup}{t('标签页都还在你这里。', ' The tabs stay with you.')}</p>
          </div>
          <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-muted">
            {t(`${lease.session.zh} · ${lease.agent} · ${lease.instance.name} · 11:02–11:31 · 14 步。会话里也记下了这次结束。`, `${lease.session.en} · ${lease.agent} · ${lease.instance.name} · 11:02–11:31 · 14 steps. The chat records the end too.`)}
          </div>
          {waiting.length > 0 && <p className="text-center text-2xs leading-4 text-muted">{t(`还有 ${waiting.length} 个请求在等，再点开扩展就能回应。`, `${waiting.length} more ${waiting.length === 1 ? 'request is' : 'requests are'} waiting; open the extension again to answer.`)}</p>}
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );
    }

    case 'restored':
      return (
        <Popup footer={footerLinks(t)}>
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
        <Popup footer={footerLinks(t, false)}>
          <div className="flex size-10 items-center justify-center rounded-xl bg-gold-soft text-gold-ink"><ShieldAlert className="size-5" /></div>
          <Title sub={t('这个 Chrome 由你的组织管理，策略不允许扩展使用调试权限，所以 Agent 不能操作这里的标签页。已连接的实例会把这个浏览器显示为「被组织策略限制」。', 'Your organization manages this Chrome, and its policy does not let extensions use the debugger, so Agents cannot work in its tabs. Connected instances show this browser as “Blocked by your organization”.')}>
            {t('被组织策略限制', 'Blocked by your organization')}
          </Title>
          <Note>{t('需要的话，请 IT 管理员允许 Avibe 扩展，或者用一个不受管理的 Chrome 个人资料。', 'If you need it, ask your IT admin to allow the Avibe extension, or use a Chrome profile your organization does not manage.')}</Note>
        </Popup>
      );

    case 'update':
      return (
        <Popup footer={footerLinks(t)}>
          <Note tone="warning" icon={<TriangleAlert className="size-3.5" />}>
            <div className="font-medium">{t('扩展需要更新', 'The extension needs an update')}</div>
            <div className="mt-0.5 text-muted">{t('CoinSummer 用的版本比这个扩展新。更新前，这个实例的 Agent 请求不到标签页。', 'CoinSummer runs a newer version than this extension. Until you update, its Agents cannot ask for a tab.')}</div>
          </Note>
          <Button variant="default" className="w-full" onClick={proto.on('update')}><RefreshCw className="size-4" />{t('更新扩展', 'Update the extension')}</Button>
          <SectionLabel>{t('已连接的实例', 'Connected instances')}</SectionLabel>
          <List>
            <InstanceRow instance={MAX} status="update-instance" />
            <InstanceRow instance={ORG} status="online" />
          </List>
          <p className="text-2xs leading-4 text-muted">{t('Max 的 Avibe 版本比扩展旧：在那台电脑上更新 Avibe 后就能用。', 'Max runs an older Avibe than this extension: update Avibe on that computer and it works again.')}</p>
        </Popup>
      );

    case 'unsupported':
      return (
        <Popup signedIn={false} footer={footerLinks(t, false)}>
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
      <span>{t('页面内容加密传输，只有这个浏览器和你交出标签页的那个实例能看到。', 'Page content is encrypted so that only this browser and the instance you hand a tab to can see it.')}</span>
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
export function TabRequestCard({ state, request = REQUEST_MAX }: { state: TabCardState; request?: TabRequest }) {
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
    active: t('11:02 交出 · 不限时 · Agent 做完会交还，你随时可以收回', 'Handed over at 11:02 · no time limit · the Agent hands it back when done; take it back any time'),
    ended: t(`${reason.short} · 11:02–11:31 · 14 步`, `${reason.short} · 11:02–11:31 · 14 steps`),
    cancelled: t('请求已取消，什么也没交出。之后在 Chrome 里点这个请求不会生效。', 'The request was cancelled and nothing was handed over. Clicking it in Chrome afterwards has no effect.'),
    declined: t('你在 Chrome 里拒绝了这次请求。', 'You declined this request in Chrome.'),
    expired: t(`${request.expiresAt} 前没有交出，请求已过期。`, `Nothing was handed over by ${request.expiresAt}; the request expired.`),
    'no-browser': t('在 Chrome 安装 Avibe 扩展，登录并连接后，Agent 接着做。', 'Install the Avibe extension in Chrome, sign in, and connect; the Agent then carries on.'),
    connected: t(`Avibe 扩展已连接到 ${MAX.name}，Agent 接着做。`, `The Avibe extension is connected to ${MAX.name}; the Agent carries on.`),
    offline: t('Chrome 没有打开，或者那台电脑在睡眠。', 'Chrome is not open, or that computer is asleep.'),
    busy: t('另一个会话正在用这个浏览器。那边收回后，你才能在 Chrome 里交出。', 'Another chat is using this browser. You can hand over a tab once that one is taken back.'),
    update: t('那台电脑上的 Avibe 扩展版本太旧，在 Chrome 里更新扩展后再试。', 'The Avibe extension on that computer is too old. Update it in Chrome, then try again.'),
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
            <button type="button" className="font-medium text-primary-ink underline-offset-4 hover:underline" onClick={proto.on('open-direct-setting')}>{t('也可以打开免确认', 'You can let it go ahead without asking')}</button>
            {t('，Agent 会自己新开标签页。', ', and the Agent opens its own tabs.')}
          </span>
        )}
      </div>
      {action[state]}
    </div>
  );
}

export type OtherTriggerState = 'ask' | 'allowed' | 'ended' | 'declined';

/** Direct use for a run someone else started (owner, 2026-12-10 15:28): the Agent stops before opening
 *  anything and the instance asks you in the chat, for this run only. Same shell as the request card. */
export function OtherTriggerCard({ state, request = DIRECT_OTHER }: { state: OtherTriggerState; request?: TabRequest }) {
  const t = useDraft();
  const proto = usePrototype();
  const who = request.triggeredBy ? t(request.triggeredBy.zh, request.triggeredBy.en) : '';
  const task = request.ask ?? { zh: '', en: '' };
  const badge = {
    ask: { variant: 'warning' as const, text: t('需要你确认', 'Needs your OK') },
    allowed: { variant: 'success' as const, text: t('已允许这一次', 'Allowed once') },
    ended: { variant: 'secondary' as const, text: t('已收回', 'Taken back') },
    declined: { variant: 'secondary' as const, text: t('没有允许', 'Not allowed') },
  }[state];
  const note = {
    ask: t(`${who} 在群里让 ${request.agent} 用你的浏览器${task.zh}。允许这一次吗？做完会自动交还。`, `${who} asked ${request.agent} in a group to use your browser to ${task.en}. Allow it this once? It is handed back when done.`),
    allowed: t(`你允许了这一次 · 11:02 起 · 做完会自动交还，你随时可以收回`, `You allowed it once · since 11:02 · handed back when done; take it back any time`),
    ended: t(`${endReasonCopy(t)[proto.endReason ?? 4].short} · 只用了这一次`, `${endReasonCopy(t)[proto.endReason ?? 4].short} · used this once only`),
    declined: t('你没有允许，Agent 没有使用浏览器。', 'You did not allow it; the Agent did not use the browser.'),
  }[state];
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className={cn('flex size-9 shrink-0 items-center justify-center rounded-lg', state === 'declined' || state === 'ended' ? 'bg-field text-muted' : 'bg-gold-soft text-gold-ink')}><Zap className="size-4" /></div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t('使用你的浏览器', 'Using your browser')}</span>
          <Badge variant={badge.variant}>{badge.text}</Badge>
        </div>
        <span className="text-health-metric font-semibold text-foreground">{state === 'allowed' || state === 'ended' ? tabsText(t, proto.tabs) : BROWSER}</span>
        <span className="text-xs leading-5 text-muted">{note}</span>
      </div>
      {state === 'ask' && (
        <div className="flex gap-1.5">
          <Button size="compact" variant="brand-gold" onClick={proto.on('allow-other', request.id)}>{t('允许这一次', 'Allow once')}</Button>
          <Button size="compact" variant="ghost" onClick={proto.on('deny-other', request.id)}>{t('不允许', 'Don’t allow')}</Button>
        </div>
      )}
      {state === 'allowed' && <Button size="compact" variant="outline" onClick={proto.on('take-back-chat', request.id)}><Undo2 />{t('收回', 'Take back')}</Button>}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Chat: records the instance writes while the browser is handed over  */
/* ------------------------------------------------------------------ */

type Mark = 'signIn' | 'payment' | 'firstVisit' | 'popup';

function MarkBadge({ mark }: { mark: Mark }) {
  const t = useDraft();
  const spec: Record<Mark, { cls: string; icon: ReactNode; text: string }> = {
    signIn: { cls: 'border-gold/40 bg-gold-soft text-gold-ink', icon: <KeyRound className="size-3" />, text: t('登录页', 'Sign-in page') },
    payment: { cls: 'border-pink/40 bg-pink-soft text-pink-ink', icon: <CreditCard className="size-3" />, text: t('支付页', 'Payment page') },
    firstVisit: { cls: 'border-violet/40 bg-violet-soft text-violet-ink', icon: <Sparkles className="size-3" />, text: t('首次访问', 'First visit') },
    popup: { cls: 'border-edge bg-field text-muted', icon: <AppWindow className="size-3" />, text: t('弹出窗口', 'Pop-up') },
  };
  const s = spec[mark];
  return <span className={cn('inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-2xs font-medium', s.cls)}>{s.icon}{s.text}</span>;
}

type Step = { at: string; text: string; site?: string; marks?: Mark[]; kind?: 'step' | 'read' | 'turn' | 'download' | 'reply' };

function StepRow({ step }: { step: Step }) {
  return (
    <li className="flex items-start gap-3 px-3.5 py-2">
      <span className="w-10 shrink-0 pt-0.5 font-mono text-2xs text-muted">{step.at}</span>
      <span className={cn('mt-0.5 shrink-0', step.kind === 'turn' ? 'text-cyan-ink' : 'text-muted')}>
        {step.kind === 'turn' ? <Hand className="size-3.5" />
          : step.kind === 'read' ? <Eye className="size-3.5" />
            : step.kind === 'download' ? <Download className="size-3.5" />
              : <MousePointerClick className="size-3.5" />}
      </span>
      <div className="min-w-0 flex-1">
        <div className={cn('text-xs leading-5 text-foreground', step.kind === 'turn' && 'font-medium')}>{step.text}</div>
        {step.site && (
          <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
            <span className="truncate font-mono text-2xs text-muted">{step.site}</span>
            {step.marks?.map((mark) => <MarkBadge key={mark} mark={mark} />)}
          </div>
        )}
      </div>
    </li>
  );
}

/** The steps of one hand-over, as the instance recorded them (the Agent cannot write these). One
 *  record per lease, in the order things happened: a reply of yours in the chat starts a new segment
 *  of the same record, never a new lease or a second count. */
export function BrowserStepsRecord({ variant = 'steps', count, direct = false }: {
  /** `lease`: one hand-over that downloads the invoice and then, after your reply, goes on to pay. */
  variant?: 'steps' | 'payment' | 'lease';
  /** Only the first `count` rows, as they arrive. */
  count?: number;
  /** The Agent opened its own group under "Let Agents use this browser directly". */
  direct?: boolean;
}) {
  const t = useDraft();
  const payment: Step[] = [
    { at: '11:12', text: t('打开', 'Opened'), site: 'billing.example.test/plan' },
    { at: '11:12', text: t('点击「升级到年付」', 'Clicked “Switch to yearly”'), site: 'billing.example.test/plan' },
    { at: '11:13', text: t('打开结账页，没有提交', 'Opened checkout, nothing submitted'), site: 'pay.example.test/checkout', marks: ['payment', 'firstVisit'] },
    { at: '11:13', text: t('停下：付款要你来完成，结账页留着', 'Stopped: the payment is yours to finish; checkout is left open'), site: 'pay.example.test/checkout', kind: 'turn' },
    { at: '11:16', kind: 'reply', text: t('你回复「付好了」', 'You replied “paid”') },
    { at: '11:16', text: t('读取页面：显示付款成功，订单 A-2291', 'Read the page: payment successful, order A-2291'), site: 'pay.example.test/receipt', kind: 'read' },
  ];
  const invoice: Step[] = [
    { at: '11:02', text: t('读取页面', 'Read the page'), site: 'billing.example.test/invoices', kind: 'read' },
    { at: '11:03', text: t('点击「11 月」', 'Clicked “November”'), site: 'billing.example.test/invoices' },
    { at: '11:03', text: t('打开弹出窗口', 'A pop-up opened'), site: 'accounts.example.test/oauth', marks: ['popup', 'signIn', 'firstVisit'] },
    { at: '11:04', text: t('停下，等你完成两步验证', 'Stopped for your two-step verification'), site: 'accounts.example.test/oauth', kind: 'turn' },
    { at: '11:06', kind: 'reply', text: t('你回复「好了，继续」', 'You replied “done, go on”') },
    { at: '11:07', text: t('下载 invoice-2026-11.pdf（284 KB）到这台电脑的「下载」', 'Downloaded invoice-2026-11.pdf (284 KB) to this computer’s Downloads'), site: 'billing.example.test/invoices', kind: 'download' },
  ];
  const yearly: Step = { at: '11:08', kind: 'reply', text: t('你回复「顺便改成年付」', 'You replied “switch to yearly while you are there”') };
  const steps = variant === 'payment' ? payment : variant === 'lease' ? [...invoice, yearly, ...payment] : invoice;
  const shown = steps.slice(0, count ?? steps.length);
  const isStep = (step: Step) => step.kind !== 'reply';
  const counted = shown.filter(isStep).length;
  const total = steps.filter(isStep).length;
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <div className="flex items-center gap-2 border-b border-border px-3.5 py-2 text-xs text-muted">
        <AppWindow className="size-3.5 shrink-0" />
        <span className="truncate font-medium text-foreground">{BROWSER}</span>
        <span className="shrink-0">· {t('Avibe 记录', 'Recorded by Avibe')}</span>
        {direct && <Badge variant="warning"><Zap className="size-3" />{t('免确认', 'Without asking')}</Badge>}
        <span className="ml-auto shrink-0">{count === undefined ? t(`${total} 步 · 全部`, `${total} steps · All`) : t(`${counted} 步`, `${counted} steps`)}</span>
      </div>
      <ol className="divide-y divide-border">
        {shown.map((step, index) => step.kind === 'reply' ? (
          <li key={index} className="flex items-center gap-3 bg-field px-3.5 py-1.5">
            <span className="w-10 shrink-0 font-mono text-2xs text-muted">{step.at}</span>
            <MessageSquare className="size-3.5 shrink-0 text-muted" />
            <span className="min-w-0 flex-1 truncate text-2xs text-muted">{step.text}</span>
          </li>
        ) : <StepRow key={index} step={step} />)}
      </ol>
      {variant !== 'steps' && shown.some((step) => step.kind === 'reply' && step.at === '11:16') && (
        <div className="border-t border-border px-3.5 py-2 text-2xs leading-4 text-muted">{t('付款是你自己完成的，Agent 没有提交。扣款以商家和银行的记录为准。', 'You made the payment yourself; the Agent submitted nothing. The merchant’s and bank’s records decide whether it was charged.')}</div>
      )}
    </div>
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
        <span className="ml-1.5">{t(`${from}–${to} · ${steps} 步`, `${from}–${to} · ${steps} steps`)}</span>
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
            <div className="text-muted">{t('结账页在 Chrome 里开着。付款、改密码和两步验证必须你在场，Agent 不会提交。付好后在这里回复，Agent 再继续。', 'Checkout is left open in Chrome. Payments, password changes, and two-step verification need you there; the Agent never submits them. Reply here when done and the Agent goes on.')}</div>
          </>
        ) : (
          <>
            <div className="font-medium text-foreground">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
            <div className="text-muted">{t('在 Chrome 的弹出窗口里自己完成，然后在这里回复，Agent 再继续。Agent 不输入密码、验证码或人机验证。', 'Finish it yourself in the pop-up in Chrome, then reply here and the Agent goes on. Agents never enter passwords, codes, or CAPTCHAs.')}</div>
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
    <div className={cn('flex items-center gap-3 rounded-xl border px-3.5 py-2', direct ? 'border-gold/40 bg-gold-soft' : 'border-cyan/40 bg-cyan-soft')}>
      <StatusDot tone="running" />
      <span className="min-w-0 flex-1 truncate text-xs text-foreground">
        {direct
          ? t(`免确认使用 ${BROWSER} · ${count} 个标签页`, `Using ${BROWSER} without asking · ${count} ${count === 1 ? 'tab' : 'tabs'}`)
          : t(`正在使用 ${BROWSER} · ${count} 个标签页`, `Using ${BROWSER} · ${count} ${count === 1 ? 'tab' : 'tabs'}`)}
      </span>
      <Button size="2xs" variant="outline" onClick={proto.on('take-back-chat', proto.active.id)}><Undo2 />{t('收回', 'Take back')}</Button>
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

/** The browser's detail as Settings › Devices would show it on one instance, drawn as the shipped
 *  DeviceDetail dialog's body (same spacing and type) with the two parts it lacks: the "Browser tabs"
 *  capability with the hand-over in progress and Take back, and Remove scoped to this instance. */
export function BrowserDeviceDetail({ inUse = true, direct = false }: { inUse?: boolean; direct?: boolean }) {
  const t = useDraft();
  return (
    <div className="w-full max-w-md overflow-hidden rounded-xl border border-edge bg-background shadow-elevation-2">
      <div className="flex items-center gap-3.5 px-6 pb-4 pt-6">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-muted"><Globe className="size-4.5" /></span>
        <div className="min-w-0">
          <div className="truncate text-device-title font-semibold">{BROWSER}</div>
          <div className="mt-0.5 truncate text-device-body text-muted">{t('Avibe 扩展 1.0.0', 'Avibe extension 1.0.0')}</div>
        </div>
      </div>
      <dl className="grid grid-cols-(--device-detail-columns) gap-x-4 gap-y-1.5 border-t border-border px-6 py-3.5 text-device-body">
        <dt className="text-muted">{t('连接', 'Connection')}</dt><dd>{t('在线 · 经隧道 110 ms', 'Online · via tunnel 110 ms')}</dd>
        <dt className="text-muted">{t('登录于', 'Signed in')}</dt><dd>{t('12 月 8 日', 'Dec 8')}</dd>
      </dl>
      <div className="border-t border-border">
        <div className="px-6 pb-1 pt-3.5 text-device-meta font-semibold text-muted">{t('功能', 'Functions')}</div>
        <div className="px-6 py-2.5">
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
        <div className="px-6 py-2.5">
          <div className="flex items-center gap-3">
            <Zap className={cn('size-4 shrink-0', direct ? 'text-gold-ink' : 'text-muted')} />
            <div className="min-w-0 flex-1">
              <div className="text-device-row font-medium text-foreground">{t('允许 Agent 免确认使用', 'Let Agents use it without asking')}</div>
              <div className="text-device-meta leading-relaxed text-muted">
                {direct
                  ? t('打开后，Agent 需要时自己新开标签页去做，不用每次等你点；付款、改密码、两步验证会停下等你。', 'When on, an Agent opens its own new tabs when it needs them, without waiting for your click; it stops for payments, password changes, and two-step verification.')
                  : t('关闭：Agent 只能请你交出已打开的标签页。', 'Off: Agents can only ask you to hand over a tab you have open.')}
              </div>
            </div>
            <ToggleSwitch enabled={direct} onClick={() => undefined} label={t('允许 Agent 免确认使用', 'Let Agents use it without asking')} />
          </div>
        </div>
        <div className="h-2" />
      </div>
      <div className="flex flex-col gap-2 border-t border-border px-6 py-4 md:flex-row md:items-center md:justify-between">
        <p className="text-device-meta leading-relaxed text-muted md:max-w-(--device-detail-note-max-w)">
          {t(`只断开这个浏览器和 ${MAX.name} 的连接${inUse ? '，正在进行的交出随即收回' : ''}。它和 CoinSummer 等其他实例的连接不受影响；要全部断开，在扩展里退出账号。`, `Disconnects this browser from ${MAX.name} only${inUse ? ' and takes back the hand-over in progress' : ''}. Its links to CoinSummer and other instances stay; to drop them all, sign out in the extension.`)}
        </p>
        <Button variant="destructive-soft" size="sm" className="shrink-0"><Trash2 />{t('移除', 'Remove')}</Button>
      </div>
    </div>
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
        <span className={direct ? 'font-medium text-gold-ink' : 'text-muted'}>{direct ? t('已允许免确认使用', 'allowed without asking') : t('未允许免确认使用', 'not allowed without asking')}</span>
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

/** Settings › Devices › Add a device gains a "Browser" choice beside iPhone, Android and another
 *  computer (owner, 2026-12-11): the second way in, after the chat card. Drawn as the shipped add
 *  dialog's body, with the store link in place of the code. */
export function AddBrowserPanel() {
  const t = useDraft();
  return (
    <div className="w-full max-w-lg overflow-hidden rounded-xl border border-edge bg-background p-6 shadow-elevation-2">
      <div className="text-base font-semibold">{t('添加设备', 'Add a device')}</div>
      <SegmentedRadio
        ariaLabel={t('添加哪种设备', 'Which device')}
        className="mt-4 w-fit max-w-full"
        value="browser"
        onChange={() => undefined}
        options={[
          { id: 'iphone', label: 'iPhone' },
          { id: 'android', label: t('安卓手机', 'Android phone') },
          { id: 'computer', label: t('另一台电脑', 'Another computer') },
          { id: 'browser', label: t('浏览器', 'Browser') },
        ]}
      />
      <div className="mt-4 flex flex-col gap-5 md:flex-row md:items-start">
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
    </div>
  );
}
