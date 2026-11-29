// Proposed surfaces and faithful Chrome browser chrome mock-ups for the Avibe browser extension
// (#2613, 3.2.11 groundwork). Decisions on 2026-11-30: scope is the Avibe tab group (no per-site
// bar), authorisation uses the Avibe account, fewest words, nothing alarming, brand green unchanged.
//
// Surface map:
// - Faithful Chrome browser chrome mock-ups: ChromeBrowserWindow, ChromeToolbarCorner, InvoicePageMock
// - Proposed Avibe surfaces (tokens & ui primitives only): ExtensionLinkCard, BrowserDeviceDetailDialog,
//   ExtensionPopup, BrowserHandoverPill
import type { ReactNode } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Download,
  FileText,
  Globe,
  Layers,
  Lock,
  LogOut,
  Mail,
  Plus,
  RotateCw,
  Star,
  X,
} from 'lucide-react';

import logo from '@/assets/logo.png';
import { IconTile } from '@/components/devices/parts';
import { StatusDot } from '@/components/SidebarStatusRow';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { KeptTail } from '@/components/ui/kept-tail';
import { useDraft } from './draft';

const TRAFFIC_LIGHTS = ['bg-traffic-close', 'bg-traffic-minimize', 'bg-traffic-zoom'] as const;

export type ChromeTabItem = {
  id: string;
  title: string;
  icon?: 'avibe' | 'mail' | 'bank' | 'invoice' | 'pdf';
  active?: boolean;
  inAvibeGroup?: boolean;
};

function TabFavicon({ icon }: { icon?: ChromeTabItem['icon'] }) {
  if (icon === 'avibe') {
    return <img src={logo} alt="" className="size-3.5 shrink-0 rounded-xs object-contain" />;
  }
  if (icon === 'mail') return <Mail className="size-3.5 shrink-0 text-muted" />;
  if (icon === 'pdf') return <FileText className="size-3.5 shrink-0 text-mint-ink" />;
  if (icon === 'invoice') return <FileText className="size-3.5 shrink-0 text-cyan-ink" />;
  return <Globe className="size-3.5 shrink-0 text-muted" />;
}

/** The Avibe extension button in Chrome's toolbar. Carries a brand-green dot only while a tab group is active. */
function ChromeExtensionIcon({
  state,
  pressed = false,
}: {
  state: 'idle' | 'new' | 'active';
  pressed?: boolean;
}) {
  return (
    <div
      className={`relative grid size-7 place-items-center rounded-md border transition-colors ${
        pressed
          ? 'border-border-strong bg-field-hover'
          : state === 'active'
            ? 'border-mint/40 bg-mint-soft'
            : 'border-transparent bg-transparent'
      }`}
    >
      <img src={logo} alt="Avibe" className="size-4 rounded-xs object-contain" />
      {state === 'active' && (
        <span className="absolute -bottom-0.5 -right-0.5 size-2.5 rounded-full border-2 border-surface bg-primary shadow-glow-dot-mint" />
      )}
      {state === 'new' && (
        <span className="absolute right-0.5 top-0.5 size-1.5 rounded-full bg-primary" />
      )}
    </div>
  );
}

/**
 * Faithful Chrome browser window mock-up (macOS chrome, tab strip with optional brand-green
 * `Avibe` tab group, address bar, optional Chrome-native debugger infobar, and extension toolbar).
 * Wraps either a real shipped Avibe surface or a mock web page.
 */
export function ChromeBrowserWindow({
  url,
  tabs,
  extensionState = 'idle',
  extensionPressed = false,
  debuggingBar = false,
  popup,
  children,
}: {
  url: string;
  tabs: ChromeTabItem[];
  extensionState?: 'idle' | 'new' | 'active';
  extensionPressed?: boolean;
  /** Chrome's own browser-wide debugger infobar (`"Avibe" started debugging this browser [Cancel]`),
   *  shown on every tab while `chrome.debugger` is attached; cannot be restyled or hidden by a store extension. */
  debuggingBar?: boolean;
  popup?: ReactNode;
  children: ReactNode;
}) {
  const d = useDraft();
  const beforeGroup: ChromeTabItem[] = [];
  const inGroup: ChromeTabItem[] = [];
  const afterGroup: ChromeTabItem[] = [];
  for (const tab of tabs) {
    if (tab.inAvibeGroup) inGroup.push(tab);
    else if (inGroup.length === 0) beforeGroup.push(tab);
    else afterGroup.push(tab);
  }

  const renderTab = (tab: ChromeTabItem, grouped: boolean) => (
    <div
      key={tab.id}
      className={`relative flex h-8 min-w-0 max-w-[208px] flex-1 items-center gap-2 rounded-t-lg px-3 text-[12px] ${
        tab.active
          ? 'bg-surface font-medium text-foreground shadow-elevation-0'
          : 'text-muted'
      } ${grouped ? 'border-t-2 border-primary' : ''}`}
    >
      <TabFavicon icon={tab.icon} />
      <span className="min-w-0 flex-1 truncate">{tab.title}</span>
      <X className="size-3 shrink-0 opacity-50" />
    </div>
  );

  return (
    <div className="relative flex h-full w-full flex-col overflow-hidden bg-background text-foreground">
      {/* Chrome tab strip (mock-up of Chrome browser chrome on macOS) */}
      <div className="flex h-10 shrink-0 items-end gap-2 bg-surface-3 px-3 pt-2">
        <div className="flex shrink-0 items-center gap-2 pb-2.5 pl-0.5 pr-2">
          {TRAFFIC_LIGHTS.map((light) => (
            <span key={light} className={`size-3 rounded-full ${light}`} />
          ))}
        </div>

        <div className="flex min-w-0 flex-1 items-end gap-1">
          {beforeGroup.map((tab) => renderTab(tab, false))}

          {inGroup.length > 0 && (
            <div className="flex min-w-0 items-end gap-1">
              <div className="mb-1.5 mr-0.5 flex shrink-0 items-center gap-1 rounded-md bg-primary px-2 py-0.5 text-[11px] font-semibold text-primary-foreground shadow-elevation-0">
                <span className="size-1.5 rounded-full bg-primary-foreground/85" />
                <span>Avibe</span>
              </div>
              <div className="flex min-w-0 items-end gap-0.5 border-b-2 border-primary">
                {inGroup.map((tab) => renderTab(tab, true))}
              </div>
            </div>
          )}

          {afterGroup.map((tab) => renderTab(tab, false))}

          <div className="mb-1.5 ml-1 grid size-6 shrink-0 place-items-center rounded-full text-muted">
            <Plus className="size-3.5" />
          </div>
        </div>
      </div>

      {/* Chrome toolbar & omnibox */}
      <div className="relative z-10 flex h-10 shrink-0 items-center gap-2 border-b border-border bg-surface px-3">
        <div className="flex items-center gap-1 text-muted">
          <span className="grid size-7 place-items-center rounded-full">
            <ArrowLeft className="size-3.5" />
          </span>
          <span className="grid size-7 place-items-center rounded-full opacity-45">
            <ArrowRight className="size-3.5" />
          </span>
          <span className="grid size-7 place-items-center rounded-full">
            <RotateCw className="size-3.5" />
          </span>
        </div>

        <div className="flex h-7 min-w-0 flex-1 items-center gap-2 rounded-full border border-edge bg-field px-3 text-[12px]">
          <Lock className="size-3 shrink-0 text-muted" />
          <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-foreground">
            {url}
          </span>
          <Star className="size-3.5 shrink-0 text-muted" />
        </div>

        <div className="flex shrink-0 items-center gap-1.5 pl-1">
          <ChromeExtensionIcon state={extensionState} pressed={extensionPressed} />
          <div className="grid size-6 place-items-center rounded-full bg-field text-[11px] font-semibold text-muted">
            A
          </div>
        </div>
      </div>

      {/* Chrome's own browser-wide debugger infobar (truthful mock-up of Chrome 158 `ShowGlobally`) */}
      {debuggingBar && (
        <div className="relative z-10 flex h-11 shrink-0 items-center justify-center gap-3 border-b border-border bg-surface px-4 text-[13px] text-foreground">
          <span className="truncate">
            {d('“Avibe”开始调试此浏览器', '"Avibe" started debugging this browser')}
          </span>
          <span className="inline-flex h-7 shrink-0 items-center rounded-full bg-cyan px-3.5 text-[12px] font-medium text-accent-foreground">
            {d('取消', 'Cancel')}
          </span>
          <X className="absolute right-4 size-4 text-muted" />
        </div>
      )}

      {/* Viewport */}
      <div className="relative min-h-0 flex-1 overflow-hidden">
        {children}
      </div>

      {/* Extension popup anchors directly under the Chrome toolbar icon (above any infobar) */}
      {popup && <div className="absolute right-4 top-[86px] z-30">{popup}</div>}
    </div>
  );
}

/**
 * Proposed Avibe page overlay card shown when the signed-in Avibe web page recognises the newly
 * installed browser extension (`把这个浏览器连到 alex？`). Built from Avibe tokens and primitives.
 */
export function ExtensionLinkCard({
  instanceName = 'alex',
  account = 'alex@example.test',
}: {
  instanceName?: string;
  account?: string;
}) {
  const d = useDraft();
  return (
    <div className="w-[336px] rounded-2xl border border-border-strong bg-popover p-4 text-popover-foreground shadow-elevation-3">
      <div className="flex items-start gap-3">
        <div className="grid size-9 shrink-0 place-items-center rounded-xl bg-mint-soft">
          <img src={logo} alt="Avibe" className="size-5 rounded-md object-contain" />
        </div>
        <div className="min-w-0 flex-1">
          <h2 className="text-[14px] font-semibold leading-snug text-foreground">
            {d(`把这个浏览器连到 ${instanceName}？`, `Connect this browser to ${instanceName}?`)}
          </h2>
          <p className="mt-1 text-[12px] leading-relaxed text-muted">
            <KeptTail
              text={d(
                `直接复用当前页面的 ${account} 登录，点一下即可完成连接，扩展里无需再登录。`,
                `Uses your current ${account} sign-in on this page. One click links the extension — no separate sign-in.`,
              )}
            />
          </p>
        </div>
      </div>
      <div className="mt-3.5 flex items-center justify-end gap-2">
        <Button variant="ghost" size="xs">
          {d('暂不', 'Not now')}
        </Button>
        <Button variant="brand" size="xs">
          {d('连接这个浏览器', 'Connect browser')}
        </Button>
      </div>
    </div>
  );
}

/**
 * Proposed detail dialog for a linked browser extension row in Settings › 设备 (`MacBook 上的 Chrome`),
 * built with the exact Dialog, IconTile, and Button primitives used by shipped `DevicesPageView`.
 */
export function BrowserDeviceDetailDialog() {
  const d = useDraft();
  return (
    <Dialog open onOpenChange={() => undefined}>
      <DialogContent className="max-w-md gap-0 p-0 max-md:p-0" closeLabel={d('关闭', 'Close')}>
        <DialogHeader className="px-6 pb-4 pt-6 max-md:px-5 max-md:pt-3">
          <div className="flex items-center gap-3.5">
            <IconTile tone="on">
              <Globe size={18} />
            </IconTile>
            <div className="min-w-0 text-left">
              <DialogTitle className="truncate text-[15px]">
                {d('MacBook 上的 Chrome', 'Chrome on MacBook')}
              </DialogTitle>
              <DialogDescription className="mt-0.5 truncate text-[12px]">
                {d('Avibe 浏览器扩展 0.1.0 · macOS', 'Avibe browser extension 0.1.0 · macOS')}
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <dl className="grid grid-cols-[72px_minmax(0,1fr)] gap-x-4 gap-y-1.5 border-t border-border px-6 py-3.5 text-[12px] max-md:px-5">
          <dt className="text-muted">{d('连接', 'Connection')}</dt>
          <dd className="flex items-center gap-1.5 text-foreground">
            <StatusDot tone="running" />
            <span>{d('已连接', 'Connected')}</span>
          </dd>
          <dt className="text-muted">{d('账号', 'Account')}</dt>
          <dd className="text-foreground">alex@example.test</dd>
          <dt className="text-muted">{d('已连接于', 'Linked')}</dt>
          <dd className="text-foreground">{d('今天 07:32', 'Today 07:32')}</dd>
        </dl>

        <div className="border-t border-border">
          <div className="px-6 pb-1 pt-3.5 text-[11px] font-semibold text-muted max-md:px-5">
            {d('功能', 'Functions')}
          </div>
          <div className="flex items-center gap-3 px-6 py-2.5 max-md:px-5">
            <Layers className="size-4 shrink-0 text-muted" />
            <div className="min-w-0 flex-1">
              <div className="text-[13px] font-medium text-foreground">
                {d('浏览器标签页分组', 'Browser tab group')}
              </div>
              <div className="text-[11px] leading-relaxed text-muted">
                <KeptTail
                  text={d(
                    '由你在浏览器里把标签页交给 Avibe。组外页面碰不到，登录状态留在这台设备上。',
                    'You share tabs from the browser. Nothing outside the group is reachable; sign-ins stay on this device.',
                  )}
                />
              </div>
            </div>
            <span className="shrink-0 text-right text-[12px] text-mint-ink">
              {d('已就绪', 'Ready')}
            </span>
          </div>
          <div className="h-2" />
        </div>

        <div className="border-t border-border pb-2">
          <div className="px-6 pb-1 pt-3.5 text-[11px] font-semibold text-muted max-md:px-5">
            {d('最近', 'Recent')}
          </div>
          <div className="flex items-baseline gap-3 px-6 py-1.5 max-md:px-5">
            <span className="w-20 shrink-0 text-[11px] tabular-nums text-muted">
              {d('今天 07:32', 'Today 07:32')}
            </span>
            <span className="min-w-0 flex-1 text-[12px] leading-relaxed text-foreground">
              {d(
                '已连到 alex（alex@example.test）',
                'Connected to alex (alex@example.test)',
              )}
            </span>
          </div>
        </div>

        <div className="flex flex-col gap-2 border-t border-border px-6 py-4 max-md:px-5 md:flex-row md:items-center md:justify-between">
          <p className="text-[11px] leading-relaxed text-muted md:max-w-[235px]">
            <KeptTail
              text={d(
                '断开后，这个浏览器会立刻失去连接，正在交出的标签页分组也会同时收回。',
                'Disconnecting ends this browser link at once and takes back any shared tab group.',
              )}
            />
          </p>
          <Button variant="destructive-soft" size="sm" className="shrink-0">
            <LogOut />
            {d('断开连接', 'Disconnect')}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/**
 * Proposed quiet hand-over status strip shown in chat above the composer while waiting for a tab
 * or while an Avibe tab group is actively shared with the Session.
 */
export function BrowserHandoverPill({
  mode,
}: {
  mode: 'waiting' | 'active';
}) {
  const d = useDraft();
  return (
    <div className="pointer-events-none absolute inset-x-0 bottom-[132px] z-20 flex justify-center px-6">
      <div className="pointer-events-auto flex max-w-[680px] items-center gap-2.5 rounded-full border border-border-strong bg-popover/95 px-3.5 py-1.5 text-[12px] text-foreground shadow-elevation-2 backdrop-blur-sm">
        <StatusDot tone="running" />
        <Globe className="size-3.5 shrink-0 text-mint-ink" />
        <span className="truncate">
          {mode === 'waiting'
            ? d(
                '等待在「MacBook 上的 Chrome」里点「交给 Avibe」…',
                'Waiting for you to click "Share with Avibe" in Chrome on MacBook…',
              )
            : d(
                'MacBook 上的 Chrome ·「Avibe」分组（2 个标签页）',
                'Chrome on MacBook · "Avibe" group (2 tabs)',
              )}
        </span>
        {mode === 'active' && (
          <Button variant="ghost" size="2xs" className="ml-1 shrink-0 text-muted hover:text-foreground">
            {d('收回', 'Take back')}
          </Button>
        )}
      </div>
    </div>
  );
}

export type ExtensionPopupMode = 'first-time' | 'active' | 'taken-back';

/**
 * Proposed Avibe browser extension popup (`交给 Avibe` / `收回`).
 * Built with Avibe tokens and UI primitives; shown anchored beneath the Chrome extension toolbar icon.
 */
export function ExtensionPopup({
  mode,
  instanceName = 'alex',
}: {
  mode: ExtensionPopupMode;
  instanceName?: string;
}) {
  const d = useDraft();
  return (
    <div className="w-[324px] overflow-hidden rounded-xl border border-border-strong bg-popover text-popover-foreground shadow-elevation-3">
      {/* Header */}
      <div className="flex items-center gap-2.5 border-b border-border px-4 py-3">
        <img src={logo} alt="Avibe" className="size-5 rounded-xs object-contain" />
        <span className="text-[13px] font-semibold text-foreground">Avibe</span>
        <span className="text-[11px] text-muted">· {instanceName}</span>
        <div className="ml-auto">
          {mode === 'active' ? (
            <Badge variant="success">
              <span className="size-1.5 rounded-full bg-primary" />
              {d('使用中', 'Active')}
            </Badge>
          ) : (
            <span className="inline-flex items-center gap-1.5 text-[11px] text-muted">
              <span className="size-1.5 rounded-full bg-primary" />
              {d('已连接', 'Connected')}
            </span>
          )}
        </div>
      </div>

      {/* Body */}
      <div className="space-y-3 px-4 py-3.5">
        {mode === 'first-time' && (
          <>
            <div className="space-y-1">
              <div className="text-[11px] text-muted">
                {d('当前标签页', 'Current tab')}
              </div>
              <div className="flex items-center gap-2 rounded-lg border border-edge bg-field px-2.5 py-2">
                <FileText className="size-3.5 shrink-0 text-cyan-ink" />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[12px] font-medium text-foreground">
                    {d('账单与发票 · Acme Cloud', 'Billing & Invoices · Acme Cloud')}
                  </div>
                  <div className="truncate font-mono text-[11px] text-muted">
                    billing.acme.com/invoices
                  </div>
                </div>
              </div>
            </div>

            <div className="flex items-center justify-between text-[11px] text-muted">
              <span>{d('请求会话', 'Session')}</span>
              <span className="truncate font-medium text-foreground">
                {d('上月云服务发票', "Last month's cloud invoice")}
              </span>
            </div>

            {/* First-time sentence, said once: plain, factual, nothing alarming, including Chrome's own bar. */}
            <div className="space-y-1.5 rounded-lg bg-field px-3 py-2.5 text-[12px] leading-relaxed text-foreground">
              <p>
                <KeptTail
                  text={d(
                    '交出去的标签页分组里，Agent 能做你能做的事，包括已登录的网站。',
                    'In the shared tab group, the Agent can do what you can, including signed-in sites.',
                  )}
                />
              </p>
              <p className="text-[11px] text-muted">
                <KeptTail
                  text={d(
                    '交出期间，Chrome 顶部会显示「“Avibe”开始调试此浏览器」提示条，点上面的「取消」会立刻全部收回。',
                    'While active, Chrome shows “"Avibe" started debugging this browser” across tabs; Cancel there takes everything back.',
                  )}
                />
              </p>
            </div>

            <Button variant="brand" size="sm" className="w-full">
              {d('交给 Avibe', 'Share with Avibe')}
            </Button>
          </>
        )}

        {mode === 'active' && (
          <>
            <div className="flex items-center justify-between text-[11px]">
              <span className="text-muted">{d('当前会话', 'Session')}</span>
              <span className="font-medium text-foreground">
                {d('上月云服务发票', "Last month's cloud invoice")}
              </span>
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-[11px] text-muted">
                <span>{d('Avibe 标签页分组', 'Avibe tab group')}</span>
                <span className="tabular-nums">{d('2 个标签页', '2 tabs')}</span>
              </div>
              <div className="divide-y divide-border overflow-hidden rounded-lg border border-edge bg-field">
                <div className="flex items-center gap-2 px-2.5 py-2">
                  <FileText className="size-3.5 shrink-0 text-cyan-ink" />
                  <span className="min-w-0 flex-1 truncate text-[12px] text-foreground">
                    {d('账单与发票', 'Billing & Invoices')}
                  </span>
                  <span className="shrink-0 font-mono text-[10px] text-muted">
                    billing.acme.com
                  </span>
                </div>
                <div className="flex items-center gap-2 px-2.5 py-2">
                  <FileText className="size-3.5 shrink-0 text-mint-ink" />
                  <span className="min-w-0 flex-1 truncate text-[12px] text-foreground">
                    {d('发票 #2026-10', 'Invoice #2026-10')}
                  </span>
                  <span className="shrink-0 font-mono text-[10px] text-muted">
                    cdn.acme.com
                  </span>
                </div>
              </div>
              <p className="text-[11px] leading-relaxed text-muted">
                {d(
                  '拖进分组或在组内新开的标签页会自动加入；组外标签页不受影响。',
                  'Tabs dragged in or opened here join automatically; tabs outside stay untouched.',
                )}
              </p>
            </div>

            <Button variant="secondary" size="sm" className="w-full">
              {d('收回', 'Take back')}
            </Button>
            <p className="text-center text-[11px] text-muted">
              {d(
                '点 Chrome 提示条的「取消」也会立刻全部收回。',
                "Chrome's Cancel button also takes everything back.",
              )}
            </p>
          </>
        )}

        {mode === 'taken-back' && (
          <>
            <div className="flex items-center gap-2 rounded-lg border border-edge bg-field px-3 py-2.5 text-[12px] text-foreground">
              <Check className="size-3.5 shrink-0 text-mint-ink" />
              <span>
                {d(
                  '已收回，当前没有交出的标签页。',
                  'Taken back. No tabs are shared right now.',
                )}
              </span>
            </div>

            <div className="flex items-center gap-2 px-0.5 text-[12px] text-muted">
              <FileText className="size-3.5 shrink-0 text-cyan-ink" />
              <span className="min-w-0 flex-1 truncate">
                {d('账单与发票 · billing.acme.com', 'Billing & Invoices · billing.acme.com')}
              </span>
            </div>

            <Button variant="brand" size="sm" className="w-full">
              {d('交给 Avibe', 'Share with Avibe')}
            </Button>
          </>
        )}
      </div>
    </div>
  );
}

/**
 * Faithful mock-up of a signed-in SaaS billing page (`billing.acme.com/invoices`) inside Chrome,
 * used behind the extension popup and inside the active/released tab-group frames.
 */
export function InvoicePageMock({
  highlightRow = false,
}: {
  highlightRow?: boolean;
}) {
  const d = useDraft();
  const rows = [
    {
      id: 'INV-2026-1042',
      period: d('2026 年 10 月', 'October 2026'),
      amount: '$148.20',
      status: d('已支付', 'Paid'),
      active: highlightRow,
    },
    {
      id: 'INV-2026-0918',
      period: d('2026 年 9 月', 'September 2026'),
      amount: '$142.00',
      status: d('已支付', 'Paid'),
      active: false,
    },
    {
      id: 'INV-2026-0805',
      period: d('2026 年 8 月', 'August 2026'),
      amount: '$136.50',
      status: d('已支付', 'Paid'),
      active: false,
    },
  ];

  return (
    <div className="flex h-full w-full flex-col bg-background text-foreground">
      {/* Top web app bar */}
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-border bg-surface px-8">
        <div className="flex items-center gap-6">
          <span className="text-[14px] font-semibold tracking-tight text-foreground">
            Acme Cloud
          </span>
          <nav className="flex items-center gap-4 text-[12px] text-muted">
            <span>{d('总览', 'Overview')}</span>
            <span>{d('用量', 'Usage')}</span>
            <span className="font-medium text-foreground">{d('账单与发票', 'Billing & Invoices')}</span>
          </nav>
        </div>
        <span className="text-[12px] text-muted">alex@example.test</span>
      </div>

      {/* Main invoice table */}
      <div className="mx-auto w-full max-w-3xl flex-1 px-8 py-8">
        <div className="flex items-end justify-between">
          <div>
            <h1 className="text-[18px] font-semibold text-foreground">
              {d('发票记录', 'Invoices')}
            </h1>
            <p className="mt-1 text-[12px] text-muted">
              {d('Acme Cloud · 个人工作区', 'Acme Cloud · Personal workspace')}
            </p>
          </div>
          <span className="text-[12px] text-muted">
            {d('本年度合计 $1,426.90', 'Year to date $1,426.90')}
          </span>
        </div>

        <div className="mt-5 overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
          <div className="grid grid-cols-[1.4fr_1.1fr_0.9fr_0.8fr_auto] items-center gap-4 border-b border-border px-5 py-2.5 text-[11px] font-medium text-muted">
            <span>{d('账期', 'Period')}</span>
            <span>{d('发票号', 'Invoice')}</span>
            <span>{d('金额', 'Amount')}</span>
            <span>{d('状态', 'Status')}</span>
            <span className="text-right">{d('文件', 'PDF')}</span>
          </div>

          {rows.map((row) => (
            <div
              key={row.id}
              className={`grid grid-cols-[1.4fr_1.1fr_0.9fr_0.8fr_auto] items-center gap-4 border-b border-border px-5 py-3.5 text-[13px] last:border-b-0 ${
                row.active ? 'bg-mint-soft/45' : ''
              }`}
            >
              <span className="font-medium text-foreground">{row.period}</span>
              <span className="font-mono text-[12px] text-muted">{row.id}</span>
              <span className="tabular-nums font-medium text-foreground">{row.amount}</span>
              <span className="text-[12px] text-muted">{row.status}</span>
              <div className="flex items-center justify-end gap-2">
                {row.active && (
                  <span className="inline-flex items-center gap-1 rounded-full bg-primary px-2 py-0.5 text-[10px] font-semibold text-primary-foreground">
                    Avibe
                  </span>
                )}
                <span
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[12px] ${
                    row.active
                      ? 'border-primary bg-surface font-medium text-foreground ring-2 ring-ring'
                      : 'border-edge bg-field text-muted'
                  }`}
                >
                  <Download className="size-3.5" />
                  PDF
                </span>
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

/**
 * Faithful mock-up of the Chrome Web Store listing behind Chrome's own native extension install
 * permission dialog (`Add "Avibe"?` / `要添加“Avibe”吗？`). Shows Chrome's exact warnings for
 * `debugger` and `tabGroups` with nothing of ours pretending otherwise.
 */
export function ChromeInstallDialogPage() {
  const d = useDraft();
  const permissions = [
    d(
      '读取和更改您在所有网站上的所有数据',
      'Read and change all your data on all websites',
    ),
    d(
      '访问网页调试程序后端',
      'Access the page debugger backend',
    ),
    d(
      '查看和管理您的标签页分组',
      'View and manage your tab groups',
    ),
  ];

  return (
    <div className="relative flex h-full w-full flex-col bg-background text-foreground">
      {/* Chrome Web Store background (faithful mock-up, dimmed behind Chrome's modal dialog) */}
      <div className="flex h-14 shrink-0 items-center justify-between border-b border-border bg-surface px-8 opacity-45">
        <span className="text-[15px] font-medium text-foreground">
          {d('Chrome 应用商店', 'Chrome Web Store')}
        </span>
        <span className="font-mono text-[12px] text-muted">chromewebstore.google.com</span>
      </div>

      <div className="mx-auto w-full max-w-3xl flex-1 px-8 py-10 opacity-45">
        <div className="flex items-center justify-between gap-6 rounded-2xl border border-edge bg-surface p-6">
          <div className="flex items-center gap-4">
            <div className="grid size-14 shrink-0 place-items-center rounded-2xl bg-field">
              <img src={logo} alt="Avibe" className="size-9 rounded-lg object-contain" />
            </div>
            <div>
              <div className="text-[20px] font-semibold text-foreground">Avibe</div>
              <div className="mt-0.5 text-[12px] text-muted">
                {d('由 avibe.bot 提供', 'Offered by avibe.bot')}
              </div>
            </div>
          </div>
          <span className="inline-flex h-9 items-center rounded-full bg-cyan px-5 text-[13px] font-medium text-accent-foreground">
            {d('添加至 Chrome', 'Add to Chrome')}
          </span>
        </div>
        <div className="mt-6 h-44 rounded-2xl border border-edge bg-surface p-6">
          <div className="text-[14px] font-medium text-foreground">
            {d('概览', 'Overview')}
          </div>
          <p className="mt-2 max-w-xl text-[13px] leading-relaxed text-muted">
            {d(
              '让你把选中的标签页分组交给自己的 Avibe Agent 操作。',
              'Share a tab group with your own Avibe Agent.',
            )}
          </p>
        </div>
      </div>

      {/* Chrome's native extension install dialog (truthful mock-up; no Avibe copy or restyling) */}
      <div className="absolute inset-0 z-20 flex items-start justify-center bg-background/55 pt-16 backdrop-blur-[1px]">
        <div
          role="dialog"
          aria-label={d('要添加“Avibe”吗？', 'Add "Avibe"?')}
          className="w-[448px] rounded-2xl border border-border-strong bg-popover p-6 text-popover-foreground shadow-elevation-3"
        >
          <div className="flex items-start justify-between gap-4">
            <h2 className="text-[16px] font-semibold leading-snug text-foreground">
              {d('要添加“Avibe”吗？', 'Add "Avibe"?')}
            </h2>
            <img src={logo} alt="Avibe" className="size-7 shrink-0 rounded-md object-contain" />
          </div>

          <p className="mt-4 text-[13px] text-foreground">
            {d('此扩展程序可以：', 'It can:')}
          </p>
          <ul className="mt-2 list-disc space-y-1.5 pl-5 text-[13px] leading-relaxed text-foreground">
            {permissions.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>

          <div className="mt-6 flex items-center justify-end gap-2">
            <span className="inline-flex h-8 items-center rounded-full border border-border-strong bg-surface px-4 text-[12px] font-medium text-foreground">
              {d('添加扩展程序', 'Add extension')}
            </span>
            <span className="inline-flex h-8 items-center rounded-full bg-cyan px-4 text-[12px] font-medium text-accent-foreground">
              {d('取消', 'Cancel')}
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Faithful mock-up of an ordinary personal inbox tab OUTSIDE the `Avibe` tab group, used to show
 * truthfully that Chrome's browser-wide debugger bar still appears on every tab even though this
 * tab is not part of the shared group.
 */
export function MailOutsidePageMock() {
  const d = useDraft();
  const threads = [
    {
      from: d('林静', 'Lin Jing'),
      subject: d('周四产品评审议程', 'Thursday product review agenda'),
      snippet: d('议程和参考链接已整理好，下午两点会议室见。', 'Agenda and reference links are ready — see you at 2 pm.'),
      time: '07:45',
    },
    {
      from: d('航班提醒', 'Flight Alerts'),
      subject: d('登机口变更通知 · CA1832', 'Gate change notice · CA1832'),
      snippet: d('您的航班登机口已更新为 T3-C18，起飞时间不变。', 'Your gate has been updated to T3-C18. Departure time unchanged.'),
      time: d('昨天', 'Yesterday'),
    },
    {
      from: d('账单中心', 'Billing'),
      subject: d('家庭宽带 10 月账单已出', 'October home broadband statement'),
      snippet: d('本期应缴金额已自动扣款，可在账户中查看明细。', 'Auto-pay completed for this billing cycle.'),
      time: d('11 月 26 日', 'Nov 26'),
    },
  ];

  return (
    <div className="flex h-full w-full flex-col bg-background text-foreground">
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-border bg-surface px-8">
        <div className="flex items-center gap-3">
          <Mail className="size-4 text-muted" />
          <span className="text-[14px] font-semibold text-foreground">
            {d('个人邮箱 · 收件箱', 'Personal Mail · Inbox')}
          </span>
        </div>
        <span className="text-[12px] text-muted">alex@example.test</span>
      </div>

      <div className="mx-auto w-full max-w-3xl flex-1 px-8 py-8">
        <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
          {threads.map((item) => (
            <div
              key={item.subject}
              className="flex items-baseline gap-4 border-b border-border px-5 py-3.5 text-[13px] last:border-b-0"
            >
              <span className="w-28 shrink-0 truncate font-medium text-foreground">
                {item.from}
              </span>
              <div className="min-w-0 flex-1 truncate">
                <span className="font-medium text-foreground">{item.subject}</span>
                <span className="ml-2 text-muted">— {item.snippet}</span>
              </div>
              <span className="shrink-0 text-[11px] tabular-nums text-muted">{item.time}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

