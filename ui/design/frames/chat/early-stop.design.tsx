// Shipped design frames for the early-stop queue strip (avibe-bot/avibe#6356):
//   phone        partner chat, phone 390px: only stopped-before-start row(s),
//                filled square sign, title + hint, no per-row tag
//   mixed-phone  partner chat, phone 390px: stopped row beside an ordinary waiting row,
//                keeps title + clock, omits busy-partner sentence, quiet 「已停止」 in row
//   desktop      ordinary chat, desktop: only stopped-before-start rows
//   mixed-desktop ordinary chat, desktop: stopped row beside an ordinary waiting row
// Rendered directly from the shipped PhoneConversation / ChatPage / QueueStrip components with zero patches.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage, type WorkbenchFixtures } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, team, teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatRoute, message, userSays } from './fixtures';

const [main] = team;

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- Partner chat (phone 390px) -----

const beforeMain = [
  botMessage('ses_main', 'm_before_ask', 'user', pick('周一的发布，现在还差什么？', 'What is still missing for Monday’s release?'), 9),
  botMessage('ses_main', 'm_before_answer', 'agent', pick('还差一次安全审查，首席安全官今天给结果。', 'One security review. The security officer reports today.'), 8),
];
const heldMainAsk: WorkbenchMessage = {
  ...botMessage('ses_main', 'm_held', 'user', pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 3),
  state: 'queued',
  requires_explicit_retry: true,
  retry_reason: 'stopped_before_start',
};
const waitingMainAsk: WorkbenchMessage = {
  ...botMessage('ses_main', 'm_waiting', 'user', pick('顺手把下周的值班表也核一下。', 'Also double-check next week’s on-call rota.'), 1),
  state: 'queued',
};

const mainChat = (queued: WorkbenchMessage[]): WorkbenchFixtures => {
  const api = botConversationApi(main, team, beforeMain);
  const bootstrap = `/api/sessions/${main.session_id}/bootstrap`;
  const queue = `/api/sessions/${main.session_id}/queue`;
  return {
    ...teamFixtures,
    botStatus: {},
    unreadBySession: {},
    api: {
      ...agentsApi,
      ...api,
      '/api/config': { ...settingsConfig, language: undefined },
      [bootstrap]: { ...(api[bootstrap] as Record<string, unknown>), queued },
      [queue]: queued,
    },
  };
};

// ----- Ordinary chat (desktop) -----

const beforeOrdinary = [
  userSays(pick('帮我把这周的项目进展先理一个提纲。', 'Put together an outline of this week’s project progress.'), 9),
  agentSays(pick('提纲已整理好，包含里程碑进度、待确认事项和下周计划。', 'Outline ready: milestones, open questions, and next week’s plan.'), 8),
];
const stoppedOne = message('user', 'queued', pick('把周报第三节的进度再补齐一下', 'Fill in section 3 of the weekly report'), 3, {
  state: 'queued',
  requires_explicit_retry: true,
  retry_reason: 'stopped_before_start',
});
const stoppedTwo = message('user', 'queued', pick('顺手核对一下明天上午的评审日程', 'Check tomorrow morning’s review schedule too'), 2, {
  state: 'queued',
  requires_explicit_retry: true,
  retry_reason: 'stopped_before_start',
});
const waitingOrdinary = message('user', 'queued', pick('另外帮我列一下本周剩余待办', 'Also list the remaining to-dos for this week'), 1, {
  state: 'queued',
});

const ordinaryChat = (queued: WorkbenchMessage[]): WorkbenchFixtures =>
  chatFixtures({
    session: { title: pick('周报与日程整理', 'Weekly report & schedule') },
    messages: beforeOrdinary,
    queued,
    api: { '/api/config': { ...settingsConfig, language: undefined } },
  });

const PHONE = { width: 390, height: 844, status: 'shipped' as const };
const DESKTOP = { width: 1192, height: 720, status: 'shipped' as const };

const designFrames = frames([
  {
    name: 'phone',
    title: '按了停止，消息还没被接走（伙伴对话 · 手机 390px）',
    ...PHONE,
    route: '/chat/ses_main',
    fixtures: mainChat([heldMainAsk]),
    render: () => <PhoneConversation />,
  },
  {
    name: 'mixed-phone',
    title: '按了停止的消息旁边还有等待消息（伙伴对话 · 手机 390px）',
    ...PHONE,
    route: '/chat/ses_main',
    fixtures: mainChat([heldMainAsk, waitingMainAsk]),
    render: () => <PhoneConversation />,
  },
  {
    name: 'desktop',
    title: '按了停止，消息还没发出（普通对话 · 桌面端）',
    ...DESKTOP,
    route: chatRoute(),
    fixtures: ordinaryChat([stoppedOne, stoppedTwo]),
    render: chatDesktop,
  },
  {
    name: 'mixed-desktop',
    title: '按了停止的消息旁边还有排队消息（普通对话 · 桌面端）',
    ...DESKTOP,
    route: chatRoute(),
    fixtures: ordinaryChat([stoppedOne, waitingOrdinary]),
    render: chatDesktop,
  },
]);

export default designFrames;
