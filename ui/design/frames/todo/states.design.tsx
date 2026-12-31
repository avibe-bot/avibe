// Shipped states of 待办 and 收藏 (third Inbox tab, today's crossed-off fold, error states,
// Viewer without the third tab, 收藏 under search, and message marks in chat).
// All cast, chats, and text here are invented sample data.
import { Route, Routes } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';
import { SearchPage } from '@/components/workbench/SearchPage';
import type { KeepItem, StruckTodoItem, TodoItem } from '@/context/ApiContext';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { bot, botConversationApi, inboxRow, viewer, type TodosFixture, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { idleTurn, message } from '../chat/fixtures';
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

const SAMPLE_TODOS: TodoItem[] = [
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
    words: { text: pick('要不要加第二把通行密钥', 'adding a second passkey'), nth: 0, of: 1 },
    hurry: null,
    by: { kind: 'me' },
    at: ago(180),
    answered_at: null,
    answered_by: null,
  },
  {
    // An ordinary chat, whichever program answers in it: its title stands where a partner's row has the name.
    id: 'm_chat_1:1',
    message_id: 'm_chat_1',
    n: 1,
    session_id: 'ses_sample_build',
    partner: null,
    topic: null,
    title: pick('构建脚本：把安装包的缓存和旧产物一起清掉', 'Build scripts: clear the package cache and old outputs together'),
    agent_backend: 'claude',
    kind: 'message',
    line: pick('选一下：保留最近两份，还是只留一份', 'Pick one: keep the last two builds, or only one'),
    words: null,
    hurry: null,
    by: { kind: 'me' },
    at: ago(200),
    answered_at: null,
    answered_by: null,
  },
  {
    id: 'm_ship_1:0',
    message_id: 'm_ship_1',
    n: 0,
    session_id: 'top_sample_docs',
    partner: 'ship',
    topic: pick('文档：英文目录', 'Docs: English index'),
    kind: 'message',
    line: pick('看一眼新版目录的顺序', 'Glance at the updated outline order'),
    words: null,
    hurry: 'later',
    by: { kind: 'partner' },
    at: ago(320),
    answered_at: null,
    answered_by: null,
  },
  {
    id: 'm_plan_2:0',
    message_id: 'm_plan_2',
    n: 0,
    session_id: 'top_sample_mail',
    partner: 'planner',
    topic: pick('邮件：域名', 'Mail: domain'),
    kind: 'message',
    line: pick('选一个测试用的发信域名', 'Pick a domain for test mail'),
    words: null,
    hurry: null,
    by: { kind: 'partner' },
    at: ago(240),
    answered_at: ago(15),
    answered_by: { kind: 'me' },
  },
  {
    id: 'm_ship_2:0',
    message_id: 'm_ship_2',
    n: 0,
    session_id: 'top_sample_notes',
    partner: 'ship',
    topic: pick('说明：发布日志', 'Notes: changelog'),
    kind: 'message',
    line: pick('确认这一版要写进更新说明的三条', 'Confirm the three highlights for release notes'),
    words: null,
    hurry: null,
    by: { kind: 'partner' },
    at: ago(210),
    answered_at: ago(35),
    answered_by: { kind: 'person', name: 'Sam' },
  },
];

const SAMPLE_STRUCK: StruckTodoItem[] = [
  {
    id: 'm_x_partner:0',
    message_id: 'm_x_partner',
    n: 0,
    session_id: 'ses_main',
    partner: 'main',
    topic: null,
    kind: 'message',
    line: pick('采购一台备用测试机', 'Order a spare test machine'),
    words: null,
    hurry: null,
    by: { kind: 'partner' },
    at: ago(200),
    answered_at: null,
    answered_by: null,
    struck_by: { kind: 'partner' },
    struck_at: ago(20),
    why: pick('机房里还有一台空着的，先不用买', 'There is already an idle machine ready to use'),
  },
  {
    id: 'm_x_person:1',
    message_id: 'm_x_person',
    n: 1,
    session_id: 'top_sample_login',
    partner: 'planner',
    topic: pick('登录：两步验证', 'Sign-in: two-step check'),
    kind: 'message',
    line: pick('核对旧设备的恢复码提示', 'Review recovery code prompt for older devices'),
    words: null,
    hurry: null,
    by: { kind: 'me' },
    at: ago(260),
    answered_at: null,
    answered_by: null,
    struck_by: { kind: 'person', name: 'Sam' },
    struck_at: ago(40),
    why: null,
  },
  {
    id: 'm_x_owner:1',
    message_id: 'm_x_owner',
    n: 1,
    session_id: 'top_sample_docs',
    partner: 'ship',
    topic: pick('文档：英文目录', 'Docs: English index'),
    kind: 'message',
    line: pick('核对命令行示例的默认值', 'Check default values in CLI examples'),
    words: null,
    hurry: null,
    by: { kind: 'me' },
    at: ago(300),
    answered_at: null,
    answered_by: null,
    struck_by: { kind: 'owner' },
    struck_at: ago(65),
    why: null,
  },
  {
    id: 'm_x_ended:0',
    message_id: 'm_x_ended',
    n: 0,
    session_id: 'top_sample_done',
    partner: 'ship',
    topic: pick('周报：模板', 'Weekly report: template'),
    kind: 'message',
    line: pick('确认周五发送时间', 'Confirm Friday send time'),
    words: null,
    hurry: null,
    by: { kind: 'partner' },
    at: ago(400),
    answered_at: null,
    answered_by: null,
    struck_by: { kind: 'ended' },
    struck_at: ago(80),
    why: null,
  },
];

const SAMPLE_KEEPS: KeepItem[] = [
  {
    id: 'm_main_1',
    message_id: 'm_main_1',
    session_id: 'ses_main',
    partner: 'main',
    topic: null,
    title: null,
    line: pick('周四 16:00 前确认发布窗口，不急着当天上线', 'Confirm release window by Thu 16:00'),
    words: null,
    at: ago(30),
  },
  {
    id: 'm_plan_1#0:passkey',
    message_id: 'm_plan_1',
    session_id: 'top_sample_login',
    partner: 'planner',
    topic: pick('登录：两步验证', 'Sign-in: two-step check'),
    title: pick('登录：两步验证', 'Sign-in: two-step check'),
    line: pick('第二把通行密钥走同一份加密格式', 'Second passkey uses the same envelope format'),
    words: { text: pick('第二把通行密钥走同一份加密格式', 'Second passkey uses the same envelope format'), nth: 0, of: 1 },
    at: ago(110),
  },
  {
    id: 'm_ord_1',
    message_id: 'm_ord_1',
    session_id: 'ses_ordinary_1',
    partner: null,
    topic: null,
    title: pick('构建缓存清理脚本', 'Build cache cleanup script'),
    agent_backend: 'codex',
    line: pick('保留最近两份安装包，其余按 14 天清理', 'Keep last two installers, prune the rest after 14 days'),
    words: null,
    at: ago(240),
  },
];

const SAMPLE_INBOX = [
  inboxRow('ses_main', null, '', pick('今天的发布检查好了，等你回一句。', 'Release checks are green; waiting on your word.'), 12, 1),
  inboxRow('top_sample_login', null, pick('登录：两步验证', 'Sign-in: two-step check'), pick('可以按两把通行密钥来设计。', 'We can design for two passkeys.'), 35, 0, {
    partner: 'planner',
    agent_backend: 'vibey',
  }),
];

function inboxShellFixtures(
  todos: TodosFixture,
  extra: Partial<WorkbenchFixtures> = {},
  tab: 'todo' | 'unread' = 'todo',
): WorkbenchFixtures {
  return workbenchFixtures(
    {
      ...agentsApi,
      '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
      '/api/inbox': { sessions: SAMPLE_INBOX, unread_by_session: { ses_main: 1 }, unread_total: 1, unread_sessions: 1 },
    },
    {
      bots: SAMPLE_BOTS,
      botStatus: {},
      projects: [],
      inboxSessions: SAMPLE_INBOX,
      unreadBySession: { ses_main: 1 },
      inboxTab: tab,
      todos,
      ...extra,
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

const renderSearch = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/search" element={<SearchPage />} />
    </Route>
  </Routes>
);

const CHAT_MESSAGES = [
  message('agent', 'result', pick('今天的发布都检查好了，**只等你回一句，16:00 前**。\n\n如果今天不发，明天再约也可以。', 'Release checks are all green — **just waiting on your word before 16:00**.\n\nIf not today, tomorrow works too.'), 45, {
    id: 'm_main_1',
    session_id: 'ses_main',
    scope_id: null,
    metadata: { author_backend: 'vibey' },
    content: { quick_replies: [pick('今天就发', 'Ship today'), pick('改天再说', 'Later')] },
  }),
  message('agent', 'result', pick('测试域名已经备好，选一个就可以开始发信验证。', 'Test domains are ready; pick one to begin verification.'), 20, {
    id: 'm_plan_2',
    session_id: 'ses_main',
    scope_id: null,
    metadata: { author_backend: 'vibey' },
    content: { quick_replies: [pick('用第一个', 'Use first')], quick_reply_chosen: pick('用第一个', 'Use first') },
  }),
];

function chatMarksFixtures(): WorkbenchFixtures {
  const mainBot = SAMPLE_BOTS[0];
  const baseApi = botConversationApi(mainBot, SAMPLE_BOTS, CHAT_MESSAGES);
  return workbenchFixtures(
    {
      ...agentsApi,
      ...baseApi,
      '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
      '/api/sessions/ses_main/turn-state': idleTurn,
      '/api/sessions/ses_main/browser-handovers': { handovers: [] },
    },
    {
      bots: SAMPLE_BOTS,
      botStatus: {},
      projects: [],
      inboxSessions: SAMPLE_INBOX,
      unreadBySession: {},
      todos: {
        todos: [SAMPLE_TODOS[0], { ...SAMPLE_TODOS[3], session_id: 'ses_main' }],
        struckToday: [],
        todosStatus: 'loaded',
        todosLoadedOnce: true,
        keeps: [SAMPLE_KEEPS[0]],
        keepsStatus: 'loaded',
        keepsLoadedOnce: true,
      },
    },
  );
}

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
    name: 'list-phone',
    title: '待办 · 手机列表（急、平常、不急、已回过、今天划掉的）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures({ todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-desktop',
    title: '待办 · 桌面列表',
    ...DESK,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures({ todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-desktop-hover',
    title: '待办 · 桌面悬停一行（⋯ 与划掉）',
    ...DESK,
    status: 'shipped',
    route: '/inbox',
    hover: '[data-todo] >> nth=0',
    fixtures: inboxShellFixtures({ todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-row-menu',
    title: '待办 · 一行的菜单（急、平常、不急、划掉）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    click: [{ rightClick: '[data-todo] >> nth=0' }],
    fixtures: inboxShellFixtures({ todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-crossed-open',
    title: '待办 · 今天划掉的展开（伙伴原因、他人名字、所有者、话题结束无放回来）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    click: ['[data-folded="crossed"] button'],
    fixtures: inboxShellFixtures({ todos: SAMPLE_TODOS.slice(0, 2), struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-empty',
    title: '待办 · 都办完了',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures({ todos: [], struckToday: [], todosStatus: 'loaded', todosLoadedOnce: true }),
    render: renderInbox,
  },
  {
    name: 'list-load-error',
    title: '待办 · 首次读取失败（不显空）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures({ todos: [], struckToday: [], todosStatus: 'failed', todosLoadedOnce: false }),
    render: renderInbox,
  },
  {
    name: 'list-refresh-error',
    title: '待办 · 刷新失败（保留已有行，提示在上）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures({
      todos: SAMPLE_TODOS.slice(0, 2),
      struckToday: [],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
      todosRefreshFailed: true,
    }),
    render: renderInbox,
  },
  {
    name: 'viewer-no-tab',
    title: '收件箱 · 观察者无待办栏',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures(
      { todos: [], struckToday: [], todosStatus: 'forbidden', todosLoadedOnce: false },
      { capabilities: viewer, instanceRole: 'viewer' },
      'todo',
    ),
    render: renderInbox,
  },
  {
    name: 'kept-phone',
    title: '收藏 · 搜索页空查询',
    ...PHONE,
    status: 'shipped',
    route: '/search',
    fixtures: inboxShellFixtures({ keeps: SAMPLE_KEEPS, keepsStatus: 'loaded', keepsLoadedOnce: true }),
    render: renderSearch,
  },
  {
    name: 'kept-desktop-hover',
    title: '收藏 · 桌面悬停一行（取消收藏）',
    ...DESK,
    status: 'shipped',
    route: '/search',
    hover: '[data-kept] >> nth=0',
    fixtures: inboxShellFixtures({ keeps: SAMPLE_KEEPS, keepsStatus: 'loaded', keepsLoadedOnce: true }),
    render: renderSearch,
  },
  {
    name: 'kept-error',
    title: '收藏 · 首次读取失败',
    ...PHONE,
    status: 'shipped',
    route: '/search',
    fixtures: inboxShellFixtures({ keeps: [], keepsStatus: 'failed', keepsLoadedOnce: false }),
    render: renderSearch,
  },
  {
    name: 'unread-caught-up-waiting',
    title: '未读 · 都看完了，还有待办在等（手机）',
    ...PHONE,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures(
      { todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true },
      { inboxSessions: [], unreadBySession: {} },
      'unread',
    ),
    render: renderInbox,
  },
  {
    name: 'unread-caught-up-waiting-desk',
    title: '未读 · 都看完了，还有待办在等（桌面）',
    ...DESK,
    status: 'shipped',
    route: '/inbox',
    fixtures: inboxShellFixtures(
      { todos: SAMPLE_TODOS, struckToday: SAMPLE_STRUCK, todosStatus: 'loaded', todosLoadedOnce: true },
      { inboxSessions: [], unreadBySession: {} },
      'unread',
    ),
    render: renderInbox,
  },
  {
    name: 'chat-marks',
    title: '对话 · 气泡下方的待办、已回过与收藏标记',
    ...PHONE,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: chatMarksFixtures(),
    render: renderChat,
  },
]);

export default designFrames;
