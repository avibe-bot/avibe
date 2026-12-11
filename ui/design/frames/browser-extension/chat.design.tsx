// What the chat shows around a browser hand-over (#4862, rounds 2–3). The Agent's own words are the
// shipped ChatPage; the tab request card, the lease bar, and the records the instance writes (the
// Agent cannot write them) are kit drafts, drawn at the chat column's width like the Health request
// card (health/request-card). Contract: docs/plans/device-browser-extension.md.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { BrowserStepsRecord, DownloadRecord, EndReasons, LeaseBar, LeaseEndRecord, OtherTriggerCard, TabRequestCard, YourTurnRecord, type TabCardState } from '../../kit/browser-extension';
import { REQUEST_MAX } from '../../kit/browser-extension-data';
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
  userSays(tx('顺便把 Example Cloud 里 2024 年的旧发票删掉，太乱了。', 'While you are there, delete the old 2024 invoices in Example Cloud; it is cluttered.'), 6),
  agentSays(
    tx(
      '找到 3 张 2024 年的发票，还没有删：\n\n- 2024-10 · ¥960\n- 2024-11 · ¥960\n- 2024-12 · ¥960\n\n删除后不能恢复。要我删除这 3 张吗？回复「删除」我再操作；不回复我就停在这里。',
      'I found 3 invoices from 2024 and deleted nothing yet:\n\n- 2024-10 · ¥960\n- 2024-11 · ¥960\n- 2024-12 · ¥960\n\nDeleting cannot be undone. Shall I delete these 3? Reply “delete” and I will; otherwise I stop here.',
    ),
    1,
  ),
];

const states: TabCardState[] = ['expiring', 'cancelled', 'declined', 'expired', 'offline', 'busy', 'update', 'blocked'];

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
  card('install-card', '首次使用从任务开始：Agent 要用浏览器但还没装扩展 → 卡片「这件事需要用你的 Chrome」＋「安装 Avibe 扩展」（去 Chrome 应用商店）→ 装好、登录、连接后自动变「已连接」，Agent 接着做', DESKTOP, 280, () => (
    <>
      <TabRequestCard state="no-browser" />
      <TabRequestCard state="connected" />
    </>
  )),
  card('request-card', '请求卡片 · 等你交出（也可以打开免确认）→ 使用中（不限时，带收回）→ 已收回（摘要原因）＋同一事件写的系统结束记录', DESKTOP, 420, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <TabRequestCard state="ended" />
      <LeaseEndRecord />
    </>
  )),
  card('request-card-states', '请求卡片 · 其余状态：快过期、已取消、拒绝、过期、浏览器不在线（实例在线）、在用、要更新、被组织限制。实例离线时不出新卡片', DESKTOP, 880, () => (
    <>{states.map((state) => <TabRequestCard key={state} state={state} request={state === 'expiring' ? { ...REQUEST_MAX, expiringIn: 1 } : REQUEST_MAX} />)}</>
  )),
  card('request-card-phone', '请求卡片 · 手机宽度', PHONE, 470, () => (
    <>
      <TabRequestCard state="waiting" />
      <TabRequestCard state="active" />
      <LeaseBar />
    </>
  )),
  card('lease-bar', '使用中：输入框上方的使用条（不限时，收回）；免确认时的样子', DESKTOP, 170, () => (
    <>
      <LeaseBar />
      <LeaseBar direct />
    </>
  )),
  card('direct-use', '免确认（开关开着）：不弹卡片，Agent 自己新开标签页；会话照常记步骤，使用条可收回，结束照常记一条', DESKTOP, 290, () => (
    <>
      <BrowserStepsRecord direct count={2} />
      <LeaseBar direct />
      <LeaseEndRecord reason={4} steps={2} to="11:04" />
    </>
  )),
  card('other-trigger', '免确认 · 群里别人让 Agent 用你的浏览器：先停下，在会话里问你「允许这一次吗」；做完自动交还', DESKTOP, 530, () => (
    <>
      <OtherTriggerCard state="ask" />
      <OtherTriggerCard state="allowed" />
      <OtherTriggerCard state="ended" />
      <OtherTriggerCard state="declined" />
    </>
  )),
  card('steps', '会话记录 · 一次交出一份记录、按时间排；你的回复分段，不另开、不重复计步；停下交给你；下载到你的设备', DESKTOP, 580, () => (
    <>
      <BrowserStepsRecord />
      <YourTurnRecord />
      <DownloadRecord />
    </>
  )),
  card('steps-payment', '会话记录 · 付款必须你在场：Agent 打开结账页就停下，页面留着，「需要你来完成」；你付好后回复，Agent 只读取结果', DESKTOP, 510, () => (
    <>
      <BrowserStepsRecord variant="payment" />
      <YourTurnRecord kind="payment" />
    </>
  )),
  {
    name: 'irreversible-ask',
    title: '会话 · 发送、删除前 Agent 先在会话里问（Agent 的话由已上线的会话页绘制）',
    width: 1192,
    height: 640,
    status: 'proposed',
    route: chatRoute(),
    fixtures: chatFixtures({ messages: irreversibleConversation, session: { title: tx('整理 11 月报销', 'November expenses') } }),
    render: chatDesktop,
  },
  card('end-reasons', '结束原因 · 每种原因在扩展里、会话记录里和卡片摘要里各怎么说（不限时；已知关闭或睡眠立即结束，原因不明的失联才等 30 秒；关掉免确认只在免确认时）', DESKTOP, 820, () => <EndReasons />),
]);

export default designFrames;
