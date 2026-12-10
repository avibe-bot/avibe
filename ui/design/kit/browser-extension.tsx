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
  CircleHelp,
  Clock,
  CreditCard,
  Download,
  Eye,
  Globe,
  Hand,
  Info,
  KeyRound,
  Lock,
  LogOut,
  MessageSquare,
  MousePointerClick,
  RefreshCw,
  ScanFace,
  ShieldAlert,
  Smartphone,
  Sparkles,
  Trash2,
  TriangleAlert,
  Undo2,
  UserRound,
  UserRoundCog,
  WifiOff,
  X,
} from 'lucide-react';

import logo from '@/assets/logo.png';
import { StatusDot } from '@/components/SidebarStatusRow';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

import {
  ACCOUNT,
  BROWSER,
  MAX,
  ORG,
  REQUEST_MAX,
  REQUEST_ORG,
  REQUEST_REMOTE,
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
function InstanceRow({ instance, status = 'none', action, children }: { instance: Instance; status?: RowStatus; action?: ReactNode; children?: ReactNode }) {
  const t = useDraft();
  return (
    <div className="flex items-center gap-3 px-3 py-2.5">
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

/** What an Agent may do with a handed-over tab, said the same way wherever it is promised. */
function scopeCopy(t: T) {
  return t(
    '交出后：这个标签页移进 Avibe 标签组，Chrome 顶部会提示正在调试（点那里的「取消」也会收回）。Agent 可以在组里的页面上读取、截图、点击、输入和滚动，在组里打开页面，把文件下载到这台电脑，包括已登录的网站；不能上传文件，也不能运行脚本。付款、发送、删除、改密码或改两步验证设置前，先在会话里问你。闲置 10 分钟、满 60 分钟或这一轮工作结束时自动收回。',
    'After you hand it over: the tab moves into the Avibe tab group, and Chrome shows a debugging bar at the top (its Cancel also takes the tab back). On pages in the group the Agent can read, take screenshots, click, type, and scroll, open pages in the group, and download files to this computer, including on signed-in sites; it cannot upload files or run scripts. It asks in the chat before paying, sending, deleting, or changing a password or two-step verification settings. It ends after 10 idle minutes, after 60 minutes, or when this run of work ends.',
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
  | 'active-ending'
  | 'remote-active'
  | 'your-turn'
  | 'ended'
  | 'restored'
  | 'blocked'
  | 'update'
  | 'unsupported';

/** The popup. `active` is the request whose hand-over is live or just ended, `pending` the requests
 *  this browser can still answer, and `gone` a request that ended while the popup showed it. A
 *  prototype provides them through its driver; a frame passes them, or gets the sample defaults. */
export function ExtensionPopup({ state, active, pending, gone }: { state: PopupState; active?: TabRequest; pending?: TabRequest[]; gone?: TabRequest }) {
  const t = useDraft();
  const proto = usePrototype();
  const lease = active ?? proto.active;
  const waiting = pending ?? proto.pending ?? (state === 'request' || state === 'cannot-hand-over' ? [REQUEST_MAX] : state === 'two-requests' ? [REQUEST_MAX, REQUEST_ORG] : state === 'active-waiting' ? [REQUEST_ORG] : []);
  const lost = gone ?? proto.gone ?? REQUEST_ORG;

  switch (state) {
    case 'signed-out':
      return (
        <Popup signedIn={false} footer={footerLinks(t, false)}>
          <Title sub={t('Agent 在会话里请求，你在要交出的标签页上点一下，它才开始用这个浏览器。', 'An Agent asks in its chat. It uses this browser only after you click on the tab you hand over.')}>
            {t('让你的 Agent 使用这个浏览器', 'Let your Agents use this browser')}
          </Title>
          <ul className="flex flex-col gap-2 text-xs leading-5 text-muted">
            <li className="flex gap-2"><Hand className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('只操作你交出的 Avibe 标签组，随时收回', 'It works only in the Avibe tab group you hand over, and you can take it back any time')}</li>
            <li className="flex gap-2"><Lock className="mt-0.5 size-3.5 shrink-0 text-mint-ink" />{t('登录状态和 Cookie 留在这台电脑上', 'Sign-ins and cookies stay on this computer')}</li>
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
            <InstanceRow instance={MAX} />
            <InstanceRow instance={ORG} />
          </List>
          <div className="text-2xs leading-4 text-muted">
            {t('每个实例分别连接，可以单独断开。组织实例里，只有代表你本人的会话能请求。', 'Each instance is connected separately and can be disconnected on its own. On an organization instance, only chats acting for you can ask.')}
          </div>
          <div className="flex gap-2">
            <Button variant="brand" className="flex-1" onClick={proto.on('connect-all')}>{t('连接这 2 个实例', 'Connect these 2 instances')}</Button>
            <Button variant="ghost" onClick={proto.on('not-now')}>{t('暂不', 'Not now')}</Button>
          </div>
          <SecurityLine />
        </Popup>
      );

    case 'connect-result':
      return (
        <Popup footer={footerLinks(t)}>
          <Title sub={t('每个实例分别连接，一个没连上不影响另一个。', 'Each instance connects on its own; one failing does not affect the other.')}>
            {t('连上 1 个，1 个没连上', '1 connected, 1 not connected')}
          </Title>
          <List>
            <InstanceRow instance={MAX} status="online" />
            <InstanceRow instance={ORG} status="failed" action={<Button size="compact" variant="outline" onClick={proto.on('retry', ORG.id)}><RefreshCw />{t('重试', 'Retry')}</Button>} />
          </List>
          <p className="text-2xs leading-4 text-muted">{t('一直不通过，可能是这个实例换了身份密钥还没登记，或者网络里有人冒充它。请联系这个实例的管理员。', 'If it keeps failing, the instance may have changed its identity key without registering it, or something on the network is posing as it. Ask that instance’s admin.')}</p>
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );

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
          <SectionLabel>{t('已连接的实例', 'Connected instances')}</SectionLabel>
          <List>
            <InstanceRow instance={MAX} status="online" />
            <InstanceRow instance={ORG} status="offline" />
          </List>
        </Popup>
      );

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
          <p className="text-2xs leading-4 text-muted">{t('交出后 Agent 能做什么，和单个请求时一样；付款、改两步验证设置等之前先在会话里问你。', 'What the Agent can do is the same as for one request; it asks in the chat before paying, changing two-step settings, and the like.')}</p>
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
    case 'active-ending':
    case 'your-turn': {
      const ending = state === 'active-ending' ? 'max' : proto.ending;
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
            <SectionLabel>{t('Avibe 标签组', 'Avibe tab group')}</SectionLabel>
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
          {ending ? (
            <Note tone="warning" icon={<Clock className="size-3.5" />}>
              <div className="font-medium">{ending === 'max' ? t('1 分钟后收回：满 60 分钟', 'Ends in 1 minute: 60 minutes reached') : t('1 分钟后收回：闲置快 10 分钟', 'Ends in 1 minute: nearly 10 idle minutes')}</div>
              <div className="mt-0.5 text-muted">{ending === 'max' ? t('60 分钟不能延长。Agent 还需要的话，会在会话里重新请求。', '60 minutes cannot be extended. If the Agent still needs it, it asks again in the chat.') : t('Agent 一有操作就重新计时。', 'Any step by the Agent restarts the count.')}</div>
            </Note>
          ) : (
            <div className="flex items-start gap-2 text-xs leading-5 text-muted">
              <Clock className="mt-0.5 size-3.5 shrink-0" />
              <span><span className="font-medium text-foreground">{t(`最多还剩 ${proto.minutesLeft} 分钟`, `Up to ${proto.minutesLeft} minutes left`)}</span>{t('（12:02 为止）· 闲置 10 分钟或这一轮工作结束会更早收回', ' (until 12:02) · ends sooner after 10 idle minutes or when this run of work ends')}</span>
            </div>
          )}
          <Button variant="outline" className="w-full" onClick={proto.on('take-back-popup', lease.id)}><Undo2 className="size-4" />{t('收回', 'Take back')}</Button>
          <p className="text-2xs leading-4 text-muted">{t('关掉组里所有标签页、点 Chrome 调试提示上的「取消」，也会收回。', 'Closing every tab in the group, or Cancel on Chrome’s debugging bar, also takes it back.')}</p>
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

    case 'remote-active': {
      const remote = active ?? (proto.driven ? proto.active : REQUEST_REMOTE);
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="info"><Smartphone className="size-3" />{t('远程交出 · 来自 iPhone', 'Remote hand-over · from iPhone')}</Badge>
            <span className="text-xs text-muted">{t('11:02 起', 'since 11:02')}</span>
          </div>
          <div>
            <div className="text-sm font-semibold">{say(t, remote.session)}</div>
            <div className="mt-0.5 text-xs text-muted">{remote.agent} · {remote.instance.name} · <span className="font-mono text-2xs">{hostOf(remote.instance.origin)}</span></div>
          </div>
          <div className="flex flex-col gap-1.5">
            <SectionLabel>{t('Agent 新开的 Avibe 标签组', 'The Avibe group the Agent opened')}</SectionLabel>
            {proto.tabs ? proto.tabs.map((tab) => <ThisTab key={tab.origin} title={tab.title} origin={tab.origin} />) : <ThisTab title={t(BILLING_TAB.zh, BILLING_TAB.en)} origin={BILLING_TAB.origin} />}
          </div>
          <Note>{t('你在 iPhone 上用 Face ID 批准的。只用这个新标签组（可以用已登录状态），你自己打开的标签页不在里面。不限时：Agent 做完、你收回或浏览器断开时结束。', 'You approved it on your iPhone with Face ID. Only this new group is used (with your sign-ins); tabs you opened yourself are not in it. No time limit: it ends when the Agent finishes, you take it back, or the browser disconnects.')}</Note>
          <Button variant="outline" className="w-full" onClick={proto.on('take-back-popup', remote.id)}><Undo2 className="size-4" />{t('收回', 'Take back')}</Button>
          <p className="text-2xs leading-4 text-muted">{t('关掉这个标签组、点 Chrome 调试提示上的「取消」，或在 iPhone 上收回，都会结束。', 'Closing this group, Cancel on Chrome’s debugging bar, or taking it back on the iPhone also ends it.')}</p>
        </Popup>
      );
    }

    case 'ended': {
      const reason = proto.endReason === undefined ? undefined : endReasonCopy(t)[proto.endReason];
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex flex-col items-center gap-2 py-2 text-center">
            <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
            <div className="text-base font-semibold">{t('已收回', 'Taken back')}</div>
            <p className="text-xs leading-5 text-muted">{reason ? reason.popup : t('闲置了 10 分钟，自动收回。', 'Nothing happened for 10 minutes.')}{t('Avibe 标签组已解散，标签页都还在你这里。', ' The Avibe tab group is gone; the tabs stay with you.')}</p>
          </div>
          <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-muted">
            {t(`${lease.session.zh} · ${lease.agent} · ${lease.instance.name} · 11:02–11:31 · 14 步。会话里也记下了这次结束。`, `${lease.session.en} · ${lease.agent} · ${lease.instance.name} · 11:02–11:31 · 14 steps. The chat records the end too.`)}
          </div>
          {waiting.length > 0 && <p className="text-center text-2xs leading-4 text-muted">{t(`还有 ${waiting.length} 个请求在等，点「完成」去回应。`, `${waiting.length} more ${waiting.length === 1 ? 'request is' : 'requests are'} waiting; press Done to answer.`)}</p>}
          <Button variant="default" className="w-full" onClick={proto.on('done')}>{t('完成', 'Done')}</Button>
        </Popup>
      );
    }

    case 'restored':
      return (
        <Popup footer={footerLinks(t)}>
          <Note tone="warning" icon={<RefreshCw className="size-3.5" />}>
            <div className="font-medium">{t('Chrome 关闭时，上次交出已经结束', 'The last hand-over ended when Chrome closed')}</div>
            <div className="mt-0.5 text-muted">{t('Chrome 恢复了 Avibe 标签组，但它没有交给任何会话。Agent 要重新请求，你再点一下才会开始。', 'Chrome restored the Avibe tab group, but it is not handed to any chat. An Agent has to ask again, and nothing starts until you click.')}</div>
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
          <Title sub={t('这是 Microsoft Edge。Avibe 扩展在 Chrome 里运行：请在 Chrome 安装它，再登录。', 'This is Microsoft Edge. The Avibe extension runs in Chrome: install it in Chrome and sign in there.')}>
            {t('Avibe 扩展只在 Chrome 上运行', 'The Avibe extension runs in Chrome')}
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
  | 'offline'
  | 'busy'
  | 'update'
  | 'blocked'
  | 'remote-waiting'
  | 'remote-active'
  | 'remote-declined'
  | 'remote-unavailable';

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
    'no-browser': { variant: 'warning', text: t('没有浏览器', 'No browser') },
    offline: { variant: 'warning', text: t('浏览器不在线', 'Browser offline') },
    busy: { variant: 'warning', text: t('浏览器在用', 'Browser in use') },
    update: { variant: 'warning', text: t('需要更新', 'Update needed') },
    blocked: { variant: 'warning', text: t('被组织策略限制', 'Blocked by organization') },
    'remote-waiting': { variant: 'info', text: t('等你在 iPhone 上批准', 'Waiting for your iPhone') },
    'remote-active': { variant: 'success', text: t('远程使用中', 'In use remotely') },
    'remote-declined': { variant: 'secondary', text: t('已拒绝', 'Declined') },
    'remote-unavailable': { variant: 'warning', text: t('现在不能远程交出', 'Remote hand-over unavailable') },
  };
  const site = request.site ?? 'billing.example.test';
  const main: Partial<Record<TabCardState, string>> = {
    active: tabsText(t, proto.tabs),
    ended: tabsText(t, proto.tabs),
    'no-browser': t('还没有连接浏览器', 'No browser connected'),
    'remote-waiting': t(`${BROWSER} · 新标签页`, `${BROWSER} · new tabs`),
    'remote-active': t(`${site} · 新标签组`, `${site} · new tab group`),
  };
  const note: Record<TabCardState, ReactNode> = {
    waiting: t(`在 Chrome 打开要交出的标签页，点 Avibe 扩展图标，选「交出这个标签页」。${request.expiresAt} 前有效。`, `In Chrome, open the tab to hand over, click the Avibe extension icon, and choose “Hand over this tab”. Valid until ${request.expiresAt}.`),
    expiring: <span className="font-medium text-gold-ink">{t(`还剩 ${request.expiringIn ?? 1} 分钟：${request.expiresAt} 前没有交出，请求就过期。`, `${request.expiringIn ?? 1} min left: the request expires at ${request.expiresAt} unless you hand over a tab.`)}</span>,
    active: t(`11:02 交出 · 最多还剩 ${proto.minutesLeft} 分钟 · 闲置 10 分钟或这一轮工作结束会更早收回`, `Handed over at 11:02 · up to ${proto.minutesLeft} minutes left · ends sooner after 10 idle minutes or when this run of work ends`),
    ended: t(`${reason.short} · 11:02–11:31 · 14 步`, `${reason.short} · 11:02–11:31 · 14 steps`),
    cancelled: t('请求已取消，什么也没交出。之后在 Chrome 里点这个请求不会生效。', 'The request was cancelled and nothing was handed over. Clicking it in Chrome afterwards has no effect.'),
    declined: t('你在 Chrome 里拒绝了这次请求。', 'You declined this request in Chrome.'),
    expired: t(`${request.expiresAt} 前没有交出，请求已过期。`, `Nothing was handed over by ${request.expiresAt}; the request expired.`),
    'no-browser': t('在 Chrome 安装 Avibe 扩展并登录账号后，Agent 才能请求标签页。', 'Install the Avibe extension in Chrome and sign in; then Agents can ask for a tab.'),
    offline: t('Chrome 没有打开，或者那台电脑在睡眠。', 'Chrome is not open, or that computer is asleep.'),
    busy: t('另一个会话正在用这个浏览器。那边收回后，你才能在 Chrome 里交出。', 'Another chat is using this browser. You can hand over a tab once that one is taken back.'),
    update: t('那台电脑上的 Avibe 扩展版本太旧，在 Chrome 里更新扩展后再试。', 'The Avibe extension on that computer is too old. Update it in Chrome, then try again.'),
    blocked: t('那台电脑的 Chrome 由组织管理，策略不允许扩展使用调试权限。', 'Chrome on that computer is managed, and its policy does not allow the debugger permission.'),
    'remote-waiting': t(`Agent 想在那台电脑的 Chrome 里新开标签页，去 ${site}。在 Avibe iPhone App 里用 Face ID 批准；你已经打开的标签页不会交出。${request.expiresAt} 前有效。`, `The Agent wants to open new tabs in Chrome on that computer, going to ${site}. Approve it with Face ID in the Avibe iPhone App; tabs you already have open are not handed over. Valid until ${request.expiresAt}.`),
    'remote-active': t('11:02 在 iPhone 上批准 · 不限时，Agent 做完会交还 · 可在 iPhone 或 Chrome 收回', 'Approved on iPhone at 11:02 · no time limit; the Agent hands it back when done · take it back on the iPhone or in Chrome'),
    'remote-declined': t('你在 iPhone 上拒绝了这次请求。', 'You declined this request on your iPhone.'),
    'remote-unavailable': t('Chrome · MacBook Pro 现在不在线：Chrome 没打开、扩展没连上，或电脑在睡眠。远程交出不排队，等它在线后 Agent 再请求。', 'Chrome · MacBook Pro is not online: Chrome is closed, the extension is not connected, or the computer is asleep. A remote request does not wait in line; the Agent asks again once it is online.'),
  };
  const action: Partial<Record<TabCardState, ReactNode>> = {
    waiting: <Button size="compact" variant="ghost" onClick={proto.on('cancel-request', request.id)}>{t('取消请求', 'Cancel request')}</Button>,
    expiring: <Button size="compact" variant="ghost" onClick={proto.on('cancel-request', request.id)}>{t('取消请求', 'Cancel request')}</Button>,
    active: <Button size="compact" variant="outline" onClick={proto.on('take-back-chat', request.id)}><Undo2 />{t('收回', 'Take back')}</Button>,
    'no-browser': <Button size="compact" variant="outline-cyan" onClick={proto.on('get-extension')}>{t('获取 Avibe 扩展', 'Get the Avibe extension')}</Button>,
    'remote-waiting': <Button size="compact" variant="ghost" onClick={proto.on('cancel-request', request.id)}>{t('取消请求', 'Cancel request')}</Button>,
    'remote-active': <Button size="compact" variant="outline" onClick={proto.on('take-back-chat', request.id)}><Undo2 />{t('收回', 'Take back')}</Button>,
  };
  const live = state === 'waiting' || state === 'expiring' || state === 'active' || state === 'remote-waiting' || state === 'remote-active';
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className={cn('flex size-9 shrink-0 items-center justify-center rounded-lg', live ? 'bg-cyan-soft text-cyan-ink' : 'bg-field text-muted')}>
        {state === 'offline' || state === 'remote-unavailable' ? <WifiOff className="size-4" /> : state.startsWith('remote') ? <Smartphone className="size-4" /> : state === 'blocked' ? <ShieldAlert className="size-4" /> : <AppWindow className="size-4" />}
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t('浏览器标签页', 'Browser tab')}</span>
          <Badge variant={badge[state].variant}>{badge[state].text}</Badge>
        </div>
        <span className="text-health-metric font-semibold text-foreground">{main[state] ?? BROWSER}</span>
        <span className="text-xs leading-5 text-muted">{note[state]}</span>
      </div>
      {action[state]}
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

type Step = { at: string; text: string; site?: string; marks?: Mark[]; kind?: 'step' | 'read' | 'turn' | 'download' | 'reply' | 'outcome'; tone?: 'ok' | 'fail' | 'unknown' };

function StepRow({ step }: { step: Step }) {
  return (
    <li className="flex items-start gap-3 px-3.5 py-2">
      <span className="w-10 shrink-0 pt-0.5 font-mono text-2xs text-muted">{step.at}</span>
      <span className={cn('mt-0.5 shrink-0', step.kind === 'turn' ? 'text-cyan-ink' : step.tone === 'ok' ? 'text-mint-ink' : step.tone ? 'text-gold-ink' : 'text-muted')}>
        {step.kind === 'turn' ? <Hand className="size-3.5" />
          : step.kind === 'read' ? <Eye className="size-3.5" />
            : step.kind === 'download' ? <Download className="size-3.5" />
              : step.tone === 'ok' ? <Check className="size-3.5" />
                : step.tone === 'fail' ? <X className="size-3.5" />
                  : step.tone === 'unknown' ? <CircleHelp className="size-3.5" />
                    : <MousePointerClick className="size-3.5" />}
      </span>
      <div className="min-w-0 flex-1">
        <div className={cn('text-xs leading-5 text-foreground', (step.kind === 'turn' || step.kind === 'outcome') && 'font-medium')}>{step.text}</div>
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

export type PaymentOutcome = 'success' | 'failure' | 'unknown';

/** What the page showed after a submit you confirmed: the instance records the page, never a charge. */
function paymentOutcomes(t: T): Record<PaymentOutcome, Step> {
  return {
    success: { at: '11:16', kind: 'outcome', tone: 'ok', text: t('页面显示：付款成功，订单 A-2291', 'The page showed: payment successful, order A-2291'), site: 'pay.example.test/receipt' },
    failure: { at: '11:16', kind: 'outcome', tone: 'fail', text: t('页面显示：付款失败，卡被拒绝。没有再试。', 'The page showed: payment failed, card declined. Not tried again.'), site: 'pay.example.test/checkout' },
    unknown: { at: '11:16', kind: 'outcome', tone: 'unknown', text: t('结果不明：提交后连接断了，没看到页面结果。不会自动重试；请到 billing.example.test 查看。', 'Result unknown: the connection dropped after submitting, before the page showed a result. Not retried; check billing.example.test.'), site: 'pay.example.test/checkout' },
  };
}

/** The other ways the confirmed submit can end, as the record's last row would read. */
export function PaymentOutcomes() {
  const t = useDraft();
  const outcomes = paymentOutcomes(t);
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <div className="border-b border-border px-3.5 py-2 text-xs text-muted">{t('同一份记录的最后一行，另外两种情况', 'The same record’s last row, in the other two cases')}</div>
      <ol className="divide-y divide-border">
        <StepRow step={outcomes.failure} />
        <StepRow step={outcomes.unknown} />
      </ol>
    </div>
  );
}

/** The steps of one hand-over, as the instance recorded them (the Agent cannot write these). One
 *  record per lease, in the order things happened: a reply of yours in the chat starts a new segment
 *  of the same record, never a new lease or a second count. */
export function BrowserStepsRecord({ variant = 'steps', count, outcome = 'success' }: {
  /** `lease`: one hand-over that downloads the invoice and then, after your reply, goes on to pay. */
  variant?: 'steps' | 'payment' | 'lease';
  /** Only the first `count` rows, as they arrive. */
  count?: number;
  /** For `payment`: what the page showed after the confirmed submit. */
  outcome?: PaymentOutcome;
}) {
  const t = useDraft();
  const outcomeStep = paymentOutcomes(t);
  const payment: Step[] = [
    { at: '11:12', text: t('打开', 'Opened'), site: 'billing.example.test/plan' },
    { at: '11:12', text: t('点击「升级到年付」', 'Clicked “Switch to yearly”'), site: 'billing.example.test/plan' },
    { at: '11:13', text: t('打开结账页，没有提交', 'Opened checkout, nothing submitted'), site: 'pay.example.test/checkout', marks: ['payment', 'firstVisit'] },
    { at: '11:15', kind: 'reply', text: t('你回复「确认付款」：¥12,960 · 尾号 4242 · Example Cloud', 'You replied “confirm payment”: ¥12,960 · card 4242 · Example Cloud') },
    { at: '11:15', text: t('点击「确认付款」：已提交，金额和收款方与确认时一致', 'Clicked “Confirm payment”: submitted, amount and payee as confirmed'), site: 'pay.example.test/checkout', marks: ['payment'] },
    outcomeStep[outcome],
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
  const isStep = (step: Step) => step.kind !== 'reply' && step.kind !== 'outcome';
  const counted = shown.filter(isStep).length;
  const total = steps.filter(isStep).length;
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <div className="flex items-center gap-2 border-b border-border px-3.5 py-2 text-xs text-muted">
        <AppWindow className="size-3.5 shrink-0" />
        <span className="truncate font-medium text-foreground">{BROWSER}</span>
        <span className="shrink-0">· {t('Avibe 记录', 'Recorded by Avibe')}</span>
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
      {variant !== 'steps' && steps.slice(0, count ?? steps.length).some((step) => step.kind === 'outcome') && (
        <div className="border-t border-border px-3.5 py-2 text-2xs leading-4 text-muted">{t('已提交不等于已扣款：Avibe 只记下页面显示的结果，以商家和银行的记录为准。', 'Submitted is not charged: Avibe records only what the page showed; the merchant’s and bank’s records decide.')}</div>
      )}
    </div>
  );
}

/** The system row that closes a lease in the chat, written by the instance from the same end event
 *  that turns the card to “Taken back”. */
export function LeaseEndRecord() {
  const t = useDraft();
  const proto = usePrototype();
  const reason = endReasonCopy(t)[proto.endReason ?? 0];
  return (
    <div className="flex items-start gap-3 px-1 text-xs leading-5 text-muted">
      <span className="mt-0.5 shrink-0">{reason.icon}</span>
      <div className="min-w-0 flex-1">
        <span className="text-foreground">{reason.chat}</span>
        <span className="ml-1.5">{t('11:02–11:31 · 14 步', '11:02–11:31 · 14 steps')}</span>
      </div>
      <span className="shrink-0 font-mono text-2xs">11:31</span>
    </div>
  );
}

/** The Agent stopped at a sign-in, two-step check, or CAPTCHA: the instance tells you, not the Agent. */
export function YourTurnRecord() {
  const t = useDraft();
  return (
    <div className="flex items-start gap-3 rounded-xl border border-cyan/40 bg-cyan-soft px-3.5 py-3">
      <Hand className="mt-0.5 size-4 shrink-0 text-cyan-ink" />
      <div className="min-w-0 flex-1 text-xs leading-5">
        <div className="font-medium text-foreground">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
        <div className="text-muted">{t('在 Chrome 的弹出窗口里自己完成，然后在这里回复，Agent 再继续。Agent 不输入密码、验证码或人机验证。', 'Finish it yourself in the pop-up in Chrome, then reply here and the Agent goes on. Agents never enter passwords, codes, or CAPTCHAs.')}</div>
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

/** The live lease above the composer while this chat holds the browser. The time is its own element
 *  so a narrow chat truncates the browser's name, never the time left. */
export function LeaseBar({ ending }: { ending?: 'idle' | 'max' }) {
  const t = useDraft();
  const proto = usePrototype();
  const count = proto.tabs?.length ?? 2;
  const soon = ending ?? proto.ending;
  return (
    <div className={cn('flex items-center gap-3 rounded-xl border px-3.5 py-2', soon ? 'border-gold/40 bg-gold-soft' : 'border-cyan/40 bg-cyan-soft')}>
      <StatusDot tone="running" />
      <span className="min-w-0 flex-1 truncate text-xs text-foreground">
        {t(`正在使用 ${BROWSER} · ${count} 个标签页`, `Using ${BROWSER} · ${count} ${count === 1 ? 'tab' : 'tabs'}`)}
      </span>
      <span className={cn('shrink-0 text-xs font-medium', soon ? 'text-gold-ink' : 'text-foreground')}>
        {soon === 'max' ? t('1 分钟后收回 · 满 60 分钟', 'Ends in 1 min · 60 min reached') : soon === 'idle' ? t('1 分钟后收回 · 闲置', 'Ends in 1 min · idle') : t(`最多 ${proto.minutesLeft} 分钟`, `Up to ${proto.minutesLeft} min`)}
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
      <div className="grid grid-cols-[2rem_1fr_1.5fr] gap-3 border-b border-border bg-field px-3.5 py-2 text-2xs font-medium uppercase tracking-wide text-muted">
        <span />
        <span>{t('扩展里', 'In the extension')}</span>
        <span>{t('会话记录里（卡片摘要）', 'In the chat record (card summary)')}</span>
      </div>
      {reasons.map((reason, index) => (
        <div key={index} className="grid grid-cols-[2rem_1fr_1.5fr] items-start gap-3 border-b border-border px-3.5 py-2.5 text-xs leading-5 last:border-b-0">
          <span className="mt-0.5 text-muted">{reason.icon}</span>
          <span className="text-foreground">{reason.popup}{reason.only && <span className="mt-0.5 block text-2xs text-muted">{reason.only === 'local' ? t('只用于在电脑前交出', 'Hand-over at the computer only') : t('只用于远程交出', 'Remote hand-over only')}</span>}</span>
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
export function BrowserDeviceDetail({ inUse = true }: { inUse?: boolean }) {
  const t = useDraft();
  return (
    <div className="w-full max-w-md overflow-hidden rounded-xl border border-edge bg-background shadow-elevation-2">
      <div className="flex items-center gap-3.5 px-6 pb-4 pt-6">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-muted"><Globe size={18} /></span>
        <div className="min-w-0">
          <div className="truncate text-[15px] font-semibold">{BROWSER}</div>
          <div className="mt-0.5 truncate text-[12px] text-muted">{t('Avibe 扩展 1.0.0', 'Avibe extension 1.0.0')}</div>
        </div>
      </div>
      <dl className="grid grid-cols-[72px_minmax(0,1fr)] gap-x-4 gap-y-1.5 border-t border-border px-6 py-3.5 text-[12px]">
        <dt className="text-muted">{t('连接', 'Connection')}</dt><dd>{t('在线 · 经隧道 110 ms', 'Online · via tunnel 110 ms')}</dd>
        <dt className="text-muted">{t('登录于', 'Signed in')}</dt><dd>{t('12 月 8 日', 'Dec 8')}</dd>
      </dl>
      <div className="border-t border-border">
        <div className="px-6 pb-1 pt-3.5 text-[11px] font-semibold text-muted">{t('功能', 'Functions')}</div>
        <div className="px-6 py-2.5">
          <div className="flex items-center gap-3">
            <AppWindow className="size-4 shrink-0 text-muted" />
            <div className="min-w-0 flex-1">
              <div className="text-[13px] font-medium text-foreground">{t('浏览器标签页', 'Browser tabs')}</div>
              <div className="text-[11px] leading-relaxed text-muted">
                {inUse
                  ? t('「整理 11 月报销」· Vibey 正在使用 · 2 个标签页 · 最多还剩 41 分钟', '“November expenses” · Vibey is using it · 2 tabs · up to 41 min left')
                  : t('Agent 请求后，你在 Chrome 里交出标签页才会使用', 'Used only after an Agent asks and you hand over a tab in Chrome')}
              </div>
            </div>
            {inUse ? <Button size="compact" variant="outline"><Undo2 />{t('收回', 'Take back')}</Button> : <span className="shrink-0 text-[12px] text-muted">{t('空闲', 'Idle')}</span>}
          </div>
        </div>
        <div className="h-2" />
      </div>
      <div className="flex flex-col gap-2 border-t border-border px-6 py-4 md:flex-row md:items-center md:justify-between">
        <p className="text-[11px] leading-relaxed text-muted md:max-w-[250px]">
          {t(`只断开这个浏览器和 ${MAX.name} 的连接${inUse ? '，正在进行的交出随即收回' : ''}。它和 CoinSummer 等其他实例的连接不受影响；要全部断开，在扩展里退出账号。`, `Disconnects this browser from ${MAX.name} only${inUse ? ' and takes back the hand-over in progress' : ''}. Its links to CoinSummer and other instances stay; to drop them all, sign out in the extension.`)}
        </p>
        <Button variant="destructive-soft" size="sm" className="shrink-0"><Trash2 />{t('移除', 'Remove')}</Button>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* iPhone: approving a remote hand-over                                */
/* ------------------------------------------------------------------ */

export type RemoteApprovalState = 'approve' | 'active' | 'ended';

/** The card the iPhone App shows for a remote hand-over (owner, 2026-12-10 15:09), drawn like the
 *  shipped Health request card. Approve opens the system's Face ID prompt; nothing is handed over
 *  without it. It covers only tabs the extension opens for the Agent in a new group. */
export function RemoteApprovalCard({ state, request = REQUEST_REMOTE }: { state: RemoteApprovalState; request?: TabRequest }) {
  const t = useDraft();
  const proto = usePrototype();
  const reason = endReasonCopy(t)[proto.endReason ?? 12];
  const site = request.site ?? 'billing.example.test';
  return (
    <div className="flex flex-col gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className="flex items-start gap-3">
        <div className={cn('flex size-9 shrink-0 items-center justify-center rounded-lg', state === 'ended' ? 'bg-field text-muted' : 'bg-cyan-soft text-cyan-ink')}>
          <AppWindow className="size-4" />
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-xs text-muted">{t('远程交出浏览器', 'Remote browser hand-over')}</span>
            {state === 'active' && <Badge variant="success">{t('使用中', 'In use')}</Badge>}
            {state === 'ended' && <Badge variant="secondary">{t('已收回', 'Taken back')}</Badge>}
          </div>
          <span className="text-health-metric font-semibold text-foreground">{site}</span>
          <span className="text-xs leading-5 text-muted">{t(`在 ${BROWSER} 新开标签页，可以用已登录状态`, `New tabs in ${BROWSER}, with your sign-ins`)}</span>
        </div>
      </div>
      <dl className="grid grid-cols-[3.5rem_minmax(0,1fr)] gap-x-3 gap-y-1 rounded-lg bg-field px-3 py-2 text-xs leading-5">
        <dt className="text-muted">{t('实例', 'Instance')}</dt><dd className="truncate">{request.instance.name} · <span className="font-mono text-2xs text-muted">{hostOf(request.instance.origin)}</span></dd>
        <dt className="text-muted">{t('会话', 'Chat')}</dt><dd className="truncate">{say(t, request.session)}</dd>
        <dt className="text-muted">Agent</dt><dd className="truncate">{request.agent}</dd>
      </dl>
      {state === 'approve' && (
        <>
          <p className="text-xs leading-5 text-muted">{t('只开一个新的 Avibe 标签组，你已经打开的标签页不会交出。不限时：Agent 做完、你收回或浏览器断开时结束。付款、发送、删除、改密码或两步验证设置前，Agent 先在会话里问你。', 'Only a new Avibe tab group is opened; tabs you already have open are not handed over. No time limit: it ends when the Agent finishes, you take it back, or the browser disconnects. The Agent asks in the chat before paying, sending, deleting, or changing a password or two-step settings.')}</p>
          <div className="flex gap-2">
            <Button size="sm" className="flex-1" onClick={proto.on('approve-remote', request.id)}><ScanFace />{t('用 Face ID 批准', 'Approve with Face ID')}</Button>
            <Button size="sm" variant="ghost" onClick={proto.on('decline-remote', request.id)}>{t('拒绝', 'Decline')}</Button>
          </div>
        </>
      )}
      {state === 'active' && (
        <div className="flex items-center gap-3">
          <span className="min-w-0 flex-1 text-xs leading-5 text-muted">{t('11:02 起 · 不限时 · Chrome 顶部显示调试提示', 'Since 11:02 · no time limit · Chrome shows its debugging bar')}</span>
          <Button size="sm" variant="outline" className="shrink-0" onClick={proto.on('take-back-iphone', request.id)}><Undo2 />{t('收回', 'Take back')}</Button>
        </div>
      )}
      {state === 'ended' && <span className="text-xs leading-5 text-muted">{t(`${reason.short} · 11:02–11:40 · 9 步`, `${reason.short} · 11:02–11:40 · 9 steps`)}</span>}
    </div>
  );
}
