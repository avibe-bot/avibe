// SCRATCH (the 待办 lab), never merged. 待办 to hold in the hand, inside the shipped pages: the Inbox with a third
// tab, a conversation with the bar a tap on a bubble brings, and the search page. What a server would keep is kept
// by the page (`todoStore`), and a small server of the lab answers the page's reads and its send.
// Every name and sentence here is made up. A private page may hand in a real list by the address's fragment
// (`#real=<base64 of JSON>`): nothing of it is in this file.
import { Navigate, Route, Routes, useNavigate } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { SearchPage } from '@/components/workbench/SearchPage';
import { todoPlaces } from '@/components/workbench/todo/TodoMarks';
import { todoStore, type Crossed, type Hurry, type HurryForm, type Todo, type TodoKind } from '@/components/workbench/todo/todoStore';
import type { WorkbenchMessage } from '@/context/ApiContext';
import type { Bot, BotAvatar } from '@/lib/bots';
import type { TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec } from '../../frame';
import { bot, botConversationApi, inboxRow, session, type WorkbenchFixtures } from '../../shell/fixtures';
import { designNetwork, type DesignResponder } from '../../shell/network';
import { agentsApi } from '../../shell/teamFixtures';
import { chatFixtures, idleTurn, message } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

// A page to hold shows today's times, as his own does: there the real clock runs. The shell fixes the clock
// once; in the built page this file is read BEFORE that, on the canvas after it. So the clock is set right here
// and again when the page is first drawn: whichever came first, the fixed one does not stay.
const HOLDING = typeof window !== 'undefined' && (new URLSearchParams(window.location.search).get('frame') ?? '').startsWith('todo/lab/try');
function realClock() {
  if (!HOLDING) return;
  // The fixed clock is a class on top of the real one.
  const below = Object.getPrototypeOf(Date) as DateConstructor;
  if (typeof below?.now === 'function') globalThis.Date = below;
}
realClock();

// ----- What the lab is told -----

interface Said {
  id: string;
  by: 'agent' | 'user';
  text: string;
  /** Minutes ago, or the moment itself. */
  at: number | string;
  /** The buttons a partner's message ends with. */
  replies?: string[];
  /** The one of them he pressed. */
  chosen?: string;
  /** The card with which a partner proposes to end the topic; `text` is its one sentence, what came of the matter. */
  end?: boolean;
}
interface Chat {
  /** A topic's id; a partner's main chat has none and is `ses_<handle>`. */
  id?: string;
  partner: string;
  /** Null: the partner's main chat. */
  title: string | null;
  messages: Said[];
}
interface Waiting {
  id: string;
  kind?: TodoKind;
  what: string;
  chat: string;
  message: string;
  at: number | string;
  hurry?: Hurry;
  by?: 'you' | 'partner';
  /** When he answered it, if he has. */
  answeredAt?: number | string;
  staged?: boolean;
}
interface Gone extends Waiting {
  crossedBy: Crossed['crossedBy'];
  crossedAt: number | string;
  why?: string;
}
interface LabData {
  cast: { handle: string; name: string; role?: string; avatar: BotAvatar | null }[];
  chats: Chat[];
  todos: Waiting[];
  crossed: Gone[];
}

/** The stand-in: an invented cast and invented matters, in the shapes a real day has. */
const STAND_IN: LabData = {
  cast: [
    { handle: 'main', name: '', role: '你的第一联系人', avatar: { kind: 'mascot' } },
    { handle: 'pm', name: '产品经理', role: '需求池整理与优先级', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 } },
    { handle: 'release', name: '发布负责人', role: '版本发布与验收', avatar: { kind: 'emoji', emoji: '🚀', hue: 262 } },
  ],
  chats: [
    {
      partner: 'main', title: null,
      messages: [{ id: 'm_main_1', by: 'agent', at: 62, text: '今天的发布都检查好了，**只等你回一句，16:00 前**。\n\n16:00 前没有你的话，今天就不发，改天再约，不会出问题。' }],
    },
    {
      id: 'toplab0000001', partner: 'pm', title: '登录：两步验证',
      messages: [{ id: 'm_two_1', by: 'agent', at: 255, text: '**可行，而且现在存的格式就是按「可以有好几把」设计的。**\n\n要做的是多一步添加第二把，和丢了一把以后怎么办。先定方向：做不做？', replies: ['👍 就按两把做', '丢了一把怎么办', '两把都丢了呢'] }],
    },
    {
      id: 'toplab0000002', partner: 'pm', title: '邮件：域名',
      messages: [
        { id: 'm_mail_1', by: 'agent', at: 335, text: '**专门的一台，我同意。** 被举报的信可能就是骗子写的，读它的伙伴手里不该有别的东西。\n\n这台放哪，你定。', replies: ['👍 单独开一台', '就放测试机', '再想想'] },
        { id: 'm_mail_2', by: 'agent', at: 290, text: '**大文件通了，请你用手机寄一张照片试试。**\n\n1. 用你平时的邮箱寄到测试地址\n2. 打开通讯录里的邮件，看它在不在', replies: ['👍 收到了，正常', '没收到', '有地方不对'] },
      ],
    },
    {
      id: 'toplab0000003', partner: 'pm', title: '模型网关：路由拖不动',
      messages: [{ id: 'm_drag_1', by: 'agent', at: 470, text: '**修好了。** 我在浏览器里拖过一次，能换位置。差你在笔记本上拖一个文件进聊天框试试。', replies: ['✅ 拖进去了', '还是不行'] }],
    },
    {
      id: 'toplab0000004', partner: 'pm', title: '通讯录：分组',
      messages: [{ id: 'm_group_1', by: 'agent', at: 300, text: '**分组在测试环境上了，你可以看。** 好友列表现在分成「本机伙伴」和「我的好友」，手机和电脑都是。', replies: ['👍 就这样', '有地方要改'] }],
    },
    {
      id: 'toplab0000005', partner: 'release', title: '社区的那个 PR',
      messages: [
        { id: 'm_pr_1', by: 'agent', at: 200, text: '两处都按你说的定了：合进去，作者那边我回过了。' },
        { id: 'm_pr_end', by: 'agent', at: 95, text: '合进去了，排在最后，默认不开。', end: true },
      ],
    },
    // What follows is made up for the walk-through and says so on its rows.
    {
      id: 'toplab0000006', partner: 'main', title: '演示话题：周报的格式',
      messages: [
        { id: 'm_demo_1', by: 'agent', at: 240, text: '周报按你定的三段写好了，以后每周五发。' },
        { id: 'm_end_demo_1', by: 'agent', at: 238, text: '周报的格式定了，以后每周五发。', end: true },
      ],
    },
    {
      id: 'toplab0000007', partner: 'pm', title: '演示话题：图标的颜色',
      messages: [
        { id: 'm_demo_2', by: 'agent', at: 330, text: '图标换成你选的那版了，三处都改好。' },
        { id: 'm_end_demo_2', by: 'agent', at: 329, text: '图标换好了，三处都改了。', end: true },
      ],
    },
  ],
  todos: [
    { id: 't_a', what: '回一句：今天发不发', chat: 'ses_main', message: 'm_main_1', at: 62, hurry: 'urgent' },
    { id: 't_b', what: '定下登录要不要两步验证', chat: 'toplab0000001', message: 'm_two_1', at: 255 },
    { id: 't_c', what: '定下退信的那台机器放哪', chat: 'toplab0000002', message: 'm_mail_1', at: 335 },
    { id: 't_d', what: '用手机寄一张照片试试', chat: 'toplab0000002', message: 'm_mail_2', at: 290 },
    { id: 't_e', what: '在笔记本上拖一个文件进聊天框', chat: 'toplab0000003', message: 'm_drag_1', at: 470, hurry: 'later' },
    { id: 't_f', what: '看看通讯录分组对不对', chat: 'toplab0000004', message: 'm_group_1', at: 300, hurry: 'later' },
    { id: 't_end', kind: 'ending', what: '结束这个话题？', chat: 'toplab0000005', message: 'm_pr_end', at: 95, hurry: 'later' },
    { id: 't_end_1', kind: 'ending', what: '结束这个话题？', chat: 'toplab0000006', message: 'm_end_demo_1', at: 238, hurry: 'later', staged: true },
    { id: 't_end_2', kind: 'ending', what: '结束这个话题？', chat: 'toplab0000007', message: 'm_end_demo_2', at: 329, hurry: 'later', staged: true },
  ],
  crossed: [
    { id: 't_x', what: '下单一台 8 核的机器', chat: 'ses_main', message: 'm_main_1', at: 150, crossedBy: 'partner', crossedAt: 30, why: '已经有一台空着的，先不用买' },
  ],
};

/** What the page's address hands in, if anything. */
function asked(): { data: LabData; real: boolean; form: HurryForm; empty: boolean } {
  const query = new URLSearchParams(typeof window === 'undefined' ? '' : window.location.search);
  const form: HurryForm = query.get('form') === 'b' ? 'chip' : 'word';
  const empty = query.get('empty') === '1';
  const hash = typeof window === 'undefined' ? '' : window.location.hash;
  const packed = hash.startsWith('#real=') ? hash.slice(6) : '';
  if (packed) {
    try {
      const bytes = Uint8Array.from(atob(packed.replace(/-/g, '+').replace(/_/g, '/')), (each) => each.charCodeAt(0));
      return { data: JSON.parse(new TextDecoder().decode(bytes)) as LabData, real: true, form, empty };
    } catch {
      // A damaged fragment: the stand-in.
    }
  }
  return { data: STAND_IN, real: false, form, empty };
}

// ----- The lab's small server -----

const chatId = (chat: Chat) => chat.id ?? `ses_${chat.partner}`;
const moment = (at: number | string) => (typeof at === 'number' ? new Date(Date.now() - at * 60_000).toISOString() : at);

const rows = new Map<string, WorkbenchMessage[]>();
const rowOf = (chat: Chat, said: Said): WorkbenchMessage => {
  const when = moment(said.at);
  return message(said.by, said.by === 'user' ? 'user' : 'result', said.text, 0, {
    id: said.id,
    session_id: chatId(chat),
    scope_id: null,
    created_at: when,
    updated_at: when,
    delivered_at: when,
    read_at: when,
    ...(said.by === 'agent' ? { metadata: { author_backend: 'vibey' } } : {}),
    content: {
      ...(said.replies ? { quick_replies: said.replies } : {}),
      ...(said.chosen ? { quick_reply_chosen: said.chosen } : {}),
      ...(said.end ? { end_topic: true } : {}),
    },
  });
};

const pageOf = (id: string): DesignResponder => ({ url }) => {
  const all = rows.get(id) ?? [];
  const after = url.searchParams.get('after_id');
  const before = url.searchParams.get('before_id');
  if (after) return { messages: all.slice(all.findIndex((each) => each.id === after) + 1), next_after_id: null, next_before_id: null };
  if (before) return { messages: all.slice(0, Math.max(0, all.findIndex((each) => each.id === before))), next_after_id: null, next_before_id: null };
  return { messages: all, next_after_id: null, next_before_id: null };
};

/** His send: the row a server answers with. A button of a message, or an answer that quotes it, is his answer to what hangs on it. */
const postTo = (id: string): DesignResponder => ({ body }) => {
  const sent = (body ?? {}) as { text?: string; content?: Record<string, unknown>; metadata?: { quick_reply_for?: string }; quote?: { message_id?: string } };
  const all = rows.get(id) ?? [];
  const when = new Date().toISOString();
  const answers = sent.metadata?.quick_reply_for ?? sent.quote?.message_id ?? null;
  const target = answers ? all.find((each) => each.id === answers) : undefined;
  const mine = message('user', 'user', String(sent.text ?? ''), 0, {
    id: `m_sent_${Date.now().toString(36)}`,
    session_id: id,
    scope_id: null,
    created_at: when,
    updated_at: when,
    delivered_at: when,
    read_at: when,
    content: sent.content ?? {},
    metadata: sent.metadata ?? {},
    ...(target && sent.quote
      ? { quote: { message_id: target.id, number: null, author: 'agent', author_name: null, at: target.created_at, state: 'ok', text: (target.text ?? '').split('\n')[0].replace(/[*_`]/g, ''), chosen: true } }
      : {}),
  } as Partial<WorkbenchMessage>);
  let next = [...all, mine];
  if (target && sent.metadata?.quick_reply_for) {
    const chosen = { ...target, content: { ...(target.content as object), quick_reply_chosen: String(sent.text ?? '') } } as WorkbenchMessage;
    next = next.map((each) => (each.id === target.id ? chosen : each));
    window.setTimeout(() => designNetwork.emit('message.updated', chosen), 60);
  }
  rows.set(id, next);
  if (answers) todoStore.answered(answers);
  return new Promise((resolve) => window.setTimeout(() => resolve(mine), 160));
};

function fixturesOf(data: LabData, tab: 'todo' | 'all' = 'todo'): WorkbenchFixtures {
  const bots: Bot[] = data.cast.map((each) => bot(each.handle, each.name, each.role ?? '', each.avatar));
  const nameOf = (handle: string) => bots.find((each) => each.handle === handle)?.display_name ?? handle;
  let api: Record<string, unknown> = { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined } };
  for (const chat of data.chats) {
    const id = chatId(chat);
    const base = `/api/sessions/${id}`;
    const subject = bots.find((each) => each.handle === chat.partner)!;
    const drawn = chat.title === null
      ? botConversationApi(subject, bots, [])
      : chatFixtures({
          session: { id, title: chat.title, visibility: 'topic', partner: chat.partner, project_id: null, agent_name: null, agent_backend: null, model: null },
          messages: [],
        }).api ?? {};
    const bootstrap = drawn[`${base}/bootstrap`] as Record<string, unknown>;
    // Which model a partner runs on is its own fact: the lab names none, in a main chat as in a topic.
    const noModel = { model: null, reasoning_effort: null };
    const unnamed = chat.title === null
      ? {
          session: { ...(bootstrap.session as object), ...noModel },
          agents: ((bootstrap.agents as Record<string, unknown>[] | undefined) ?? []).map((each) => ({ ...each, ...noModel })),
        }
      : {};
    api = {
      ...api,
      ...drawn,
      ...(chat.title === null ? { [base]: { ...(drawn[base] as object), ...noModel } } : {}),
      [`${base}/bootstrap`]: () => ({ ...bootstrap, ...unnamed, messages: rows.get(id) ?? [], turn_state: idleTurn }),
      [`${base}/turn-state`]: idleTurn,
      [`${base}/messages`]: pageOf(id),
      [`POST ${base}/messages`]: postTo(id),
      [`${base}/queue`]: { queued: [] },
      [`${base}/browser-handovers`]: { handovers: [] },
    };
  }
  const inbox = data.chats
    .map((chat) => {
      const last = [...chat.messages].reverse().find((each) => !each.end) ?? chat.messages[chat.messages.length - 1];
      const words = (last?.text ?? '').split('\n')[0].replace(/[*_`]/g, '');
      const when = moment(last?.at ?? 0);
      return {
        ...inboxRow(chatId(chat), null, chat.title ?? nameOf(chat.partner), words, 0, 0, chat.title === null ? {} : { partner: chat.partner, agent_backend: 'vibey' }),
        last_activity_at: when,
        preview_at: when,
      };
    })
    .sort((a, b) => Date.parse(b.last_activity_at) - Date.parse(a.last_activity_at));
  // The topic list of today: the lab's topics, newest first, in no Project.
  const topics: TopicRowData[] = data.chats
    .filter((chat) => chat.title !== null)
    .map((chat) => {
      const id = chatId(chat);
      const last = [...chat.messages].reverse().find((each) => !each.end) ?? chat.messages[chat.messages.length - 1];
      const when = moment(last?.at ?? 0);
      return {
        ...session(id, '', chat.title ?? '', {
          scope_id: `avibe::topic::${id}`,
          project_id: null,
          agent_id: null,
          agent_name: null,
          agent_backend: null,
          agent_variant: null,
          model: null,
          reasoning_effort: null,
          visibility: 'topic',
          agent_status: 'idle',
          native_session_id: null,
          updated_at: when,
          last_active_at: when,
          pinned: false,
        }),
        partner: chat.partner,
        sentence: last ? { text: (last.text ?? '').split('\n')[0].replace(/[*_`]/g, ''), message_id: last.id, at: when, ...(last.by === 'user' ? { speaker: { kind: 'you' as const } } : {}) } : null,
        sorted_at: when,
        capabilities: { can_chat: true, can_move: true, can_edit: true },
      };
    })
    .sort((a, b) => Date.parse(b.sorted_at) - Date.parse(a.sorted_at));
  return workbenchFixtures(api, {
    bots,
    botStatus: {},
    projects: [],
    topicList: { root: topics, rootTotal: topics.length },
    inboxSessions: inbox,
    unreadBySession: {},
    storage: { 'vibe-remote:inbox-filter': JSON.stringify({ tab }) },
  });
}

/** Once per page: the conversations as the lab's server holds them, and the two lists as they stand. */
let begun = false;
function begin(data: LabData, opening: { form: HurryForm; empty?: boolean; endings?: number; approval?: boolean }) {
  if (begun) return;
  begun = true;
  realClock();
  const bots = new Map(data.cast.map((each) => [each.handle, each]));
  for (const chat of data.chats) {
    rows.set(chatId(chat), chat.messages.map((said) => rowOf(chat, said)));
    todoPlaces.set(chatId(chat), { topic: chat.title, partner: chat.partner });
    for (const said of chat.messages) todoPlaces.setMessage(said.id, chatId(chat));
  }
  const chatOf = (id: string) => data.chats.find((each) => chatId(each) === id);
  const todoOf = (each: Waiting): Todo => {
    const chat = chatOf(each.chat);
    return {
      id: each.id,
      kind: each.kind ?? 'message',
      what: each.what,
      sessionId: each.chat,
      messageId: each.message,
      topic: chat?.title ?? null,
      partner: chat?.partner ?? [...bots.keys()][0],
      by: each.by ?? 'partner',
      at: moment(each.at),
      hurry: each.hurry ?? null,
      // A proposal to end a topic carries the partner's own sentence: the words of its card.
      ...(each.kind === 'ending' ? { note: chat?.messages.find((said) => said.id === each.message)?.text ?? '' } : {}),
      ...(each.answeredAt === undefined ? {} : { answeredAt: moment(each.answeredAt) }),
      staged: each.staged,
    };
  };
  // What is made up for the walk-through can be left out: how many proposals to end a topic, the approval that waits.
  let endingsLeft = opening.endings ?? 99;
  const todos = opening.empty ? [] : data.todos.filter((each) => {
    if (each.kind === 'approval') return opening.approval !== false;
    if (each.kind !== 'ending') return true;
    endingsLeft -= 1;
    return endingsLeft >= 0;
  }).map(todoOf);
  todoStore.seed({
    todos,
    crossed: opening.empty ? [] : data.crossed.map((each) => ({ ...todoOf(each), crossedBy: each.crossedBy, crossedAt: moment(each.crossedAt), why: each.why })),
    kept: [],
    form: opening.form,
    endings: {},
  });
}

// ----- The page -----

function InboxRoute() {
  const navigate = useNavigate();
  return <InboxPage onOpenSearch={() => void navigate('/search')} />;
}

/** The shipped shell with the pages the lab walks through; any other door leads back to the Inbox. */
const App = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxRoute />} />
      <Route path="/search" element={<SearchPage />} />
      <Route path="/projects" element={<ProjectsPage />} />
      <Route path="/chat/:sessionId" element={<ChatPage />} />
      <Route path="*" element={<Navigate to="/inbox" replace />} />
    </Route>
  </Routes>
);

const given = asked();
const query = new URLSearchParams(typeof window === 'undefined' ? '' : window.location.search);
const opening = {
  form: given.form,
  empty: given.empty,
  endings: query.has('endings') ? Number(query.get('endings')) : 99,
  approval: query.get('approval') !== '0',
};

const lab = (name: string, title: string, size: { width: number; height: number }, more: Partial<FrameSpec> = {}, start: Partial<typeof opening> = {}, tab: 'todo' | 'all' = 'todo'): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: '/inbox',
  fixtures: fixturesOf(given.data, tab),
  render: () => {
    begin(given.data, { ...opening, ...start });
    return <App />;
  },
  ...more,
});

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1280, height: 800 };
const FIRST = '[data-todo] >> nth=0';

const designFrames = frames([
  lab('try', '待办 · 拿在手里（手机）', PHONE),
  lab('try-desk', '待办 · 拿在手里（桌面）', DESK),
  lab('list', '收件箱第三栏 · 待办', PHONE),
  lab('list-empty', '待办 · 都办完了', PHONE, {}, { empty: true }),
  lab('list-one-ending', '待办 · 只有一个话题可以结束：它就是最后一行', PHONE, {}, { endings: 1 }),
  lab('crossed', '待办 · 今天划掉的，展开', PHONE, { click: ['[data-folded="crossed"] button'] }),
  lab('sheet', '待办 · 长按一行：着急程度', PHONE, { click: [{ rightClick: FIRST }] }),
  lab('chat', '点一行：回到那句话', PHONE, { click: ['[data-todo] >> nth=1'], wait: 600 }),
  lab('bar', '点一下气泡：待办和收藏在引用、复制后面', PHONE, { click: ['[data-todo] >> nth=1', '[data-message-bubble] >> nth=0'], wait: 600 }),
  lab('endings-open', '待办 · 三个话题可以结束，折成一行，点开', PHONE, { click: ['[data-folded="endings"] button'] }),
  lab('end-card', '话题里的卡片：结束这个话题？', PHONE, { click: ['[data-folded="endings"] button', '[data-todo-kind="ending"] >> nth=0'], wait: 600 }),
  lab('end-card-answered', '话题里的卡片：答过以后留在话题里', PHONE, { click: ['[data-folded="endings"] button', '[data-todo-kind="ending"] >> nth=0', '[data-end-topic="stay"]'], wait: 600 }),
  lab('end-card-desk', '桌面 · 话题里的卡片', DESK, { click: ['[data-folded="endings"] button', '[data-todo-kind="ending"] >> nth=0'], wait: 600 }),
  lab('end-card-desk-pr', '桌面 · 话题里的卡片（社区的那个 PR）', DESK, { click: ['[data-folded="endings"] button', '[data-todo-kind="ending"] >> nth=2'], wait: 600 }),
  lab('desk', '桌面 · 待办', DESK),
  lab('all', '收件箱 · 全部（今天的样子）', PHONE, {}, {}, 'all'),
]);

export default designFrames;
