// Sample data and the prototype driver for the browser extension drafts (kit/browser-extension.tsx),
// kept apart so the component file exports components only. Every name, address, and site is made up.
import { createContext, useContext, type ReactNode } from 'react';
import { AppWindow, Ban, Hand, Hourglass, Link2, Power, RefreshCw, Undo2, WifiOff } from 'lucide-react';

import type { useDraft } from './draft';

type T = ReturnType<typeof useDraft>;
export type Text = { zh: string; en: string };

export const ACCOUNT = 'max@example.test';
export const BROWSER = 'Chrome · MacBook Pro';

export type InstanceKind = 'personal' | 'organization';
export type Instance = { id: string; name: string; kind: InstanceKind; origin: string };
export const MAX: Instance = { id: 'max', name: 'Max', kind: 'personal', origin: 'https://max-app.avibe.bot' };
export const ORG: Instance = { id: 'org', name: 'CoinSummer', kind: 'organization', origin: 'https://coinsummer-app.avibe.bot' };
export const STUDIO: Instance = { id: 'studio', name: 'Studio Lab', kind: 'organization', origin: 'https://studio-lab.example.test' };

/** One request for a tab, as the instance describes it to the extension over its link. */
export type TabRequest = {
  id: string;
  instance: Instance;
  session: Text;
  agent: string;
  when: Text;
  /** The Agent's own words: shown as the Agent's, never in place of the fields above. */
  ask?: Text;
  /** Clock time the request lapses (five minutes after it was made). */
  expiresAt: string;
  /** Minutes left, shown only in its last two minutes. */
  expiringIn?: number;
  /** Direct use: the site the Agent opened in its own tab group. */
  site?: string;
};

export const REQUEST_MAX: TabRequest = {
  id: 'max', instance: MAX, session: { zh: '整理 11 月报销', en: 'November expenses' }, agent: 'Vibey',
  when: { zh: '1 分钟前', en: '1 min ago' }, expiresAt: '11:06',
  ask: { zh: '请把账单网站的标签页交给我，我下载上个月的发票。', en: 'Please hand me the billing site’s tab so I can download last month’s invoice.' },
};
export const REQUEST_ORG: TabRequest = {
  id: 'org', instance: ORG, session: { zh: '竞品定价表', en: 'Competitor pricing' }, agent: 'Research',
  when: { zh: '刚刚', en: 'just now' }, expiresAt: '11:07',
  ask: { zh: '需要一个能打开 pricing.example.test 的标签页，我核对三家的报价。', en: 'I need a tab that can open pricing.example.test to compare three price lists.' },
};

/** Owner, 2026-12-10 15:12 (named 免确认 on 2026-12-11): with "Use this browser without
 *  asking" on, an Agent working for you opens its own new tabs with no card or click; this is the
 *  identity the extension shows for it. Only your own turns use it (owner, 2026-12-11 13:22). */
export const DIRECT_USE: TabRequest = { ...REQUEST_MAX, id: 'direct', site: 'billing.example.test', ask: undefined };

/** A click-through prototype (the Show Page) drives the drafts through this context: buttons report
 *  what was pressed (with the request they answer), and the clock, the requests, and the end reason
 *  come from it. Frames provide none and render the fixed state they name. */
export type PrototypeDriver = {
  act: (action: string, id?: string) => void;
  /** Index into `endReasonCopy`. */
  endReason?: number;
  /** The tabs in the Avibe group. */
  tabs?: { title: string; origin: string; popup?: boolean }[];
  downloaded?: boolean;
  /** Requests this browser can answer now. */
  pending?: TabRequest[];
  /** The request whose hand-over is live (or just ended). */
  active?: TabRequest;
  /** A request that ended (cancelled or expired) while the popup showed it. */
  gone?: TabRequest;
  /** "Use this browser without asking" is on. */
  direct?: boolean;
  /** Instances ticked on the connect page. */
  selected?: string[];
  /** Instances this browser is connected to, and those whose connection failed (Retry). */
  linked?: string[];
  failed?: string[];
  /** The last hand-over's span and step count, as its end record shows them. */
  span?: { from: string; to: string; steps: number };
  /** When the live hand-over started ("11:02"). */
  since?: string;
  /** Connected instances that are offline, and those whose Avibe is older than the extension. */
  offline?: string[];
  avibeOld?: string[];
  /** Connected instances that need a newer extension than this one. */
  extOld?: string[];
};
/** Why a waiting request was cancelled when the chat did not cancel it: the instance stopped being able
 *  to use this browser (disconnected or signed out, the browser or instance went offline, a version
 *  needs updating), or its own chat switched to use without asking. */
export type RequestCause = 'disconnected' | 'offline' | 'update' | 'direct';
export const PrototypeContext = createContext<PrototypeDriver | null>(null);

export function usePrototype() {
  const driver = useContext(PrototypeContext);
  return {
    driven: driver !== null,
    on: (action: string, id?: string) => (driver ? () => driver.act(action, id) : undefined),
    endReason: driver?.endReason,
    tabs: driver?.tabs,
    downloaded: driver?.downloaded ?? true,
    pending: driver?.pending,
    active: driver?.active ?? REQUEST_MAX,
    gone: driver?.gone,
    direct: driver?.direct ?? false,
    selected: driver?.selected,
    linked: driver?.linked,
    failed: driver?.failed,
    span: driver?.span ?? { from: '11:02', to: '11:31', steps: 14 },
    since: driver?.since ?? '11:02',
    offline: driver?.offline,
    avibeOld: driver?.avibeOld,
    extOld: driver?.extOld,
  };
}

export type EndReason = {
  icon: ReactNode; popup: string; chat: string; short: string;
  /** Applies only to direct use. */
  only?: 'direct';
};

/** Every way a hand-over ends, in the order `chat/end-reasons` lists them (owner, 2026-12-10 15:12:
 *  no time limits). A known close or sleep (7) ends at once; only an unexplained loss of contact (9)
 *  waits 30 seconds; waiting for the user's reply ends only after 30 minutes without one (11). `chat` is the system end
 *  record, `short` the request card's summary of the same event. */
export function endReasonCopy(t: T): EndReason[] {
  return [
    { icon: <Undo2 className="size-4" />, popup: t('你收回了。', 'You took it back.'), chat: t('你在 Chrome 里收回了浏览器。', 'You took the browser back in Chrome.'), short: t('你在 Chrome 里收回了', 'You took it back in Chrome') },
    { icon: <Undo2 className="size-4" />, popup: t('你在会话里收回了。', 'You took it back from the chat.'), chat: t('你在会话里收回了浏览器。', 'You took the browser back from this chat.'), short: t('你在会话里收回了', 'You took it back in the chat') },
    { icon: <Ban className="size-4" />, popup: t('你点了 Chrome 调试提示上的「取消」。', 'You pressed Cancel on Chrome’s debugging bar.'), chat: t('你在 Chrome 的调试提示上点了「取消」，浏览器已收回。', 'You pressed Cancel on Chrome’s debugging bar; the browser was taken back.'), short: t('你点了 Chrome 的「取消」', 'You pressed Chrome’s Cancel') },
    { icon: <AppWindow className="size-4" />, popup: t('交给 Agent 的标签页都关掉了。', 'Every tab the Agent had is closed.'), chat: t('交给 Agent 的标签页都关掉或拖走了，浏览器已收回。', 'Every tab the Agent had was closed or dragged away; the browser was taken back.'), short: t('标签页都关掉了', 'Its tabs were closed') },
    { icon: <Hand className="size-4" />, popup: t('Agent 做完了，已交还浏览器。', 'The Agent is done and handed the browser back.'), chat: t('Agent 做完了，已交还浏览器。', 'The Agent is done and handed the browser back.'), short: t('Agent 做完了，已交还', 'The Agent is done, handed back') },
    { icon: <Link2 className="size-4" />, popup: t('这个实例和浏览器断开了。', 'This instance and the browser were disconnected.'), chat: t('这个浏览器已断开（在扩展里断开，或在设置 › 设备里移除），浏览器已收回。', 'This browser was disconnected (in the extension, or removed in Settings › Devices); it was taken back.'), short: t('浏览器已断开', 'The browser was disconnected') },
    { icon: <RefreshCw className="size-4" />, popup: t('扩展更新或重新加载了。', 'The extension updated or reloaded.'), chat: t('Avibe 扩展更新或重新加载，浏览器已收回。', 'The Avibe extension updated or reloaded; the browser was taken back.'), short: t('扩展更新或重新加载', 'The extension reloaded') },
    { icon: <WifiOff className="size-4" />, popup: t('Chrome 关闭或电脑睡眠，随即结束。', 'Chrome closed or the computer slept, so it ended.'), chat: t('Chrome · MacBook Pro 关闭或进入睡眠，浏览器已收回。重新打开不会自动接着用。', 'Chrome · MacBook Pro closed or went to sleep; the browser was taken back. Reopening does not resume it.'), short: t('Chrome 关闭或电脑睡眠', 'Chrome closed or the computer slept') },
    { icon: <RefreshCw className="size-4" />, popup: t('实例重启了。', 'The instance restarted.'), chat: t('实例重启，浏览器已收回。', 'The instance restarted; the browser was taken back.'), short: t('实例重启', 'The instance restarted') },
    { icon: <WifiOff className="size-4" />, popup: t('和实例断了联系超过 30 秒，实例那边已收回。', 'Out of touch with the instance for over 30 seconds; the instance ended it.'), chat: t('和 Chrome · MacBook Pro 断了联系超过 30 秒，原因不明，浏览器已收回。重新连上不会自动接着用。', 'Lost touch with Chrome · MacBook Pro for over 30 seconds, for no known reason; the browser was taken back. Reconnecting does not resume it.'), short: t('断了联系超过 30 秒', 'Out of touch for over 30 seconds') },
    { only: 'direct', icon: <Power className="size-4" />, popup: t('你关掉了免确认使用。', 'You turned off “Use this browser without asking”.'), chat: t('你关掉了这个浏览器的免确认使用，浏览器已收回。', 'You turned off “Use this browser without asking”; the browser was taken back.'), short: t('你关掉了免确认使用', 'You turned off use without asking') },
    // Index 11. Waiting for the user is not an end (owner, 2026-12-11 17:15); only 30 minutes with no reply is.
    { icon: <Hourglass className="size-4" />, popup: t('等你回复超过 30 分钟，已收回。', 'No reply for over 30 minutes, so it was taken back.'), chat: t('等你回复超过 30 分钟，浏览器已收回。', 'No reply for over 30 minutes; the browser was taken back.'), short: t('等你回复超过 30 分钟', 'No reply for 30 minutes') },
  ];
}
