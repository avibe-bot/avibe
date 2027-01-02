// The Inbox icon says that something urgent waits to be done (owner decision, 2027-01-02; avibe-bot/avibe#7639). Only the
// urgent ones: he leaves the others lying on purpose, and a number that stands there for days disturbs (the same day).
//   something unread                the number of unread, exactly as before
//   nothing unread, urgent to-dos    their number, quietly: the unread pill's shape and place without its colour
//   neither                          nothing, also while others wait
// The list under 「都看完了，还有这些在等你」, the 待办 tab with its number and the peek's line hold all of them. 「待办」 under a
// message opens that tab.
//   desk-*, phone-*   the three states, elsewhere in the product; the Inbox once it is opened; more than 99; the peek,
//                     whose head line names the to-dos then
// A filled grey pill, a bare figure and grey figures in the ring were tried and dropped (Product, 2027-01-02).
// Every partner, chat and sentence is made up.
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import type { TodoItem } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { bot, botConversationApi, inboxRow, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { idleTurn, message } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const BOTS = [
  bot('main', '', pick('你的第一联系人', 'Your main partner'), { kind: 'mascot' }),
  bot('planner', pick('计划伙伴', 'Planner'), pick('日程与需求整理', 'Scheduling & triage'), { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('ship', pick('发布伙伴', 'Release'), pick('版本发布与检查', 'Releases & checks'), { kind: 'emoji', emoji: '🚀', hue: 262 }),
];

const todo = (n: number, partner: string, topic: string | null, line: string, minutes: number, hurry: TodoItem['hurry'] = null): TodoItem => ({
  id: `m_todo_${n}:0`, message_id: `m_todo_${n}`, n: 0, session_id: topic ? `top_sample_${n}` : `ses_${partner}`, partner, topic,
  kind: 'message', line, words: null, hurry, by: { kind: 'partner' }, at: ago(minutes), answered_at: null, answered_by: null,
});

/** Six things that wait; the first is marked urgent. */
const SIX: TodoItem[] = [
  todo(1, 'main', null, pick('回一句：今天发不发版', 'Reply on whether to ship today'), 45, 'urgent'),
  todo(2, 'planner', pick('登录：两步验证', 'Sign-in: two-step check'), pick('定下要不要加第二把通行密钥', 'Decide on adding a second passkey'), 180),
  todo(3, 'ship', pick('文档：英文目录', 'Docs: English index'), pick('看一眼新版目录的顺序', 'Glance at the updated outline order'), 320),
  todo(4, 'planner', pick('邮件：域名', 'Mail: domain'), pick('选一个测试用的发信域名', 'Pick a domain for test mail'), 400),
  todo(5, 'ship', pick('说明：发布日志', 'Notes: changelog'), pick('确认这一版要写进更新说明的三条', 'Confirm the three highlights for release notes'), 520),
  todo(6, 'main', null, pick('下周的值班表，看一下有没有冲突', 'Check next week’s rota for clashes'), 900, 'later'),
];
const MANY: TodoItem[] = Array.from({ length: 120 }, (_, k) => todo(100 + k, 'planner', pick(`整理：第 ${k + 1} 项`, `Triage: item ${k + 1}`), pick('看一眼，定下做不做', 'Have a look and decide'), 60 + k * 30, 'urgent'));

const READ = [
  inboxRow('ses_main', null, '', pick('今天的发布检查好了，等你回一句。', 'Release checks are green; waiting on your word.'), 12, 0),
  inboxRow('top_sample_2', null, pick('登录：两步验证', 'Sign-in: two-step check'), pick('可以按两把通行密钥来设计。', 'We can design for two passkeys.'), 35, 0, { partner: 'planner', agent_backend: 'vibey' }),
];
const UNREAD = [
  inboxRow('ses_ship', null, '', pick('英文目录排好了，发你看一眼。', 'The English index is in order; have a look.'), 4, 2),
  inboxRow('top_sample_2', null, pick('登录：两步验证', 'Sign-in: two-step check'), pick('可以按两把通行密钥来设计。', 'We can design for two passkeys.'), 35, 1, { partner: 'planner', agent_backend: 'vibey' }),
  READ[0],
];

const CHAT = [
  message('agent', 'result', pick('今天的发布都检查好了，**只等你回一句，16:00 前**。\n\n如果今天不发，明天再约也可以。', 'Release checks are all green — **just waiting on your word before 16:00**.\n\nIf not today, tomorrow works too.'), 45, {
    id: 'm_todo_1', session_id: 'ses_main', scope_id: null, metadata: { author_backend: 'vibey' },
  }),
];

type State = 'unread' | 'todos' | 'none' | 'many';

function fixturesOf(state: State): WorkbenchFixtures {
  const rows = state === 'unread' ? UNREAD : READ;
  const unread: Record<string, number> = state === 'unread' ? { ses_ship: 2, top_sample_2: 1 } : {};
  const total = Object.values(unread).reduce((sum, each) => sum + each, 0);
  const todos = state === 'none' ? [] : state === 'many' ? MANY : SIX;
  return workbenchFixtures(
    {
      ...agentsApi,
      ...botConversationApi(BOTS[0], BOTS, CHAT),
      '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
      '/api/sessions/ses_main/turn-state': idleTurn,
      '/api/sessions/ses_main/browser-handovers': { handovers: [] },
      '/api/inbox': { sessions: rows, unread_by_session: unread, unread_total: total, unread_sessions: Object.keys(unread).length },
    },
    {
      bots: BOTS,
      botStatus: {},
      inboxSessions: rows,
      unreadBySession: unread,
      inboxTab: 'unread',
      todos: { todos, struckToday: [], todosStatus: 'loaded', todosLoadedOnce: true },
    },
  );
}

const shell = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
      <Route path="/projects" element={<ProjectsPage />} />
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Route>
  </Routes>
);

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1280, height: 800 };
const desk = (name: string, title: string, state: State, route = '/chat/ses_main'): FrameSpec => (
  { name, title, ...DESK, status: 'shipped', route, fixtures: fixturesOf(state), render: shell }
);
const phone = (name: string, title: string, state: State, route = '/projects'): FrameSpec => (
  { name, title, ...PHONE, status: 'shipped', route, fixtures: fixturesOf(state), render: shell }
);

const designFrames = frames([
  desk('desk-unread', '桌面 · 有未读：未读的数字，和今天一样', 'unread'),
  desk('desk-todos', '桌面 · 都看完了，6 件待办里 1 件急的：只有它的数字，安静的', 'todos'),
  desk('desk-none', '桌面 · 都看完了，也没有待办：什么都没有', 'none'),
  desk('desk-todos-inbox', '桌面 · 点开收件箱：「都看完了，还有这些在等你」，正好 6 行', 'todos', '/inbox'),
  desk('desk-many', '桌面 · 超过 99 件急的：99+', 'many'),
  { ...desk('desk-todos-peek', '桌面 · 鼠标停在图标上：浮层标题下面那一行，多说一句「6 件待办」', 'todos'), hover: 'a[href="/inbox"]', hoverWait: 400 },
  phone('phone-unread', '手机 · 有未读：未读的数字，和今天一样', 'unread'),
  phone('phone-todos', '手机 · 都看完了，6 件待办里 1 件急的', 'todos'),
  phone('phone-none', '手机 · 都看完了，也没有待办', 'none'),
  phone('phone-todos-inbox', '手机 · 点开收件箱：正好 6 行', 'todos', '/inbox'),
  phone('phone-many', '手机 · 超过 99 件急的：99+', 'many'),
]);

export default designFrames;
