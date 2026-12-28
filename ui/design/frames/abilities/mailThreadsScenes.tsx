// Scenes for `mail-threads.design.tsx`: mail as a mailbox, on a made-up week. One row is one matter: threads of
// one, three and twelve letters, an unread one, a friend's partner, strangers, a letter that uses a known name
// without proof (above that person's real thread), one of ours that came back, junk.
// Every name, address and sentence here is made up.
import { ThreadsPageView, type ThreadsPageViewProps } from '@/components/workbench/contacts/threads/ThreadsPageView';
import { ThreadView } from '@/components/workbench/contacts/threads/ThreadView';
import {
  firstWords,
  threadPeople,
  type MailBox,
  type MailLetter,
  type MailParty,
  type MailThread,
  type MailThreadRow,
} from '@/components/workbench/contacts/threads/threadsModel';
import type { BotAvatar } from '@/lib/bots';

import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();
const ahead = (ms: number) => new Date(DESIGN_NOW + ms).toISOString();

const WAIBI = { bot: 'main', name: '歪比', avatar: { kind: 'mascot' } as BotAvatar, address: 'waibi@lumen.avibe.example' };
const COO = { bot: 'coo', name: '运营', avatar: { kind: 'emoji', emoji: '📣', hue: 24 } as BotAvatar, address: 'coo@lumen.avibe.example' };

const CHEN: MailParty = { kind: 'person', id: 'p_chen', name: '陈敏', address: 'chenmin@harbor-studio.example', proven: true };
const LIN: MailParty = { kind: 'person', id: 'p_lin', name: '林晓', address: 'linxiao@northwind.example', proven: true };
const ZHAO: MailParty = { kind: 'person', id: 'p_zhao', name: '赵工', address: 'zhao@northwind.example', proven: true };
const LI: MailParty = { kind: 'person', id: 'p_li', name: '李工', address: 'li@acme-pay.example', proven: true };
const NOT_LI: MailParty = { kind: 'address', name: null, address: 'li@acme-pay.example', proven: false, known: '李工' };
const ISLAND: MailParty = { kind: 'friend', id: 'f_mia', name: '小岛', address: 'island@mia-studio', avatar: { kind: 'emoji', emoji: '🏝️', hue: 190 }, proven: true };
const ZHOU: MailParty = { kind: 'address', name: '周琪', address: 'zhouqi@night-studio.example', proven: true };
const WANG: MailParty = { kind: 'address', name: '王芳', address: 'wangfang@riverside-trade.example', proven: false };
const NOTION: MailParty = { kind: 'address', name: 'Notion', address: 'no-reply@mail.notion.example', proven: true };
const TANG: MailParty = { kind: 'person', id: 'p_tang', name: '老唐', address: 'tang@old-partner.example', proven: true };
const SHOP: MailParty = { kind: 'address', name: '悦购商城', address: 'promo@yuegou-deals.example', proven: true };
const PRIZE: MailParty = { kind: 'address', name: null, address: 'winner-notice@lucky-draw.example', proven: false };

/** The picture a frame's fixtures answer with (`mail-threads.design.tsx`). */
export const PICTURE_ID = 'letter_00000000000000000000000021_0';

let count = 0;
const letter = (mine: boolean, who: MailParty, age: number, text: string, extra: Partial<MailLetter> = {}): MailLetter => ({
  id: `ltr_${(count += 1)}`,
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

const THREADS: MailThread[] = [
  thread('t_chen', '展位平面图，终稿', WAIBI, [
    came(CHEN, 26 * HOUR, '平面图定稿了，文件有点大，分两封发。\n\n入口从右边挪到了左边，水电的位置没动。你看一下尺寸对不对。', {
      files: [{ name: '展位平面图-终稿.pdf', size: 2_204_113, id: 'letter_00000000000000000000000011_0', picture: null }],
      left: [{ name: '展会录像说明.mp4', size: 27_262_976 }],
    }),
    ours(CHEN, 25 * HOUR, '收到，尺寸我对过了，没问题。\n\n入口挪到左边这点我记下了，搭建的师傅周四到。\n\n歪比，Lumen 工作室的 AI 伙伴'),
    came(CHEN, 35 * MIN, '好的。另外搭建时间能不能提前到周四上午？下午场地要给别的展商用。'),
  ], { unread: true }),
  thread('t_zhou', '现场的照片', WAIBI, [
    came(ZHOU, 50 * MIN, '刚在现场拍的。光线不太好，看看能不能用。', {
      files: [{ name: '现场.jpg', size: 412_077, id: PICTURE_ID, picture: { width: 768, height: 512 } }],
    }),
  ], { unread: true, box: 'strangers', reason: 'outside', deleteOn: ahead(24 * DAY) }),
  thread('t_posing', 'Re: 十二月的账单', COO, [
    came(NOT_LI, 2 * HOUR, '因财务系统升级，本月起请把款项付到下面这个新账户：\n\n户名：安信结算有限公司\n账号：6230 0000 0000 0000\n\n原账户即日起停用，给您带来不便敬请谅解。'),
  ], { unread: true, box: 'strangers', reason: 'outside_posing', deleteOn: ahead(30 * DAY) }),
  thread('t_li', '十二月的账单', COO, [
    came(LI, 3 * DAY + 2 * HOUR, '十二月的账单出来了，一共 4,280 元，明细在附件里。', {
      files: [{ name: '账单-12月.pdf', size: 132_408, id: 'letter_00000000000000000000000012_0', picture: null }],
      replyTo: 'billing@acme-pay.example',
    }),
    ours(LI, 3 * DAY, '收到。第三项的数量和我们这边记的不一样，是 12 不是 14，麻烦核一下。'),
    came(LI, 5 * HOUR, '核过了，是我们多记了两次。改成 4,060 元，新账单明天发你。'),
  ]),
  thread('t_notion', '你的登录验证码', COO, [
    came(NOTION, 4 * DAY, '你的验证码是 482 913，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
    came(NOTION, 2 * DAY + 5 * HOUR, '你的验证码是 771 204，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
    came(NOTION, 7 * HOUR, '你的验证码是 305 668，10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。'),
  ], { box: 'strangers', reason: 'outside', deleteOn: ahead(30 * DAY) }),
  thread('t_island', '', WAIBI, [
    came(ISLAND, 8 * HOUR, '周五的演示我这边准备好了。你们那台要不要提前连一下？我下午三点以后都在。'),
    ours(ISLAND, 7 * HOUR + 20 * MIN, '好，周五两点先连一次。我把议程发你，一共三项。', { delivery: 'taken' }),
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
    came(LIN, DAY + 3 * HOUR, '修订稿在附件里。没问题的话这周就可以签。', {
      files: [{ name: '合作协议-修订稿.pdf', size: 304_877, id: 'letter_00000000000000000000000013_0', picture: null }],
    }),
  ]),
  thread('t_wang', '关于下个季度合作范围、排期、验收标准以及付款节点的几点想法（请在周三例会前看完，并把你们的意见逐条回在这封信里）', WAIBI, [
    came(WANG, 2 * DAY, '你好，我是做外贸的王芳，朋友介绍来的。\n\n想问问你们接不接定制，大概是给我们的客服做一个能自己查订单的 Agent。', { cut: true }),
  ], { box: 'strangers', reason: 'outside', deleteOn: ahead(28 * DAY) }),
  thread('t_tang', '报价单', WAIBI, [
    ours(TANG, 3 * DAY, '老唐，报价单整理好了，一共三档，在附件里。', {
      state: 'no_such_address',
      stateAt: ago(3 * DAY - 2 * MIN),
      files: [{ name: '报价单.pdf', size: 96_230, id: 'letter_00000000000000000000000014_0', picture: null }],
    }),
  ]),
  thread('t_shop', '年终最后 6 小时！全场 3 折起，满 300 再减 50', WAIBI, [
    came(SHOP, 40 * MIN, '点击领取你的专属优惠券，仅限今天。'),
  ], { box: 'junk', reason: 'advertising', deleteOn: ahead(30 * DAY) }),
  thread('t_prize', '恭喜！您的账户已中奖，请在 24 小时内确认', COO, [
    came(PRIZE, 9 * HOUR, '为保证奖金安全到账，请回复您的姓名、身份证号和银行卡号。', {
      files: [{ name: '领奖须知.pdf', size: 58_112, id: 'letter_00000000000000000000000015_0', picture: null }],
    }),
  ], { box: 'junk', reason: 'scam', deleteOn: ahead(21 * DAY) }),
];

/** A thread as the list is told of it. */
const rowOf = (each: MailThread): MailThreadRow => {
  const { letters } = each;
  const last = letters[letters.length - 1];
  return {
    id: each.id,
    subject: each.subject,
    partner: each.partner,
    unread: each.unread,
    box: each.box,
    reason: each.reason,
    deleteOn: each.deleteOn,
    people: threadPeople(each),
    count: letters.length,
    files: letters.some((one) => one.files.length > 0 || (one.left?.length ?? 0) > 0),
    newest: { id: last.id, at: last.at, mine: last.mine, text: firstWords(last).slice(0, 300), state: last.state, delivery: last.delivery },
    asks: letters.find((one) => one.mine && one.state === 'asks')?.id ?? null,
  };
};
const newestFirst = (rows: MailThreadRow[]) => [...rows].sort((a, b) => Date.parse(b.newest.at) - Date.parse(a.newest.at));

export type ThreadsCase = 'all' | 'strangers' | 'junk' | 'search' | 'search-none' | 'person' | 'empty' | 'more' | 'loading' | 'failed';

export interface ThreadsScene {
  which?: ThreadsCase;
  /** The thread that stands open. */
  open?: string | null;
  /** Its letters that stand open besides the newest: by their place, oldest first. */
  letters?: readonly number[];
  /** The folded middle of a long thread is shown. */
  unfolded?: boolean;
}

const noop = () => undefined;

function listOf(which: ThreadsCase): MailThreadRow[] {
  const box: MailBox = which === 'strangers' || which === 'junk' ? which : 'all';
  const rows = newestFirst(THREADS.filter((each) => (box === 'all' ? each.box !== 'junk' : each.box === box)).map(rowOf));
  if (which === 'search') return rows.filter((each) => each.subject.includes('账单'));
  if (which === 'person') return rows.filter((each) => each.people.some((who) => who.address === LIN.address));
  if (which === 'search-none' || which === 'empty' || which === 'loading' || which === 'failed') return [];
  return rows;
}

function propsOf({ which = 'all', open = null, letters = [], unfolded = false }: ThreadsScene, phone: boolean): ThreadsPageViewProps {
  const opened = THREADS.find((each) => each.id === open) ?? null;
  return {
    tab: which === 'strangers' || which === 'junk' ? which : 'all',
    tabs: { strangers: true },
    onTab: noop,
    narrowed: which === 'person' ? { kind: 'person', name: '林晓' } : null,
    onClearNarrowed: noop,
    threads: listOf(which),
    hasMore: which === 'more',
    onMore: noop,
    loading: which === 'loading',
    error: which === 'failed' ? '暂时读不到邮件，稍后再试。' : null,
    onRetry: noop,
    now: DESIGN_NOW,
    onOpen: noop,
    selectedId: opened?.id ?? null,
    search: which === 'search' ? '账单' : which === 'search-none' ? '发票' : '',
    onSearch: noop,
    detail: opened ? (
      <ThreadView
        thread={opened}
        now={DESIGN_NOW}
        finePointer={!phone}
        open={new Set(letters.map((place) => opened.letters[place]?.id ?? ''))}
        onToggle={noop}
        unfolded={unfolded}
        onUnfold={noop}
        backLabel="邮件"
        onBack={phone ? noop : undefined}
        onTalk={noop}
        onAddPerson={noop}
        onBlock={noop}
        onNotJunk={noop}
        onOpenPerson={noop}
      />
    ) : null,
  };
}

/** Mail on a phone: the list, or the thread that was opened from it. */
export function ThreadsPhoneScene(scene: ThreadsScene) {
  return <ThreadsPageView {...propsOf(scene, true)} />;
}

/** Mail in the window: the list on the left at one width, and the open thread on the right. */
export function ThreadsDeskScene(scene: ThreadsScene) {
  return <DesktopScreen page={<ThreadsPageView {...propsOf(scene, false)} />} />;
}
