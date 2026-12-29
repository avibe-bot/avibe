// Shipped states of PR D: the card that proposes ending a topic (`content.end_topic`),
// one ending proposal standing as the last row of 待办, and multiple folded into 「N 个话题可以结束」.
// Invented sample data only.
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';
import type { TodoItem } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { bot, inboxRow, type TodosFixture, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { chatFixtures, idleTurn, message } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const asked = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search);
const isEn = asked.get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const SAMPLE_BOTS = [
  bot('main', '', pick('你的第一联系人', 'Your main partner'), { kind: 'mascot' }),
  bot('planner', pick('计划伙伴', 'Planner'), pick('日程与需求整理', 'Scheduling & triage'), { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('ship', pick('发布伙伴', 'Release'), pick('版本发布与检查', 'Releases & checks'), { kind: 'emoji', emoji: '🚀', hue: 262 }),
];

const WAITING: TodoItem[] = [
  {
    id: 'm_main_1:0',
    message_id: 'm_main_1',
    n: 0,
    session_id: 'ses_main',
    partner: 'main',
    topic: null,
    kind: 'message',
    line: pick('回一句：今天发不发版', 'Reply on whether to ship today'),
    words: null,
    hurry: 'urgent',
    by: { kind: 'partner' },
    at: ago(45),
    answered_at: null,
    answered_by: null,
  },
  {
    id: 'm_plan_1:1',
    message_id: 'm_plan_1',
    n: 1,
    session_id: 'top_sample_login',
    partner: 'planner',
    topic: pick('登录：两步验证', 'Sign-in: two-step check'),
    kind: 'message',
    line: pick('定下要不要加第二把通行密钥', 'Decide on adding a second passkey'),
    words: null,
    hurry: null,
    by: { kind: 'me' },
    at: ago(180),
    answered_at: null,
    answered_by: null,
  },
];

const ENDINGS: TodoItem[] = [
  {
    id: 'm_end_1:0',
    message_id: 'm_end_1',
    n: 0,
    session_id: 'top_end_pr',
    partner: 'ship',
    topic: pick('社区的那个 PR', 'Community pull request'),
    kind: 'ending',
    line: pick('结束这个话题？', 'End this topic?'),
    note: pick('合进去了，排在最后，默认不开。', 'Merged cleanly, placed last and off by default.'),
    words: null,
    hurry: 'later',
    by: { kind: 'partner' },
    at: ago(65),
    answered_at: null,
    answered_by: null,
  },
  {
    id: 'm_end_2:0',
    message_id: 'm_end_2',
    n: 0,
    session_id: 'top_end_weekly',
    partner: 'main',
    topic: pick('周报的格式', 'Weekly report format'),
    kind: 'ending',
    line: pick('结束这个话题？', 'End this topic?'),
    note: pick('按你定的三段写好了，以后每周五发。', 'Set up in three sections, sent every Friday.'),
    words: null,
    hurry: 'later',
    by: { kind: 'partner' },
    at: ago(120),
    answered_at: null,
    answered_by: null,
  },
  {
    id: 'm_end_3:0',
    message_id: 'm_end_3',
    n: 0,
    session_id: 'top_end_icons',
    partner: 'planner',
    topic: pick('图标的颜色', 'Icon palette'),
    kind: 'ending',
    line: pick('结束这个话题？', 'End this topic?'),
    note: pick('换成你选的那版了，三处都改好。', 'Switched to the chosen palette in all three spots.'),
    words: null,
    hurry: 'later',
    by: { kind: 'partner' },
    at: ago(200),
    answered_at: null,
    answered_by: null,
  },
];

const SAMPLE_INBOX = [
  inboxRow('ses_main', null, '', pick('今天的发布检查好了，等你回一句。', 'Release checks are green; waiting on your word.'), 12, 0),
];

function inboxEndingFixtures(todos: TodosFixture): WorkbenchFixtures {
  return workbenchFixtures(
    {
      ...agentsApi,
      '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
      '/api/inbox': { sessions: SAMPLE_INBOX, unread_by_session: {}, unread_total: 0, unread_sessions: 0 },
    },
    {
      bots: SAMPLE_BOTS,
      botStatus: {},
      projects: [],
      inboxSessions: SAMPLE_INBOX,
      unreadBySession: {},
      storage: { 'vibe-remote:inbox-filter': JSON.stringify({ tab: 'todo' }) },
      todos,
    },
  );
}

function topicCardFixtures(decided: boolean): WorkbenchFixtures {
  const sid = 'top_end_pr';
  const yes = pick('结束', 'End it');
  const no = pick('还要聊', 'Not yet');
  const msgs = [
    message('agent', 'result', pick('两处都按你说的定了：合进去，作者那边我回过了。', 'Both points settled as requested: merged, and I replied to the author.'), 95, {
      id: 'm_pr_1',
      session_id: sid,
      scope_id: null,
      metadata: { author_backend: 'vibey' },
    }),
    message('agent', 'result', pick('结束这个话题？\n\n合进去了，排在最后，默认不开。', 'End this topic?\n\nMerged cleanly, placed last and off by default.'), 40, {
      id: 'm_end_1',
      session_id: sid,
      scope_id: null,
      metadata: { author_backend: 'vibey' },
      content: {
        quick_replies: [yes, no],
        ...(decided ? { quick_reply_chosen: no } : {}),
        end_topic: {
          why: pick('合进去了，排在最后，默认不开。', 'Merged cleanly, placed last and off by default.'),
          ...(decided ? { ended: false, at: ago(18) } : {}),
        },
      },
    }),
    ...(decided
      ? [
          message('agent', 'result', pick('结束这个话题？\n\n文档也一起补齐了。', 'End this topic?\n\nDocs are updated alongside it.'), 10, {
            id: 'm_end_done',
            session_id: sid,
            scope_id: null,
            metadata: { author_backend: 'vibey' },
            content: {
              quick_replies: [yes, no],
              quick_reply_chosen: yes,
              end_topic: {
                why: pick('文档也一起补齐了。', 'Docs are updated alongside it.'),
                ended: true,
                at: ago(5),
              },
            },
          }),
        ]
      : []),
  ];
  const baseChat = chatFixtures({
    session: {
      id: sid,
      title: pick('社区的那个 PR', 'Community pull request'),
      visibility: 'topic',
      partner: 'ship',
      project_id: null,
      agent_name: null,
      agent_backend: null,
      model: null,
    },
    messages: msgs,
  });
  return workbenchFixtures(
    {
      ...agentsApi,
      ...(baseChat.api ?? {}),
      '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
      [`/api/sessions/${sid}/turn-state`]: idleTurn,
      [`/api/sessions/${sid}/browser-handovers`]: { handovers: [] },
    },
    {
      bots: SAMPLE_BOTS,
      botStatus: {},
      projects: [],
      inboxSessions: SAMPLE_INBOX,
      unreadBySession: {},
      todos: {
        todos: decided ? [] : [ENDINGS[0]],
        struckToday: [],
        todosStatus: 'loaded',
        todosLoadedOnce: true,
      },
    },
  );
}

const renderInbox = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
    </Route>
  </Routes>
);

const renderChat = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Route>
  </Routes>
);

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1280, height: 800 };

const designFrames: FrameSpec[] = frames([
  {
    name: 'list-one',
    title: '待办 · 只有一个话题可以结束：作为最后一行',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxEndingFixtures({ todos: [...WAITING, ENDINGS[0]], struckToday: [], todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-folded-open',
    title: '待办 · 三个话题可以结束，折成一行展开',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    click: ['[data-folded="endings"] button'],
    fixtures: inboxEndingFixtures({ todos: [...WAITING, ...ENDINGS], struckToday: [], todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'card-asked-phone',
    title: '话题里的卡片 · 结束这个话题？（手机）',
    ...PHONE,
    status: 'shipped',
    route: '/chat/top_end_pr',
    fixtures: topicCardFixtures(false),
    render: renderChat,
  },
  {
    name: 'card-decided-phone',
    title: '话题里的卡片 · 已决定（还要聊 / 已结束）',
    ...PHONE,
    status: 'shipped',
    route: '/chat/top_end_pr',
    fixtures: topicCardFixtures(true),
    render: renderChat,
  },
  {
    name: 'card-desktop',
    title: '话题里的卡片 · 结束这个话题？（桌面）',
    ...DESK,
    status: 'shipped',
    route: '/chat/top_end_pr',
    fixtures: topicCardFixtures(false),
    render: renderChat,
  },
  {
    name: 'card-decided-desktop',
    title: '话题里的卡片 · 已决定（桌面）',
    ...DESK,
    status: 'shipped',
    route: '/chat/top_end_pr',
    fixtures: topicCardFixtures(true),
    render: renderChat,
  },
]);

export default designFrames;
