// Data and the prototype driver for the browser extension drafts (kit/browser-extension.tsx), kept
// apart so the component file exports components only.
import { createContext, useContext, type ReactNode } from 'react';
import { AppWindow, Ban, Clock, Hand, Link2, RefreshCw, Undo2, WifiOff } from 'lucide-react';

import type { useDraft } from './draft';

type T = ReturnType<typeof useDraft>;

/** A click-through prototype (the Show Page) drives these drafts through this context: the buttons
 *  report what was pressed, and the clock and the end reason come from it. Frames provide none, so
 *  they render the fixed state they name. */
export type PrototypeDriver = {
  act: (action: string) => void;
  minutesLeft?: number;
  /** Index into `endReasonCopy`. */
  endReason?: number;
  /** The tabs in the Avibe group, when the prototype has its own. */
  tabs?: { title: string; origin: string; popup?: boolean }[];
  downloaded?: boolean;
};
export const PrototypeContext = createContext<PrototypeDriver | null>(null);
export function usePrototype() {
  const driver = useContext(PrototypeContext);
  return {
    on: (action: string) => (driver ? () => driver.act(action) : undefined),
    minutesLeft: driver?.minutesLeft ?? 41,
    endReason: driver?.endReason,
    tabs: driver?.tabs,
    downloaded: driver?.downloaded ?? true,
  };
}

export type EndReason = { icon: ReactNode; popup: string; chat: string };

/** Every way a hand-over ends, in the order `chat/end-reasons` lists them. */
export function endReasonCopy(t: T): EndReason[] {
  return [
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
}

