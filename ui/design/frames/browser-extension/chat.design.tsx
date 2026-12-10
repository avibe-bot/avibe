// What the chat shows around a browser hand-over (#4862, second round). The Agent's own words are the
// shipped ChatPage; the tab request card, the lease bar, and the records the instance writes (the
// Agent cannot write them) are kit drafts, drawn at the chat column's width like the Health request
// card (health/request-card). Contract: docs/plans/device-browser-extension.md.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { BrowserStepsRecord, DownloadRecord, EndReasons, LeaseBar, TabRequestCard, YourTurnRecord, type TabCardState } from '../../kit/browser-extension';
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

const states: TabCardState[] = ['waiting', 'active', 'ended', 'declined', 'expired', 'no-browser', 'offline', 'busy', 'update', 'blocked'];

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
  card('request-card', '请求卡片 · 等你交出 → 使用中（带收回）→ 已收回', DESKTOP, 330, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <TabRequestCard state="ended" />
    </>
  )),
  card('request-card-states', '请求卡片 · 全部状态：拒绝、过期、没有浏览器、不在线、在用、要更新、被组织限制', DESKTOP, 1080, () => (
    <>{states.map((state) => <TabRequestCard key={state} state={state} />)}</>
  )),
  card('request-card-phone', '请求卡片 · 手机宽度', PHONE, 420, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <LeaseBar />
    </>
  )),
  card('lease-bar', '使用中：输入框上方的租约条（剩余时间、收回）', DESKTOP, 120, () => <LeaseBar />),
  card('steps', '会话记录 · 每一步与网站；标出登录页、首次访问、弹出窗口；停下交给你；下载到你的设备', DESKTOP, 540, () => (
    <>
      <BrowserStepsRecord />
      <YourTurnRecord />
      <DownloadRecord />
    </>
  )),
  card('steps-payment', '会话记录 · 支付页：只打开，不提交，标出支付页与首次访问', DESKTOP, 260, () => <BrowserStepsRecord variant="payment" />),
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
  card('end-reasons', '结束原因 · 每种原因在扩展里和会话记录里各怎么说', DESKTOP, 600, () => <EndReasons />),
]);

export default designFrames;
