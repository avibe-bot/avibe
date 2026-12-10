// What the chat shows around a browser hand-over (#4862, second round). The Agent's own words are the
// shipped ChatPage; the tab request card, the lease bar, and the records the instance writes (the
// Agent cannot write them) are kit drafts, drawn at the chat column's width like the Health request
// card (health/request-card). Contract: docs/plans/device-browser-extension.md.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { BrowserStepsRecord, DownloadRecord, EndReasons, LeaseBar, LeaseEndRecord, PaymentOutcomes, RemoteApprovalCard, TabRequestCard, YourTurnRecord, type TabCardState } from '../../kit/browser-extension';
import { REQUEST_MAX, REQUEST_REMOTE } from '../../kit/browser-extension-data';
import { agentSays, chatDesktop, chatFixtures, chatRoute, userSays } from '../chat/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tx = (zh: string, en: string) => (isEn ? en : zh);

const DESKTOP = 808;
const PHONE = 402;

const card = (name: string, title: string, width: number, height: number, body: () => ReactNode): FrameSpec => ({
  name,
  title,
  width,
  height,
  status: 'proposed',
  fixtures: workbenchFixtures(),
  render: () => <div className="flex flex-col gap-3 p-6">{body()}</div>,
});

const askConversation = [
  userSays(tx('把 Example Cloud 上个月的发票下载下来，我要报销。', 'Download last month’s invoice from Example Cloud; I need it for expenses.'), 4),
  agentSays(
    tx(
      '发票在 Example Cloud 的账单页，需要你已登录的浏览器。请在 Chrome 打开 billing.example.test 的账单页，点 Avibe 扩展图标，把这个标签页交给我。',
      'The invoice is on Example Cloud’s billing page, which needs your signed-in browser. Open billing.example.test in Chrome, click the Avibe extension icon, and hand that tab to me.',
    ),
    3,
  ),
];

const irreversibleConversation = [
  userSays(tx('顺便把 Example Cloud 改成年付，便宜一点。', 'While you are there, switch Example Cloud to yearly billing; it is cheaper.'), 6),
  agentSays(
    tx(
      '年付结账页已经打开，还没有提交：\n\n- 套餐：Team 年付\n- 金额：¥12,960，今天从尾号 4242 的卡扣款\n- 月付的剩余天数按比例退回\n\n付款后不能撤回。要我点「确认付款」吗？回复「确认付款」我再点；不回复我就停在这里。',
      'The yearly checkout is open and nothing is submitted:\n\n- Plan: Team, yearly\n- Amount: ¥12,960, charged today to the card ending 4242\n- Unused monthly days are refunded pro rata\n\nA payment cannot be undone. Shall I press “Confirm payment”? Reply “confirm payment” and I will; otherwise I stop here.',
    ),
    1,
  ),
];

const states: TabCardState[] = ['expiring', 'cancelled', 'declined', 'expired', 'no-browser', 'offline', 'busy', 'update', 'blocked'];

const designFrames = frames([
  {
    name: 'ask',
    title: '会话 · Agent 请求一个标签页（Agent 的话由已上线的会话页绘制）',
    width: 1192,
    height: 620,
    status: 'proposed',
    route: chatRoute(),
    fixtures: chatFixtures({ messages: askConversation, session: { title: tx('整理 11 月报销', 'November expenses') } }),
    render: chatDesktop,
  },
  card('request-card', '请求卡片 · 等你交出 → 使用中（带收回）→ 已收回（摘要原因）＋同一事件写的系统结束记录', DESKTOP, 380, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <TabRequestCard state="ended" />
      <LeaseEndRecord />
    </>
  )),
  card('request-card-states', '请求卡片 · 其余状态：快过期、已取消、拒绝、过期、没有浏览器、浏览器不在线（实例在线）、在用、要更新、被组织限制。实例离线时不出新卡片', DESKTOP, 980, () => (
    <>{states.map((state) => <TabRequestCard key={state} state={state} request={state === 'expiring' ? { ...REQUEST_MAX, expiringIn: 1 } : REQUEST_MAX} />)}</>
  )),
  card('request-card-phone', '请求卡片 · 手机宽度：剩余时间不被截断', PHONE, 380, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <LeaseBar />
    </>
  )),
  card('lease-bar', '使用中：输入框上方的租约条（剩余时间、收回）；【B 占位 #4】剩 1 分钟就地提醒', DESKTOP, 170, () => (
    <>
      <LeaseBar />
      <LeaseBar ending="max" />
    </>
  )),
  card('steps', '会话记录 · 一次交出一份记录、按时间排；你的回复分段，不另开、不重复计步；停下交给你；下载到你的设备', DESKTOP, 580, () => (
    <>
      <BrowserStepsRecord />
      <YourTurnRecord />
      <DownloadRecord />
    </>
  )),
  card('steps-payment', '会话记录 · 支付：确认前只打开；你确认后提交；页面显示成功 / 失败 / 结果不明（不自动重试）。已提交≠已扣款', DESKTOP, 640, () => (
    <>
      <BrowserStepsRecord variant="payment" outcome="success" />
      <PaymentOutcomes />
    </>
  )),
  {
    name: 'irreversible-ask',
    title: '会话 · 不可逆操作前 Agent 先在会话里问（Agent 的话由已上线的会话页绘制）',
    width: 1192,
    height: 640,
    status: 'proposed',
    route: chatRoute(),
    fixtures: chatFixtures({ messages: irreversibleConversation, session: { title: tx('整理 11 月报销', 'November expenses') } }),
    render: chatDesktop,
  },
  card('remote-card', '远程交出（2026-12-10 15:09 新增）· 会话里的卡片：等你在 iPhone 上批准 → 远程使用中 → 已收回；拒绝；前提不满足时立即说明、不排队', DESKTOP, 640, () => (
    <>
      <TabRequestCard state="remote-waiting" request={REQUEST_REMOTE} />
      <TabRequestCard state="remote-active" request={REQUEST_REMOTE} />
      <TabRequestCard state="ended" request={REQUEST_REMOTE} />
      <TabRequestCard state="remote-declined" request={REQUEST_REMOTE} />
      <TabRequestCard state="remote-unavailable" request={REQUEST_REMOTE} />
    </>
  )),
  card('remote-iphone', '远程交出 · iPhone App 里的批准卡片（参照健康请求卡片）：Face ID 批准 → 使用中可收回 → 已收回', PHONE, 1120, () => (
    <>
      <RemoteApprovalCard state="approve" />
      <RemoteApprovalCard state="active" />
      <RemoteApprovalCard state="ended" />
    </>
  )),
  card('end-reasons', '结束原因 · 每种原因在扩展里、会话记录里和卡片摘要里各怎么说（已知关闭或睡眠立即结束；原因不明的失联才等 30 秒；标出只用于本机或远程的原因）', DESKTOP, 960, () => <EndReasons />),
]);

export default designFrames;
