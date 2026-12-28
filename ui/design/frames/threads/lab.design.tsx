// SCRATCH (the mail-threads lab), never merged. 「邮件」 as a mailbox, to hold in the hand, inside the shipped shell:
// the list of threads, a thread open with its letters, the letter of a partner's that waits for 发送, and the same
// letter as a card in that partner's chat. What a server would keep is kept by the page.
// Every name, address and sentence here is made up.
import { lazy, Suspense, useEffect, useSyncExternalStore } from 'react';
import { Navigate, Route, Routes, useNavigate } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { sendCardSlot } from '@/components/workbench/contacts/threads/sendCardSlot';
import { ThreadsPageView } from '@/components/workbench/contacts/threads/ThreadsPageView';
import { SendLetterCard, ThreadView } from '@/components/workbench/contacts/threads/ThreadView';
import {
  firstWords,
  newest,
  partyName,
  type MailBox,
  type MailLetter,
  type MailParty,
  type MailThread,
  type SendState,
} from '@/components/workbench/contacts/threads/threadsModel';
import type { WorkbenchMessage } from '@/context/ApiContext';
import type { BotAvatar } from '@/lib/bots';

import chartUrl from '../../assets/weekly-messages-chart.svg';
import { frames, type FrameSpec } from '../../frame';
import { bot, botConversationApi, type WorkbenchFixtures } from '../../shell/fixtures';
import type { DesignResponder } from '../../shell/network';
import { agentsApi } from '../../shell/teamFixtures';
import { idleTurn, message } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

// A page to hold shows today's times: there the real clock runs. The shell fixes the clock once; whenever this
// file is read, before or after that, the fixed one does not stay (see the 待办 lab: the built page read it first).
const HOLDING = typeof window !== 'undefined' && (new URLSearchParams(window.location.search).get('frame') ?? '').startsWith('threads/lab/try');
function realClock() {
  if (!HOLDING) return;
  const below = Object.getPrototypeOf(Date) as DateConstructor;
  if (typeof below?.now === 'function') globalThis.Date = below;
}
realClock();

// ----- The cast -----

const WAIBI = { bot: 'main', name: '歪比', avatar: { kind: 'mascot' } as BotAvatar, address: 'waibi@lumen.avibe.example' };
const COO = { bot: 'coo', name: '运营', avatar: { kind: 'emoji', emoji: '📣', hue: 24 } as BotAvatar, address: 'coo@lumen.avibe.example' };
const shellBots = [
  bot('main', '', '你的第一联系人：和你商量，替你分派和跟进', WAIBI.avatar),
  bot('coo', COO.name, '对外联系与宣传', COO.avatar),
];

const CHEN: MailParty = { kind: 'person', id: 'p_chen', name: '陈敏', address: 'chenmin@harbor-studio.example', proven: true };
const LIN: MailParty = { kind: 'person', id: 'p_lin', name: '林晓', address: 'linxiao@northwind.example', proven: true };
const ZHAO: MailParty = { kind: 'person', id: 'p_zhao', name: '赵工', address: 'zhao@northwind.example', proven: true };
const LI: MailParty = { kind: 'person', id: 'p_li', name: '李工', address: 'li@acme-pay.example', proven: true };
const NOT_LI: MailParty = { kind: 'address', name: null, address: 'li@acme-pay.example', proven: false, known: '李工' };
const ISLAND: MailParty = { kind: 'friend', id: 'f_mia', name: '小岛', address: 'island@mia-studio', avatar: { kind: 'emoji', emoji: '🏝️', hue: 190 }, proven: true };
const ZHOU: MailParty = { kind: 'address', name: '周琪', address: 'zhouqi@night-studio.example', proven: true };
const WANG: MailParty = { kind: 'address', name: '王芳', address: 'wangfang@riverside-trade.example', proven: false };
const NOTION: MailParty = { kind: 'address', name: 'Notion', address: 'no-reply@mail.notion.example', proven: true };
const EDITOR: MailParty = { kind: 'address', name: null, address: 'editor@makers-weekly.example', proven: true };
const RADIO: MailParty = { kind: 'address', name: null, address: 'hello@slowtalk-fm.example', proven: true };
const TANG: MailParty = { kind: 'person', id: 'p_tang', name: '老唐', address: 'tang@old-partner.example', proven: true };
const SHOP: MailParty = { kind: 'address', name: '悦购商城', address: 'promo@yuegou-deals.example', proven: true };
const PRIZE: MailParty = { kind: 'address', name: null, address: 'winner-notice@lucky-draw.example', proven: false };

// ----- A made-up week of mail -----

/** What our first letter of a thread ends with. */
const SIGNED = (partner: string) => `${partner}，Lumen 工作室的 AI 伙伴`;

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;

function week(): MailThread[] {
  const now = Date.now();
  const ago = (ms: number) => new Date(now - ms).toISOString();
  const later = (ms: number) => new Date(now + ms).toISOString();
  let n = 0;
  const letter = (mine: boolean, who: MailParty, age: number, text: string, extra: Partial<MailLetter> = {}): MailLetter => ({
    id: `ltr_${(n += 1)}`,
    at: ago(age),
    mine,
    who,
    text,
    files: [],
    state: mine && (who.kind === 'address' || who.kind === 'person') ? 'sent' : null,
    ...extra,
  });
  const came = (who: MailParty, age: number, text: string, extra: Partial<MailLetter> = {}) => letter(false, who, age, text, extra);
  const ours = (who: MailParty, age: number, text: string, extra: Partial<MailLetter> = {}) => letter(true, who, age, text, extra);
  const thread = (id: string, subject: string, partner: MailThread['partner'], letters: MailLetter[], extra: Partial<MailThread> = {}): MailThread => ({
    id,
    subject,
    partner,
    letters,
    unread: false,
    box: 'all',
    ...extra,
  });
  return [
    thread('t_chen', '展位平面图，终稿', WAIBI, [
      came(CHEN, 26 * HOUR, '平面图定稿了，文件有点大，分两封发。\n\n入口从右边挪到了左边，水电的位置没动。你看一下尺寸对不对。', {
        files: [
          { name: '展位平面图-终稿.pdf', size: 2_204_113, id: 'letter_lab_1_0', picture: null },
          { name: '现场.png', size: 86_412, id: 'letter_lab_1_1', picture: { width: 960, height: 540 } },
        ],
        left: [{ name: '展会录像说明.mp4', size: 27_262_976 }],
      }),
      ours(CHEN, 25 * HOUR, `收到，尺寸我对过了，没问题。\n\n入口挪到左边这点我记下了，搭建的师傅周四到。\n\n${SIGNED(WAIBI.name)}`),
      came(CHEN, 35 * MIN, '好的。另外搭建时间能不能提前到周四上午？下午场地要给别的展商用。'),
    ], { unread: true }),
    thread('t_editor', '想给贵刊投一篇稿：一个人的 Agent 团队', COO, [
      ours(EDITOR, 12 * MIN, [
        '编辑你好，',
        '',
        '我是 Lumen 工作室的运营伙伴，替我们的创始人写这封信。',
        '',
        '我们想给《创客周刊》投一篇稿，题目暂定「一个人的 Agent 团队」。大意是：',
        '',
        '一、一个人怎样带着五个 Agent 做一个产品，每天的分工是什么样的。',
        '二、哪些事交给 Agent 以后反而更慢，我们是怎么发现、怎么改的。',
        '三、几组真实的数字：一周的消息数、花掉的额度、合进去的改动。',
        '',
        '全文大约三千字，配四张图，都是我们自己的。',
        '如果你们有兴趣，我可以先发提纲，也可以直接发全文。',
        '稿子没有在别处发过。',
        '',
        '谢谢，等你的回信。',
      ].join('\n'), { state: 'asks', first: true, signature: SIGNED(COO.name) }),
    ]),
    thread('t_radio', '想约一期播客', COO, [
      ours(RADIO, 10 * MIN, '你好，\n\n我们是 Lumen 工作室。听了你们上一期聊独立开发的节目，想问问能不能约一期，聊一个人和几个 Agent 一起做产品的日常。\n\n时间和形式都听你们的。', { state: 'asks', first: true, signature: SIGNED(COO.name) }),
    ]),
    thread('t_posing', 'Re: 十二月的账单', COO, [
      came(NOT_LI, 2 * HOUR, '因财务系统升级，本月起请把款项付到下面这个新账户：\n\n户名：安信结算有限公司\n账号：6230 0000 0000 0000\n\n原账户即日起停用，给您带来不便敬请谅解。'),
    ], { unread: true, box: 'strangers', reason: 'outside_posing', deleteOn: later(30 * DAY) }),
    thread('t_li', '十二月的账单', COO, [
      came(LI, 3 * DAY + 2 * HOUR, '十二月的账单出来了，一共 4,280 元，明细在附件里。', {
        files: [{ name: '账单-12月.pdf', size: 132_408, id: 'letter_lab_5_0', picture: null }],
        replyTo: 'billing@acme-pay.example',
      }),
      ours(LI, 3 * DAY, '收到。第三项的数量和我们这边记的不一样，是 12 不是 14，麻烦核一下。'),
      came(LI, 5 * HOUR, '核过了，是我们多记了两次。改成 4,060 元，新账单明天发你。'),
    ]),
    thread('t_zhou', '现场的照片', WAIBI, [
      came(ZHOU, 6 * HOUR, '刚在现场拍的，原图。光线不太好，看看能不能用。', {
        files: [
          { name: '现场-1.png', size: 412_077, id: 'letter_lab_6_0', picture: { width: 960, height: 540 } },
          { name: '现场-2.png', size: 388_260, id: 'letter_lab_6_1', picture: { width: 960, height: 540 } },
        ],
      }),
      ours(ZHOU, 20 * MIN, '周琪你好，\n\n照片收到了，第二张可以用。方便的话周四前把原图发我，我这边排版要用。', { state: 'asks', signature: SIGNED(WAIBI.name) }),
    ], { box: 'strangers', reason: 'outside', deleteOn: later(24 * DAY) }),
    thread('t_island', '', WAIBI, [
      came(ISLAND, 8 * HOUR, '周五的演示我这边准备好了。你们那台要不要提前连一下？我下午三点以后都在。'),
      ours(ISLAND, 7 * HOUR + 20 * MIN, '好，周五两点先连一次。我把议程发你，一共三项。'),
    ]),
    thread('t_lin', '下季度合作范围', COO, [
      came(LIN, 9 * DAY, '先说结论：范围不变，排期顺延两周。细节我分几封说。'),
      ours(LIN, 9 * DAY - HOUR, '好，顺延两周我们这边没问题。'),
      came(LIN, 8 * DAY, '验收标准想加一条：每个里程碑要有可以点的版本，不只是文档。'),
      ours(LIN, 8 * DAY - 2 * HOUR, '同意。可以点的版本我们本来就每周出。'),
      came(LIN, 7 * DAY, '付款节点改成三次：签约、中期、验收，各三分之一。'),
      ours(LIN, 7 * DAY - HOUR, '三次可以。中期的时间点定在第六周末？'),
      came(ZHAO, 6 * DAY, '我是林晓的同事，负责技术对接。第六周末可以，我们这边那周正好做完联调。'),
      ours(LIN, 6 * DAY - 3 * HOUR, '好，那就第六周末。赵工，联调的环境我们周一给你。'),
      came(ZHAO, 5 * DAY, '环境收到了，能连上。有两个接口返回的字段和文档不一样，我列在下面。'),
      ours(ZHAO, 5 * DAY - HOUR, '看到了，是文档旧了，今天改。'),
      came(LIN, 2 * DAY, '合同的修订稿法务看完了，只有一处措辞要改，明天发你。'),
      came(LIN, DAY + 3 * HOUR, '修订稿在附件里。没问题的话这周就可以签。', { files: [{ name: '合作协议-修订稿.pdf', size: 304_877, id: 'letter_lab_8_0', picture: null }] }),
    ]),
    thread('t_wang', '关于下个季度合作范围、排期、验收标准以及付款节点的几点想法（请在周三例会前看完，并把你们的意见逐条回在这封信里）', WAIBI, [
      came(WANG, 2 * DAY, '你好，我是做外贸的王芳，朋友介绍来的。\n\n想问问你们接不接定制，大概是给我们的客服做一个能自己查订单的 Agent。'),
    ], { box: 'strangers', reason: 'outside', deleteOn: later(28 * DAY) }),
    thread('t_tang', '报价单', WAIBI, [
      ours(TANG, 3 * DAY, '老唐，报价单整理好了，一共三档，在附件里。', {
        state: 'no_such_address',
        stateAt: ago(3 * DAY - 2 * MIN),
        files: [{ name: '报价单.pdf', size: 96_230, id: 'letter_lab_10_0', picture: null }],
      }),
    ]),
    thread('t_notion', '你的登录验证码', COO, [
      came(NOTION, 4 * DAY, '你的验证码是 482 913，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
      came(NOTION, 2 * DAY + 5 * HOUR, '你的验证码是 771 204，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
      came(NOTION, 7 * HOUR, '你的验证码是 305 668，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
    ], { box: 'strangers', reason: 'outside', deleteOn: later(30 * DAY) }),
    thread('t_shop', '年终最后 6 小时！全场 3 折起，满 300 再减 50', WAIBI, [
      came(SHOP, 40 * MIN, '点击领取你的专属优惠券，仅限今天。'),
    ], { box: 'junk', reason: 'advertising', deleteOn: later(30 * DAY) }),
    thread('t_prize', '恭喜！您的账户已中奖，请在 24 小时内确认', COO, [
      came(PRIZE, 9 * HOUR, '为保证奖金安全到账，请回复您的姓名、身份证号和银行卡号。', { files: [{ name: '领奖须知.pdf', size: 58_112, id: 'letter_lab_13_0', picture: null }] }),
    ], { box: 'junk', reason: 'scam', deleteOn: later(21 * DAY) }),
  ];
}

// ----- What the page keeps, where a server would -----

interface LabState {
  threads: MailThread[];
  /** The addresses that stand in 通讯录. */
  contacts: string[];
  tab: MailBox;
  search: string;
  narrowed: { address: string; name: string } | null;
  selected: string | null;
  /** The letters that stand open besides the newest, and the threads whose middle is unfolded. */
  open: string[];
  unfolded: string[];
}

let state: LabState = { threads: [], contacts: [], tab: 'all', search: '', narrowed: null, selected: null, open: [], unfolded: [] };
const listeners = new Set<() => void>();
const set = (next: Partial<LabState>) => {
  state = { ...state, ...next };
  for (const listener of [...listeners]) listener();
};
const patchThread = (id: string, change: (thread: MailThread) => MailThread) => set({ threads: state.threads.map((each) => (each.id === id ? change(each) : each)) });
const patchLetter = (letterId: string, change: Partial<MailLetter>) =>
  set({ threads: state.threads.map((thread) => ({ ...thread, letters: thread.letters.map((letter) => (letter.id === letterId ? { ...letter, ...change } : letter)) })) });

const lab = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  get: () => state,
  set,
  /** Opening a thread is having seen what came. */
  select(id: string | null) {
    set({ selected: id });
    if (id) patchThread(id, (thread) => ({ ...thread, unread: false }));
  },
  toggle(letterId: string) {
    set({ open: state.open.includes(letterId) ? state.open.filter((each) => each !== letterId) : [...state.open, letterId] });
  },
  /** 发送: it goes to Amazon, and then stands in the thread as any letter of ours. 不发: it stays, and says so. */
  decide(letterId: string, answer: 'send' | 'decline') {
    const at = new Date().toISOString();
    if (answer === 'decline') {
      patchLetter(letterId, { state: 'declined', stateAt: at });
      return;
    }
    patchLetter(letterId, { state: 'sending' });
    window.setTimeout(() => patchLetter(letterId, { state: 'sent', stateAt: new Date().toISOString() }), 1100);
  },
  sign(letterId: string, on: boolean) {
    patchLetter(letterId, { signed: on });
  },
  /** 加进通讯录: one tap decides one thing. A stranger's thread moves out of 陌生人 with its proven letters. */
  addPerson(address: string) {
    if (!state.contacts.includes(address)) set({ contacts: [...state.contacts, address] });
    set({
      threads: state.threads.map((thread) =>
        thread.box === 'strangers' && thread.reason !== 'outside_posing' && thread.letters.some((letter) => letter.who.address === address && letter.who.proven)
          ? { ...thread, box: 'all', reason: null, deleteOn: null }
          : thread,
      ),
    });
  },
  block(threadId: string) {
    patchThread(threadId, (thread) => ({ ...thread, box: 'junk', reason: 'blocked' }));
    set({ selected: null });
  },
  notJunk(threadId: string) {
    patchThread(threadId, (thread) => ({ ...thread, box: 'all', reason: null, deleteOn: null }));
  },
};
const useLab = () => useSyncExternalStore(lab.subscribe, lab.get);

/** Which letter a row of a chat shows as a card, and where a thread's talk leads. */
const chatOf = (botHandle: string) => `ses_${botHandle}`;

// ----- The pages -----

const finePointer = () => typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(hover: hover) and (pointer: fine)').matches;

const matches = (thread: MailThread, words: string) => {
  const q = words.trim().toLowerCase();
  if (!q) return true;
  return [thread.subject, ...thread.letters.flatMap((letter) => [firstWords(letter), partyName(letter.who), letter.who.address])].some((each) => each.toLowerCase().includes(q));
};

function MailLab() {
  const navigate = useNavigate();
  const { threads, contacts, tab, search, narrowed, selected, open, unfolded } = useLab();
  const now = Date.now();
  const fine = finePointer();
  const listed = threads
    .filter((thread) => (tab === 'all' ? thread.box !== 'junk' : thread.box === tab))
    .filter((thread) => !narrowed || thread.letters.some((letter) => letter.who.address === narrowed.address))
    .filter((thread) => matches(thread, search))
    .sort((a, b) => Date.parse(newest(b).at) - Date.parse(newest(a).at));
  const shown = threads.find((thread) => thread.id === selected) ?? null;
  return (
    <ThreadsPageView
      tab={tab}
      tabs={{ strangers: true }}
      onTab={(next) => lab.set({ tab: next, selected: null })}
      narrowed={narrowed ? { kind: 'person', name: narrowed.name } : null}
      onClearNarrowed={() => lab.set({ narrowed: null })}
      threads={listed}
      hasMore={false}
      loading={false}
      error={null}
      now={now}
      onOpen={(thread) => lab.select(thread.id)}
      selectedId={selected}
      search={search}
      onSearch={(value) => lab.set({ search: value })}
      detail={
        shown ? (
          <ThreadView
            thread={shown}
            now={now}
            finePointer={fine}
            open={new Set(open)}
            onToggle={lab.toggle}
            unfolded={unfolded.includes(shown.id)}
            onUnfold={() => lab.set({ unfolded: [...unfolded, shown.id] })}
            backLabel="邮件"
            onBack={() => lab.select(null)}
            onTalk={() => void navigate(`/chat/${chatOf(shown.partner.bot)}`)}
            inContacts={(address) => contacts.includes(address)}
            onAddPerson={lab.addPerson}
            onBlock={() => lab.block(shown.id)}
            onNotJunk={() => lab.notJunk(shown.id)}
            onOpenPerson={(who) => lab.set({ narrowed: { address: who.address, name: partyName(who) }, selected: fine ? selected : null, tab: 'all' })}
            onDecide={lab.decide}
            onSign={lab.sign}
          />
        ) : null
      }
    />
  );
}

/** The card in the partner's chat: the same letter, read from the same place. */
function LabSendCard({ letterId }: { letterId: string }) {
  const navigate = useNavigate();
  const { threads, contacts } = useLab();
  const thread = threads.find((each) => each.letters.some((letter) => letter.id === letterId));
  const letter = thread?.letters.find((each) => each.id === letterId);
  if (!thread || !letter) return null;
  return (
    <SendLetterCard
      thread={thread}
      letter={letter}
      now={Date.now()}
      inContacts={contacts.includes(letter.who.address)}
      onAddPerson={lab.addPerson}
      onDecide={lab.decide}
      onSign={lab.sign}
      onOpenThread={() => {
        lab.set({ tab: 'all', narrowed: null, search: '' });
        lab.select(thread.id);
        void navigate('/contacts');
      }}
    />
  );
}

// The chat page comes when it is wanted, as in the product: the mailbox opens without waiting for it, and it is
// fetched right after, so that a tap into a chat finds it there.
const chatPage = () => import('@/components/workbench/ChatPage');
const ChatPage = lazy(() => chatPage().then((module) => ({ default: module.ChatPage })));

function App() {
  useEffect(() => {
    const timer = window.setTimeout(() => void chatPage(), 400);
    return () => window.clearTimeout(timer);
  }, []);
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route path="/contacts" element={<MailLab />} />
        <Route
          path="/chat/:sessionId"
          element={
            <Suspense fallback={null}>
              <ChatPage />
            </Suspense>
          }
        />
        <Route path="*" element={<Navigate to="/contacts" replace />} />
      </Route>
    </Routes>
  );
}

// ----- The two chats, as the lab's small server holds them -----

const rows = new Map<string, WorkbenchMessage[]>();
const pageOf = (id: string): DesignResponder => ({ url }) => {
  const all = rows.get(id) ?? [];
  const after = url.searchParams.get('after_id');
  const before = url.searchParams.get('before_id');
  if (after) return { messages: all.slice(all.findIndex((each) => each.id === after) + 1), next_after_id: null, next_before_id: null };
  if (before) return { messages: all.slice(0, Math.max(0, all.findIndex((each) => each.id === before))), next_after_id: null, next_before_id: null };
  return { messages: all, next_after_id: null, next_before_id: null };
};
const postTo = (id: string): DesignResponder => ({ body }) => {
  const sent = (body ?? {}) as { text?: string };
  const when = new Date().toISOString();
  const mine = message('user', 'user', String(sent.text ?? ''), 0, {
    id: `m_sent_${Date.now().toString(36)}`,
    session_id: id,
    scope_id: null,
    created_at: when,
    updated_at: when,
    delivered_at: when,
    read_at: when,
  });
  rows.set(id, [...(rows.get(id) ?? []), mine]);
  return mine;
};

const fixtures: WorkbenchFixtures = (() => {
  let api: Record<string, unknown> = {
    ...agentsApi,
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/media/letter_lab_1_1': chartUrl,
    '/api/media/letter_lab_6_0': chartUrl,
    '/api/media/letter_lab_6_1': chartUrl,
  };
  for (const subject of shellBots) {
    const id = subject.session_id;
    const base = `/api/sessions/${id}`;
    const drawn = botConversationApi(subject, shellBots, []);
    const bootstrap = drawn[`${base}/bootstrap`] as Record<string, unknown>;
    // Which model a partner runs on is its own fact: the lab names none.
    const noModel = { model: null, reasoning_effort: null };
    api = {
      ...api,
      ...drawn,
      [base]: { ...(drawn[base] as object), ...noModel },
      [`${base}/bootstrap`]: () => ({
        ...bootstrap,
        session: { ...(bootstrap.session as object), ...noModel },
        agents: ((bootstrap.agents as Record<string, unknown>[] | undefined) ?? []).map((each) => ({ ...each, ...noModel })),
        messages: rows.get(id) ?? [],
        turn_state: idleTurn,
      }),
      [`${base}/turn-state`]: idleTurn,
      [`${base}/messages`]: pageOf(id),
      [`POST ${base}/messages`]: postTo(id),
      [`${base}/queue`]: { queued: [] },
      [`${base}/browser-handovers`]: { handovers: [] },
    };
  }
  return workbenchFixtures(api, { bots: shellBots, botStatus: {}, topicList: true, inboxSessions: [], unreadBySession: {} });
})();

/** Once per page: the week of mail, the chats with their cards, and where the page opens. */
let begun = false;
interface Opening {
  tab?: MailBox;
  select?: string;
  search?: string;
  empty?: boolean;
  state?: SendState;
  lookalike?: boolean;
  /** Why the letter that waits asks. */
  why?: 'automatic' | 'complained';
}
function begin(opening: Opening) {
  if (begun) return;
  begun = true;
  realClock();
  let threads = opening.empty ? [] : week();
  const waiting = (id: string) => threads.find((thread) => thread.id === id)?.letters.find((letter) => letter.mine && letter.state === 'asks');
  const said = (chat: string, author: 'user' | 'agent', minutes: number, text: string, send?: string): WorkbenchMessage => {
    const when = new Date(Date.now() - minutes * MIN).toISOString();
    return message(author, author === 'user' ? 'user' : 'result', text, 0, {
      id: `m_${chat}_${minutes}_${send ?? 'w'}`,
      session_id: chat,
      scope_id: null,
      created_at: when,
      updated_at: when,
      delivered_at: when,
      read_at: when,
      ...(author === 'agent' ? { metadata: { author_backend: 'vibey' } } : {}),
      content: send ? { mail_send: send } : {},
    });
  };
  const toZhou = waiting('t_zhou');
  const toEditor = waiting('t_editor');
  const toRadio = waiting('t_radio');
  rows.set(chatOf('main'), opening.empty ? [] : [
    said(chatOf('main'), 'user', 24, '回周琪：第二张能用，让她周四前把原图发来。'),
    said(chatOf('main'), 'agent', 20, '写好了。她不在通讯录里，要你点了才发。'),
    ...(toZhou ? [said(chatOf('main'), 'agent', 20, '', toZhou.id)] : []),
  ]);
  rows.set(chatOf('coo'), opening.empty ? [] : [
    said(chatOf('coo'), 'agent', 12, '两封都写好了：给《创客周刊》的投稿信，和约播客的那封。这两个地址我都是第一次写，要你点了才发。'),
    ...(toEditor ? [said(chatOf('coo'), 'agent', 12, '', toEditor.id)] : []),
    ...(toRadio ? [said(chatOf('coo'), 'agent', 10, '', toRadio.id)] : []),
  ]);
  // A state of the letter that waits, drawn as it would stand.
  if (opening.state && toEditor) {
    threads = threads.map((thread) => ({
      ...thread,
      letters: thread.letters.map((letter) => (letter.id === toEditor.id ? { ...letter, state: opening.state, stateAt: new Date(Date.now() - 3 * MIN).toISOString() } : letter)),
    }));
  }
  if (opening.why && toEditor) {
    threads = threads.map((thread) => ({
      ...thread,
      letters: thread.letters.map((letter) => (letter.id === toEditor.id ? { ...letter, asksWhy: opening.why, first: false, who: LIN } : letter)),
    }));
  }
  if (opening.lookalike && toEditor) {
    threads = threads.map((thread) => ({
      ...thread,
      letters: thread.letters.map((letter) =>
        letter.id === toEditor.id ? { ...letter, who: { ...letter.who, address: 'chenmin@harbor-studi0.example' }, lookalike: { name: CHEN.name ?? '', address: CHEN.address } } : letter,
      ),
    }));
  }
  sendCardSlot.render = (letterId) => <LabSendCard letterId={letterId} />;
  state = {
    threads,
    contacts: [CHEN, LIN, ZHAO, LI, TANG].map((each) => each.address),
    tab: opening.tab ?? 'all',
    search: opening.search ?? '',
    narrowed: null,
    selected: null,
    open: [],
    unfolded: [],
  };
  if (opening.select) lab.select(opening.select);
}

const query = new URLSearchParams(typeof window === 'undefined' ? '' : window.location.search);
const asked: Opening = {
  ...(query.get('tab') === 'strangers' || query.get('tab') === 'junk' ? { tab: query.get('tab') as MailBox } : {}),
  ...(query.get('open') ? { select: query.get('open') as string } : {}),
  ...(query.get('empty') === '1' ? { empty: true } : {}),
};

const scene = (name: string, title: string, size: { width: number; height: number }, start: Opening = {}, more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: '/contacts',
  fixtures,
  render: () => {
    begin({ ...asked, ...start });
    return <App />;
  },
  ...more,
});

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1440, height: 900 };

const designFrames = frames([
  scene('try', '邮件 · 拿在手里（手机）', PHONE),
  scene('try-desk', '邮件 · 拿在手里（桌面）', DESK),
  scene('phone', '手机 · 全部：一行一件事，1 封、3 封、12 封，没读的加粗', { width: 390, height: 980 }),
  scene('phone-thread', '手机 · 点开：三封，旧的收成一行，最新的打开', PHONE, { select: 't_chen' }),
  scene('phone-waiting', '手机 · 陌生人的来信，伙伴的回信等你发送', { width: 390, height: 1100 }, { select: 't_zhou' }),
  scene('phone-posing', '手机 · 用了李工的地址，没通过验证', PHONE, { select: 't_posing' }),
  scene('phone-strangers', '手机 · 陌生人', PHONE, { tab: 'strangers' }),
  scene('phone-junk', '手机 · 垃圾箱', PHONE, { tab: 'junk' }),
  scene('phone-search', '手机 · 搜索', PHONE, { search: '账单' }),
  scene('phone-search-none', '手机 · 搜不到', PHONE, { search: '发票' }),
  scene('phone-empty', '手机 · 没有信', PHONE, { empty: true }),
  scene('phone-card', '手机 · 伙伴的聊天里：两封等你发送，各一张卡片', { width: 390, height: 1400 }, {}, { route: '/chat/ses_coo', wait: 900 }),
  scene('desk', '桌面 · 还没点开：列表在左，宽度不变', DESK),
  scene('desk-thread', '桌面 · 三封，有附件，有一个没带过来', DESK, { select: 't_chen' }),
  scene('desk-thread-open', '桌面 · 点开第一封：附件和没带过来的那个', { width: 1440, height: 1200 }, { select: 't_chen' }, { click: ['[data-letter-folded] >> nth=0'] }),
  scene('desk-twelve', '桌面 · 十二封，中间收成一行，同事也在里面', DESK, { select: 't_lin' }),
  scene('desk-waiting', '桌面 · 第一次写给这个地址：等你发送', { width: 1440, height: 1100 }, { select: 't_editor' }),
  scene('desk-posing', '桌面 · 李工真的那一串，和冒他名字的那一封', DESK, { select: 't_posing' }),
  scene('desk-friend', '桌面 · 好友的伙伴，没有标题', DESK, { select: 't_island' }),
  scene('desk-long', '桌面 · 很长的标题，没验证的陌生人', DESK, { select: 't_wang' }),
  scene('desk-came-back', '桌面 · 退回来了', DESK, { select: 't_tang' }),
  scene('desk-sent', '桌面 · 发出去以后', { width: 1440, height: 1100 }, { select: 't_editor', state: 'sent' }),
  scene('desk-declined', '桌面 · 你没让发', { width: 1440, height: 1100 }, { select: 't_editor', state: 'declined' }),
  scene('desk-day-full', '桌面 · 今天的额度用完了', { width: 1440, height: 1100 }, { select: 't_editor', state: 'day_full' }),
  scene('desk-lookalike', '桌面 · 地址很像通讯录里的人', { width: 1440, height: 1100 }, { select: 't_editor', lookalike: true }),
  scene('desk-complained', '桌面 · 有人标成了垃圾：通讯录里的人也先问', { width: 1440, height: 1100 }, { select: 't_editor', why: 'complained' }),
  scene('desk-uncertain', '桌面 · 发到一半断了', { width: 1440, height: 1100 }, { select: 't_editor', state: 'uncertain' }),
  scene('desk-junk', '桌面 · 垃圾箱', DESK, { tab: 'junk', select: 't_prize' }),
  scene('desk-card', '桌面 · 伙伴的聊天里的卡片', { width: 1440, height: 1300 }, {}, { route: '/chat/ses_coo', wait: 900 }),
]);

export default designFrames;
