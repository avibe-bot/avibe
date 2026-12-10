// Browser extension (#4862), second design round: the extension's own popup, the tab request card in
// the chat, and the records the instance writes into the chat while a browser is handed over. None of
// it exists yet. The popup is the extension's own interface (Chrome draws only its frame); it uses
// Avibe's tokens and primitives so it reads as Avibe. Contract: docs/plans/device-browser-extension.md.
// Every name, address, and site here is made up (example.test, sample instances).
import type { ReactNode } from 'react';
import {
  AppWindow,
  Ban,
  Building2,
  Check,
  Clock,
  CreditCard,
  Download,
  Eye,
  Globe,
  Hand,
  Info,
  KeyRound,
  Link2,
  Lock,
  LogOut,
  MousePointerClick,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  TriangleAlert,
  Undo2,
  UserRound,
  WifiOff,
} from 'lucide-react';

import logo from '@/assets/logo.png';
import { StatusDot } from '@/components/SidebarStatusRow';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';

type T = ReturnType<typeof useDraft>;

/* ------------------------------------------------------------------ */
/* Sample data                                                         */
/* ------------------------------------------------------------------ */

export const ACCOUNT = 'max@example.test';
type InstanceKind = 'personal' | 'organization';
type Instance = { name: string; kind: InstanceKind; origin: string };
const MAX: Instance = { name: 'Max', kind: 'personal', origin: 'https://max-app.avibe.bot' };
const ORG: Instance = { name: 'CoinSummer', kind: 'organization', origin: 'https://coinsummer-app.avibe.bot' };
const STUDIO: Instance = { name: 'Studio Lab', kind: 'organization', origin: 'https://studio-lab.example.test' };
const BROWSER = 'Chrome · MacBook Pro';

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

type RowStatus = 'online' | 'offline' | 'update-instance' | 'connect' | 'none';

/** One instance: its name, whose it is, and the full origin the extension talks to. */
function InstanceRow({ instance, status = 'none', action }: { instance: Instance; status?: RowStatus; action?: ReactNode }) {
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

/** Who is asking: the instance with its origin, the Session title, and the Agent. */
function Requester({ instance, session, agent, ask, when }: { instance: Instance; session: string; agent: string; ask?: string; when: string }) {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-2.5">
      <div className="flex items-center gap-2 text-xs text-muted">
        {instance.kind === 'personal' ? <UserRound className="size-3.5" /> : <Building2 className="size-3.5" />}
        <span className="font-medium text-foreground">{instance.name}</span>
        <span className="truncate font-mono text-2xs">{instance.origin}</span>
      </div>
      <div>
        <div className="text-sm font-semibold leading-snug">{session}</div>
        <div className="mt-0.5 text-xs text-muted">{t(`${agent} · ${when}请求`, `${agent} · asked ${when}`)}</div>
      </div>
      {ask && <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-foreground"><span className="text-muted">{t('Agent 说：', 'The Agent says: ')}</span>{ask}</div>}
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

/* ------------------------------------------------------------------ */
/* Popup states                                                        */
/* ------------------------------------------------------------------ */

export type PopupState =
  | 'signed-out'
  | 'connect'
  | 'not-connected'
  | 'idle'
  | 'new-instance'
  | 'manage'
  | 'request'
  | 'cannot-hand-over'
  | 'two-requests'
  | 'active'
  | 'your-turn'
  | 'ended'
  | 'restored'
  | 'blocked'
  | 'update'
  | 'unsupported';

const SESSION = '整理 11 月报销';
const SESSION_EN = 'November expenses';

export function ExtensionPopup({ state }: { state: PopupState }) {
  const t = useDraft();
  const session = t(SESSION, SESSION_EN);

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
          <Button variant="brand" className="w-full">{t('登录 Avibe 账号', 'Sign in to Avibe')}</Button>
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
            <Button variant="brand" className="flex-1">{t('连接这 2 个实例', 'Connect these 2 instances')}</Button>
            <Button variant="ghost">{t('暂不', 'Not now')}</Button>
          </div>
          <SecurityLine />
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
          <Button variant="brand" className="w-full">{t('连接实例', 'Connect instances')}</Button>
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
                <Button size="xs" variant="default">{t('连接', 'Connect')}</Button>
                <Button size="xs" variant="ghost">{t('不连接', 'Don’t connect')}</Button>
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
      return (
        <Popup footer={footerLinks(t, false)}>
          <Title sub={t('断开后，那个实例删除这个浏览器的连接，它的 Agent 再也请求不到。', 'Disconnecting deletes this browser’s link on that instance; its Agents can no longer ask.')}>{t('管理实例', 'Manage instances')}</Title>
          <List>
            <InstanceRow instance={MAX} status="online" action={<Button size="compact" variant="outline">{t('断开', 'Disconnect')}</Button>} />
            <InstanceRow instance={ORG} status="offline" action={<Button size="compact" variant="outline">{t('断开', 'Disconnect')}</Button>} />
            <InstanceRow instance={STUDIO} action={<Button size="compact" variant="default">{t('连接', 'Connect')}</Button>} />
          </List>
          <Button variant="ghost" className="justify-start gap-2 text-muted"><LogOut className="size-4" />{t('退出账号并断开全部实例', 'Sign out and disconnect all')}</Button>
        </Popup>
      );

    case 'request':
      return (
        <Popup footer={footerLinks(t)}>
          <SectionLabel>{t('请求这个标签页', 'Asking for this tab')}</SectionLabel>
          <Requester instance={MAX} session={session} agent="Vibey" when={t('1 分钟前', '1 min ago')} ask={t('请把账单网站的标签页交给我，我下载上个月的发票。', 'Please hand me the billing site’s tab so I can download last month’s invoice.')} />
          <ThisTab title={t('账单与发票 · Example Cloud', 'Billing and invoices · Example Cloud')} origin="https://billing.example.test/invoices" />
          <Note>
            {t(
              '交出后：这个标签页移进 Avibe 标签组；Chrome 会在顶部提示正在调试，点那里的「取消」也会收回。Agent 能像你一样操作组里的页面，包括已登录的网站；付款、发送、删除、改密码前先在会话里问你。闲置 10 分钟或满 60 分钟自动收回。',
              'After you hand it over: the tab moves into the Avibe tab group, and Chrome shows a debugging bar at the top; its Cancel also takes the tab back. The Agent can do what you can on pages in the group, including signed-in sites, and asks in the chat before paying, sending, deleting, or changing a password. It ends after 10 idle minutes or 60 minutes in all.',
            )}
          </Note>
          <div className="flex gap-2">
            <Button variant="brand" className="flex-1">{t('交出这个标签页', 'Hand over this tab')}</Button>
            <Button variant="ghost">{t('拒绝', 'Decline')}</Button>
          </div>
        </Popup>
      );

    case 'cannot-hand-over':
      return (
        <Popup footer={footerLinks(t)}>
          <SectionLabel>{t('请求这个标签页', 'Asking for this tab')}</SectionLabel>
          <Requester instance={MAX} session={session} agent="Vibey" when={t('1 分钟前', '1 min ago')} />
          <ThisTab title={t('扩展程序', 'Extensions')} origin="chrome://extensions" />
          <Note tone="warning" icon={<TriangleAlert className="size-3.5" />}>
            <div className="font-medium">{t('这个标签页不能交出', 'This tab cannot be handed over')}</div>
            <div className="mt-0.5 text-muted">{t('Chrome 自己的页面（chrome://）、应用商店页面，以及开着开发者工具的标签页，扩展都不能操作。到要用的网页标签页上再点开这里。', 'Chrome’s own pages (chrome://), store pages, and tabs with Developer Tools open cannot be operated by extensions. Open this again on the web page you want to hand over.')}</div>
          </Note>
          <Button variant="ghost" className="self-start">{t('拒绝这个请求', 'Decline the request')}</Button>
        </Popup>
      );

    case 'two-requests':
      return (
        <Popup footer={footerLinks(t)}>
          <Title sub={t('一次只交给一个会话。交出一个后，另一个会看到「浏览器在用」，5 分钟内没交出就过期。', 'One chat at a time. After you hand over one, the other sees “browser in use” and expires after 5 minutes.')}>
            {t('2 个请求，交给哪一个？', '2 requests: which one gets this tab?')}
          </Title>
          <ThisTab title={t('账单与发票 · Example Cloud', 'Billing and invoices · Example Cloud')} origin="https://billing.example.test/invoices" tag={t('这个标签页', 'This tab')} />
          <div className="flex flex-col gap-3 rounded-xl border border-edge bg-surface p-3">
            <Requester instance={MAX} session={session} agent="Vibey" when={t('1 分钟前', '1 min ago')} />
            <div className="flex gap-2">
              <Button size="sm" variant="brand" className="flex-1">{t('交出这个标签页', 'Hand over this tab')}</Button>
              <Button size="sm" variant="ghost">{t('拒绝', 'Decline')}</Button>
            </div>
          </div>
          <div className="flex flex-col gap-3 rounded-xl border border-edge bg-surface p-3">
            <Requester instance={ORG} session={t('竞品定价表', 'Competitor pricing')} agent="Research" when={t('刚刚', 'just now')} />
            <div className="flex gap-2">
              <Button size="sm" variant="outline" className="flex-1">{t('交出这个标签页', 'Hand over this tab')}</Button>
              <Button size="sm" variant="ghost">{t('拒绝', 'Decline')}</Button>
            </div>
          </div>
        </Popup>
      );

    case 'active':
    case 'your-turn':
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex items-center gap-2">
            <Badge variant="success">{t('已交出', 'Handed over')}</Badge>
            <span className="text-xs text-muted">{t('11:02 起', 'since 11:02')}</span>
          </div>
          <div>
            <div className="text-sm font-semibold">{session}</div>
            <div className="mt-0.5 text-xs text-muted">Vibey · Max · <span className="font-mono text-2xs">max-app.avibe.bot</span></div>
          </div>
          {state === 'your-turn' && (
            <Note tone="turn" icon={<KeyRound className="size-3.5" />}>
              <div className="font-medium">{t('轮到你：accounts.example.test 要两步验证', 'Your turn: accounts.example.test asks for two-step verification')}</div>
              <div className="mt-0.5 text-muted">{t('在那个窗口里自己完成，再回会话让 Agent 继续。Agent 不会输入验证码、密码或人机验证。', 'Finish it yourself in that window, then tell the Agent in the chat to go on. The Agent never enters codes, passwords, or CAPTCHAs.')}</div>
            </Note>
          )}
          <div className="flex flex-col gap-1.5">
            <SectionLabel>{t('Avibe 标签组', 'Avibe tab group')}</SectionLabel>
            <ThisTab title={t('账单与发票 · Example Cloud', 'Billing and invoices · Example Cloud')} origin="https://billing.example.test/invoices" />
            <ThisTab title={t('登录 · Example Accounts', 'Sign in · Example Accounts')} origin="https://accounts.example.test/oauth" tag={t('弹出窗口', 'Pop-up')} />
          </div>
          {state === 'active' && (
            <div className="flex items-center gap-2 text-xs text-muted">
              <Download className="size-3.5 shrink-0" />
              <span className="truncate">{t('已下载到这台电脑：invoice-2026-11.pdf', 'Downloaded to this computer: invoice-2026-11.pdf')}</span>
            </div>
          )}
          <div className="flex items-start gap-2 text-xs leading-5 text-muted">
            <Clock className="mt-0.5 size-3.5 shrink-0" />
            <span><span className="font-medium text-foreground">{t('还剩 41 分钟', '41 minutes left')}</span>{t(' · 闲置 10 分钟自动收回，最晚 12:02', ' · ends after 10 idle minutes, at 12:02 at the latest')}</span>
          </div>
          <Button variant="outline" className="w-full"><Undo2 className="size-4" />{t('收回', 'Take back')}</Button>
          <p className="text-2xs leading-4 text-muted">{t('关掉组里所有标签页、点 Chrome 调试提示上的「取消」，也会收回。', 'Closing every tab in the group, or Cancel on Chrome’s debugging bar, also takes it back.')}</p>
        </Popup>
      );

    case 'ended':
      return (
        <Popup footer={footerLinks(t)}>
          <div className="flex flex-col items-center gap-2 py-2 text-center">
            <div className="flex size-10 items-center justify-center rounded-xl bg-mint-soft text-mint-ink"><Check className="size-5" /></div>
            <div className="text-base font-semibold">{t('已收回', 'Taken back')}</div>
            <p className="text-xs leading-5 text-muted">{t('闲置了 10 分钟，自动收回。Avibe 标签组已解散，标签页都还在你这里。', 'Nothing happened for 10 minutes, so it ended. The Avibe tab group is gone; the tabs stay with you.')}</p>
          </div>
          <div className="rounded-lg bg-field px-3 py-2 text-xs leading-5 text-muted">
            {t(`${SESSION} · Vibey · Max · 11:02–11:31 · 14 步。会话里也记下了这次结束。`, `${SESSION_EN} · Vibey · Max · 11:02–11:31 · 14 steps. The chat records the end too.`)}
          </div>
        </Popup>
      );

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
          <Button variant="default" className="w-full"><RefreshCw className="size-4" />{t('更新扩展', 'Update the extension')}</Button>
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
 *  instance keys the account service signs and the extension pins). It promises page content only:
 *  the network still sees that a connection exists. */
function SecurityLine() {
  const t = useDraft();
  return (
    <div className="flex items-start gap-2 text-2xs leading-4 text-muted">
      <Lock className="mt-px size-3 shrink-0" />
      <span>{t('页面内容加密传输，只有这个浏览器和你连接的实例能看到。', 'Page content is encrypted so that only this browser and the instances you connect can see it.')}</span>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Chat: the tab request card                                          */
/* ------------------------------------------------------------------ */

export type TabCardState =
  | 'waiting'
  | 'active'
  | 'ended'
  | 'declined'
  | 'expired'
  | 'no-browser'
  | 'offline'
  | 'busy'
  | 'update'
  | 'blocked';

/** The card the instance writes into the chat when an Agent asks for a tab (like the Health request
 *  card): one per request, it follows the request and then the lease to its end. */
export function TabRequestCard({ state }: { state: TabCardState }) {
  const t = useDraft();
  const badge: Record<TabCardState, { variant: 'info' | 'success' | 'secondary' | 'warning'; text: string }> = {
    waiting: { variant: 'info', text: t('等你交出', 'Waiting for you') },
    active: { variant: 'success', text: t('使用中', 'In use') },
    ended: { variant: 'secondary', text: t('已收回', 'Taken back') },
    declined: { variant: 'secondary', text: t('已拒绝', 'Declined') },
    expired: { variant: 'secondary', text: t('已过期', 'Expired') },
    'no-browser': { variant: 'warning', text: t('没有浏览器', 'No browser') },
    offline: { variant: 'warning', text: t('浏览器不在线', 'Browser offline') },
    busy: { variant: 'warning', text: t('浏览器在用', 'Browser in use') },
    update: { variant: 'warning', text: t('需要更新', 'Update needed') },
    blocked: { variant: 'warning', text: t('被组织策略限制', 'Blocked by organization') },
  };
  const main: Record<TabCardState, string> = {
    waiting: BROWSER,
    active: t('billing.example.test 等 2 个标签页', 'billing.example.test and 1 more tab'),
    ended: t('billing.example.test 等 2 个标签页', 'billing.example.test and 1 more tab'),
    declined: BROWSER,
    expired: BROWSER,
    'no-browser': t('还没有连接浏览器', 'No browser connected'),
    offline: BROWSER,
    busy: BROWSER,
    update: BROWSER,
    blocked: BROWSER,
  };
  const note: Record<TabCardState, string> = {
    waiting: t('在 Chrome 打开要交出的标签页，点 Avibe 扩展图标，选「交出这个标签页」。5 分钟内有效。', 'In Chrome, open the tab to hand over, click the Avibe extension icon, and choose “Hand over this tab”. Valid for 5 minutes.'),
    active: t('11:02 交出 · 还剩 41 分钟 · 闲置 10 分钟自动收回，最晚 12:02', 'Handed over at 11:02 · 41 minutes left · ends after 10 idle minutes, at 12:02 at the latest'),
    ended: t('你在 Chrome 里收回了 · 11:02–11:31 · 14 步', 'You took it back in Chrome · 11:02–11:31 · 14 steps'),
    declined: t('你在 Chrome 里拒绝了这次请求。', 'You declined this request in Chrome.'),
    expired: t('5 分钟内没有交出，请求已过期。', 'Nothing was handed over within 5 minutes.'),
    'no-browser': t('在 Chrome 安装 Avibe 扩展并登录账号后，Agent 才能请求标签页。', 'Install the Avibe extension in Chrome and sign in; then Agents can ask for a tab.'),
    offline: t('那台电脑上的 Chrome 没有打开。打开后请求会送到，5 分钟内有效。', 'Chrome on that computer is not open. The request arrives once it is, within 5 minutes.'),
    busy: t('另一个会话正在用这个浏览器。那边收回后，你才能在 Chrome 里交出。', 'Another chat is using this browser. You can hand over a tab once that one is taken back.'),
    update: t('那台电脑上的 Avibe 扩展版本太旧，在 Chrome 里更新扩展后再试。', 'The Avibe extension on that computer is too old. Update it in Chrome, then try again.'),
    blocked: t('那台电脑的 Chrome 由组织管理，策略不允许扩展使用调试权限。', 'Chrome on that computer is managed, and its policy does not allow the debugger permission.'),
  };
  const action: Partial<Record<TabCardState, ReactNode>> = {
    waiting: <Button size="compact" variant="ghost">{t('取消请求', 'Cancel request')}</Button>,
    active: <Button size="compact" variant="outline"><Undo2 />{t('收回', 'Take back')}</Button>,
    'no-browser': <Button size="compact" variant="outline-cyan">{t('获取 Avibe 扩展', 'Get the Avibe extension')}</Button>,
  };
  const live = state === 'waiting' || state === 'active';
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
      <div className={cn('flex size-9 shrink-0 items-center justify-center rounded-lg', live ? 'bg-cyan-soft text-cyan-ink' : 'bg-field text-muted')}>
        {state === 'offline' ? <WifiOff className="size-4" /> : state === 'blocked' ? <ShieldAlert className="size-4" /> : <AppWindow className="size-4" />}
      </div>
      <div className="flex min-w-0 flex-1 basis-(--health-card-copy-basis) flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted">{t('浏览器标签页', 'Browser tab')}</span>
          <Badge variant={badge[state].variant}>{badge[state].text}</Badge>
        </div>
        <span className="text-health-metric font-semibold text-foreground">{main[state]}</span>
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

type Step = { at: string; text: string; site: string; marks?: Mark[]; kind?: 'step' | 'read' | 'turn' | 'download' };

/** The steps of one hand-over, as the instance recorded them (the Agent cannot write these). */
export function BrowserStepsRecord({ variant = 'steps' }: { variant?: 'steps' | 'payment' }) {
  const t = useDraft();
  const steps: Step[] = variant === 'payment'
    ? [
      { at: '11:12', text: t('打开', 'Opened'), site: 'billing.example.test/plan' },
      { at: '11:12', text: t('点击「升级到年付」', 'Clicked “Switch to yearly”'), site: 'billing.example.test/plan' },
      { at: '11:13', text: t('打开结账页，没有提交', 'Opened checkout, nothing submitted'), site: 'pay.example.test/checkout', marks: ['payment', 'firstVisit'] },
    ]
    : [
      { at: '11:02', text: t('读取页面', 'Read the page'), site: 'billing.example.test/invoices', kind: 'read' },
      { at: '11:03', text: t('点击「11 月」', 'Clicked “November”'), site: 'billing.example.test/invoices' },
      { at: '11:03', text: t('打开弹出窗口', 'A pop-up opened'), site: 'accounts.example.test/oauth', marks: ['popup', 'signIn', 'firstVisit'] },
      { at: '11:04', text: t('停下，等你完成两步验证', 'Stopped for your two-step verification'), site: 'accounts.example.test/oauth', kind: 'turn' },
      { at: '11:07', text: t('下载 invoice-2026-11.pdf（284 KB）到这台电脑的「下载」', 'Downloaded invoice-2026-11.pdf (284 KB) to this computer’s Downloads'), site: 'billing.example.test/invoices', kind: 'download' },
    ];
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <div className="flex items-center gap-2 border-b border-border px-3.5 py-2 text-xs text-muted">
        <AppWindow className="size-3.5" />
        <span className="font-medium text-foreground">{BROWSER}</span>
        <span>· {t('Avibe 记录', 'Recorded by Avibe')}</span>
        <span className="ml-auto">{variant === 'payment' ? t('3 步', '3 steps') : t('5 步 · 全部', '5 steps · All')}</span>
      </div>
      <ol className="divide-y divide-border">
        {steps.map((step, index) => (
          <li key={index} className="flex items-start gap-3 px-3.5 py-2">
            <span className="w-10 shrink-0 pt-0.5 font-mono text-2xs text-muted">{step.at}</span>
            <span className={cn('mt-0.5 shrink-0', step.kind === 'turn' ? 'text-cyan-ink' : 'text-muted')}>
              {step.kind === 'turn' ? <Hand className="size-3.5" /> : step.kind === 'read' ? <Eye className="size-3.5" /> : step.kind === 'download' ? <Download className="size-3.5" /> : <MousePointerClick className="size-3.5" />}
            </span>
            <div className="min-w-0 flex-1">
              <div className={cn('text-xs leading-5', step.kind === 'turn' ? 'font-medium text-foreground' : 'text-foreground')}>{step.text}</div>
              <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                <span className="truncate font-mono text-2xs text-muted">{step.site}</span>
                {step.marks?.map((mark) => <MarkBadge key={mark} mark={mark} />)}
              </div>
            </div>
          </li>
        ))}
      </ol>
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

/** The live lease above the composer while this chat holds the browser. */
export function LeaseBar() {
  const t = useDraft();
  return (
    <div className="flex items-center gap-3 rounded-xl border border-cyan/40 bg-cyan-soft px-3.5 py-2">
      <StatusDot tone="running" />
      <span className="min-w-0 flex-1 truncate text-xs text-foreground">
        {t(`正在使用 ${BROWSER} · 2 个标签页 · 还剩 41 分钟（闲置 10 分钟自动收回）`, `Using ${BROWSER} · 2 tabs · 41 minutes left (ends after 10 idle minutes)`)}
      </span>
      <Button size="2xs" variant="outline"><Undo2 />{t('收回', 'Take back')}</Button>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* How a hand-over ends: the extension's line and the chat's record    */
/* ------------------------------------------------------------------ */

type EndReason = { icon: ReactNode; popup: string; chat: string };

export function EndReasons() {
  const t = useDraft();
  const reasons: EndReason[] = [
    { icon: <Undo2 className="size-4" />, popup: t('你收回了。', 'You took it back.'), chat: t('你在 Chrome 里收回了浏览器。', 'You took the browser back in Chrome.') },
    { icon: <Undo2 className="size-4" />, popup: t('你在会话里收回了。', 'You took it back from the chat.'), chat: t('你在会话里收回了浏览器。', 'You took the browser back from this chat.') },
    { icon: <Ban className="size-4" />, popup: t('你点了 Chrome 调试提示上的「取消」。', 'You pressed Cancel on Chrome’s debugging bar.'), chat: t('你在 Chrome 的调试提示上点了「取消」，浏览器已收回。', 'You pressed Cancel on Chrome’s debugging bar; the browser was taken back.') },
    { icon: <AppWindow className="size-4" />, popup: t('Avibe 标签组里没有标签页了。', 'No tab is left in the Avibe group.'), chat: t('Avibe 标签组里的标签页都关掉或拖出了，浏览器已收回。', 'Every tab in the Avibe group was closed or dragged out; the browser was taken back.') },
    { icon: <Clock className="size-4" />, popup: t('闲置了 10 分钟，自动收回。', 'Nothing happened for 10 minutes.'), chat: t('闲置 10 分钟，浏览器自动收回。', 'Idle for 10 minutes; the browser was taken back.') },
    { icon: <Clock className="size-4" />, popup: t('满 60 分钟，自动收回。', 'It reached 60 minutes.'), chat: t('满 60 分钟，浏览器自动收回。Agent 需要时会重新请求。', 'It reached 60 minutes; the browser was taken back. The Agent asks again if it needs more.') },
    { icon: <Hand className="size-4" />, popup: t('这个会话的工作结束了。', 'The chat’s work ended.'), chat: t('这一轮工作结束，浏览器已交还。', 'This run of work ended; the browser was handed back.') },
    { icon: <Link2 className="size-4" />, popup: t('这个实例和浏览器断开了。', 'This instance and the browser were disconnected.'), chat: t('这个浏览器已断开（在扩展里断开，或在设置 › 设备里移除），浏览器已收回。', 'This browser was disconnected (in the extension, or removed in Settings › Devices); it was taken back.') },
    { icon: <RefreshCw className="size-4" />, popup: t('扩展更新或重新加载了。', 'The extension updated or reloaded.'), chat: t('Avibe 扩展更新或重新加载，浏览器已收回。', 'The Avibe extension updated or reloaded; the browser was taken back.') },
    { icon: <WifiOff className="size-4" />, popup: t('Chrome 关闭或电脑睡眠，连接断了。', 'Chrome closed or the computer slept.'), chat: t('和 Chrome · MacBook Pro 的连接断了超过 30 秒（关闭 Chrome 或合盖），浏览器已收回。重新打开不会自动接着用。', 'Lost Chrome · MacBook Pro for over 30 seconds (Chrome closed or the lid shut); the browser was taken back. Reopening does not resume it.') },
    { icon: <RefreshCw className="size-4" />, popup: t('实例重启了。', 'The instance restarted.'), chat: t('实例重启，浏览器已收回。', 'The instance restarted; the browser was taken back.') },
  ];
  return (
    <div className="overflow-hidden rounded-xl border border-edge bg-surface">
      <div className="grid grid-cols-[2rem_1fr_1.5fr] gap-3 border-b border-border bg-field px-3.5 py-2 text-2xs font-medium uppercase tracking-wide text-muted">
        <span />
        <span>{t('扩展里', 'In the extension')}</span>
        <span>{t('会话记录里', 'In the chat record')}</span>
      </div>
      {reasons.map((reason, index) => (
        <div key={index} className="grid grid-cols-[2rem_1fr_1.5fr] items-start gap-3 border-b border-border px-3.5 py-2.5 text-xs leading-5 last:border-b-0">
          <span className="mt-0.5 text-muted">{reason.icon}</span>
          <span className="text-foreground">{reason.popup}</span>
          <span className="text-muted">{reason.chat}</span>
        </div>
      ))}
    </div>
  );
}
