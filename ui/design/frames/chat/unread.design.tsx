// Unread divider (plain mint dot + label between hairlines, no capsule) and top-right "N new messages" jump chip in ChatPage.
// Shipped frames rendered from ChatPage (phone 390×844 & desktop 1192×900, light & dark):
// - 3 unread: divider visible in place above the unread stretch, no chip
// - 40 unread: opened at latest message, frosted-glass chip at top-right ("40 条新消息"),
//   divider off-screen above
// - after-tap: after tapping the shipped chip, divider scrolled to the top of the viewport,
//   chip dismissed, bottom jump-to-latest button visible
// - running-turn: opened with 120 unread ("99+ 条新消息" cap) and an active Turn at the bottom
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import {
  agentSays,
  chatDesktop,
  chatFixtures,
  chatPhone,
  chatRoute,
  idleTurn,
  runningTurn,
  userSays,
} from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const SESSION_TITLE = tText('3.2.12 发布回归与语音优化', '3.2.12 release check & voice polish');

// Short conversation: 2 read messages + 3 unread Agent replies (all 3 fit in viewport -> divider visible, no chip).
const threeUnreadRead0 = userSays(
  tText('帮我看一下 rc9 打包后的移动端语音输入和聊天滚动表现。', 'Check mobile voice input and chat scrolling on rc9.'),
  28,
);
const threeUnreadRead1 = agentSays(
  tText('好的，我先在回归环境把语音按住说和长会话滚动逐项核对一遍。', 'On it — checking hold-to-talk and long-chat scrolling in the regression environment.'),
  26,
);
const threeUnreadFirst = agentSays(
  tText('1. **语音按住说**：半秒内松开已经稳定转为点击，Bot 头像切换不再误触发录音。', '1. **Hold-to-talk**: releases under 500 ms now convert cleanly to taps so switching Bots no longer misfires voice.'),
  6,
  { read_at: null },
);
const threeUnreadSecond = agentSays(
  tText('2. **长标题卡片**：iPhone 390 宽度下「锁定中 0:06」保持单行，左侧标题自动省略。', '2. **Long titles**: the "Locked 0:06" chip stays on one line at 390 px while the title truncates.'),
  4,
  { read_at: null },
);
const threeUnreadThird = agentSays(
  tText('3. **聊天进入定位**：所有入口都会直接落在最新一条消息，晚加载图片也不会再把视口顶偏。', '3. **Open positioning**: every entry lands on the latest message and stays pinned while late images load.'),
  1,
  { read_at: null },
);

const threeUnreadMessages: WorkbenchMessage[] = [
  threeUnreadRead0,
  threeUnreadRead1,
  threeUnreadFirst,
  threeUnreadSecond,
  threeUnreadThird,
];

// Long conversation with 40 unread replies so the unread divider sits far above the viewport on open.
const readPrefix: WorkbenchMessage[] = [
  userSays(
    tText('把这一轮各条线的回归结论按模块汇总发到这个会话里，我稍后一起看。', 'Post each lane’s regression summary here so I can review them together later.'),
    180,
  ),
  agentSays(
    tText('收到，我会在每条回归跑完后按模块回报结果，关键数据和风险项会标清楚。', 'Got it — I will post each module’s summary with numbers and risks as it finishes.'),
    178,
  ),
];

const unreadTopicsZh = [
  (n: number) => `**模块 ${n} · 连接与隧道**：本地直连与远程隧道切换通过，重连耗时稳定在 180 ms 以内，没有出现重复订阅或消息漏收。`,
  (n: number) => `**模块 ${n} · 收件箱同步**：未读数在桌面端与 iPhone 端保持一致，滑动已读和点进会话后的角标回落都无闪烁。`,
  (n: number) => `**模块 ${n} · Show Page 渲染**：长列表与图表交互帧率稳定，暗色主题下文字与毛玻璃浮层对比度达标。`,
  (n: number) => `**模块 ${n} · 语音按住说**：毛玻璃外缘淡出自然，锁定态发送按钮辨识度清楚，390 宽度下无折行或裁切。`,
  (n: number) => `**模块 ${n} · 桌面端通知**：系统通知点击后直接回到最新消息并退出 Show Page 覆盖层，不会停在旧位置。`,
];

const unreadTopicsEn = [
  (n: number) => `**Module ${n} · Tunnel & reconnect**: direct-to-tunnel failover passed with ~180 ms reconnect and zero duplicate stream frames.`,
  (n: number) => `**Module ${n} · Inbox sync**: unread counts stay aligned across desktop and iPhone; swipe-read and open clear badges cleanly.`,
  (n: number) => `**Module ${n} · Show Page**: charts and long lists hold steady frame times; dark-mode contrast over frosted glass passes.`,
  (n: number) => `**Module ${n} · Hold-to-talk**: soft halo fade and frosted discs stay readable over dense text with no wrapping at 390 px.`,
  (n: number) => `**Module ${n} · Notifications**: tapping a push notification exits Show Page mode and lands pinned on the latest message.`,
];

const fortyUnreadRows: WorkbenchMessage[] = Array.from({ length: 40 }, (_, index) => {
  const n = index + 1;
  const text = isEn
    ? unreadTopicsEn[index % unreadTopicsEn.length](n)
    : unreadTopicsZh[index % unreadTopicsZh.length](n);
  return agentSays(text, Math.max(1, 42 - index), { read_at: null });
});

const fortyUnreadMessages: WorkbenchMessage[] = [...readPrefix, ...fortyUnreadRows];
const firstOfFortyId = fortyUnreadRows[0].id;

function unreadFixtures(
  messages: WorkbenchMessage[],
  { unreadCount, firstUnreadMessageId, running = false }: {
    unreadCount: number;
    firstUnreadMessageId: string;
    running?: boolean;
  },
) {
  return chatFixtures({
    session: { title: SESSION_TITLE },
    messages,
    unreadCount,
    firstUnreadMessageId,
    turnState: running ? runningTurn : idleTurn,
    api: {
      '/api/config': { ...settingsConfig, language: undefined },
    },
  });
}

const PhoneChat = chatPhone;
const DesktopChat = chatDesktop;

const designFrames = frames([
  // 1. 3 unread — divider visible, no chip
  {
    name: 'phone-three-unread',
    title: '未读分割线 · 3 条未读（手机 390，分割线可见，无悬浮芯片）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(threeUnreadMessages, {
      unreadCount: 3,
      firstUnreadMessageId: threeUnreadFirst.id,
    }),
    wait: 150,
    render: () => <PhoneChat />,
  },
  {
    name: 'desktop-three-unread',
    title: '未读分割线 · 3 条未读（桌面 1192，分割线可见，无悬浮芯片）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(threeUnreadMessages, {
      unreadCount: 3,
      firstUnreadMessageId: threeUnreadFirst.id,
    }),
    wait: 150,
    render: () => <DesktopChat />,
  },

  // 2. 40 unread — chip at top-right, divider off-screen above
  {
    name: 'phone-forty-unread',
    title: '未读跳转芯片 · 40 条未读（手机 390，右上角毛玻璃芯片，落在最新消息）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 40,
      firstUnreadMessageId: firstOfFortyId,
    }),
    wait: 150,
    render: () => <PhoneChat />,
  },
  {
    name: 'desktop-forty-unread',
    title: '未读跳转芯片 · 40 条未读（桌面 1192，右上角毛玻璃芯片，落在最新消息）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 40,
      firstUnreadMessageId: firstOfFortyId,
    }),
    wait: 150,
    render: () => <DesktopChat />,
  },

  // 3. After tapping the chip — divider at top of view, chip dismissed, bottom jump-to-latest visible
  {
    name: 'phone-after-tap',
    title: '点击芯片后 · 分割线滚到视口顶部（手机 390，芯片消失，底部回到底部按钮可见）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 40,
      firstUnreadMessageId: firstOfFortyId,
    }),
    click: ['[data-unread-jump-chip]'],
    wait: 250,
    render: () => <PhoneChat />,
  },
  {
    name: 'desktop-after-tap',
    title: '点击芯片后 · 分割线滚到视口顶部（桌面 1192，芯片消失，底部回到底部按钮可见）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 40,
      firstUnreadMessageId: firstOfFortyId,
    }),
    click: ['[data-unread-jump-chip]'],
    wait: 250,
    render: () => <DesktopChat />,
  },

  // 4. Running Turn at bottom + 120 unread (showing 99+ cap)
  {
    name: 'phone-running-turn',
    title: '运行中 Turn + 99+ 条新消息（手机 390，底部思考气泡与右上角芯片共存）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 120,
      firstUnreadMessageId: firstOfFortyId,
      running: true,
    }),
    wait: 150,
    render: () => <PhoneChat />,
  },
  {
    name: 'desktop-running-turn',
    title: '运行中 Turn + 99+ 条新消息（桌面 1192，底部思考气泡与右上角芯片共存）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: unreadFixtures(fortyUnreadMessages, {
      unreadCount: 120,
      firstUnreadMessageId: firstOfFortyId,
      running: true,
    }),
    wait: 150,
    render: () => <DesktopChat />,
  },
]);

export default designFrames;
