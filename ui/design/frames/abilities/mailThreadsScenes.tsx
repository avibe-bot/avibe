// Scenes for `mail-threads.design.tsx`: mail as a mailbox, on a made-up week. One row is one matter: threads of
// one, three and twelve letters, an unread one, a friend's partner, strangers, a letter that uses a known name
// without proof (above that person's real thread), letters of ours that wait for his Send, one that came back, junk.
// Every name, address and sentence here is made up.
import { useTranslation } from 'react-i18next';

import { MailProposalCardFrame, MailProposalSettledLine } from '@/components/workbench/letters/MailProposalInChat';
import { BlockLetterDialogView, type BlockLetterDialogViewProps } from '@/components/workbench/contacts/threads/BlockLetterDialog';
import { ThreadsPageView, type ThreadsPageViewProps } from '@/components/workbench/contacts/threads/ThreadsPageView';
import { SendLetterCard, ThreadView } from '@/components/workbench/contacts/threads/ThreadView';
import {
  firstWords,
  threadPeople,
  type MailBox,
  type MailLetter,
  type MailParty,
  type MailThread,
  type MailThreadRow,
  type SendState,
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
const EDITOR: MailParty = { kind: 'address', name: null, address: 'editor@makers-weekly.example', proven: true };
const RADIO: MailParty = { kind: 'address', name: null, address: 'hello@slowtalk-fm.example', proven: true };
const TANG: MailParty = { kind: 'person', id: 'p_tang', name: '老唐', address: 'tang@old-partner.example', proven: true };
const SHU: MailParty = { kind: 'stranger', name: '阿树', address: 'shu@tree-lab', proven: true };
const BO: MailParty = { kind: 'stranger', name: '阿博', address: 'bo@river-studio', proven: true };
const SUN: MailParty = { kind: 'person', id: 'p_sun', name: '孙姐', address: 'sun@old-mill.example', proven: false };
const NOBODY: MailParty = { kind: 'address', name: null, address: 'unknown@unknown.invalid', proven: false, nobody: true };
const BLOCKED: MailParty = { kind: 'address', name: '快讯周报', address: 'news@fast-weekly.example', proven: true };
const HANG: MailParty = { kind: 'stranger', name: '周航', address: 'hang@zhou-home', proven: true };
const SHOP: MailParty = { kind: 'address', name: '悦购商城', address: 'promo@yuegou-deals.example', proven: true };
const PRIZE: MailParty = { kind: 'address', name: null, address: 'winner-notice@lucky-draw.example', proven: false };

/** The addresses that stand in Contacts. */
const CONTACTS = [CHEN, LIN, ZHAO, LI, TANG].map((each) => each.address);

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

const TO_EDITOR = [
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
].join('\n');

const ISLAND_MARKDOWN = [
  '周五的演示我这边准备好了，清单如下：',
  '',
  '1. 本地运行与手机端同步',
  '5. **邮件**里的列表、表格和代码',
  '',
  '| 项目 | 负责人 | 预计耗时 | 状态 |',
  '| --- | --- | --- | --- |',
  '| 环境检查 | 小岛 | 5 分钟 | 已就绪 |',
  '| 联合演示 | 歪比与小岛 | 15 分钟 | 待周五下午两点联调 |',
  '',
  '文档入口见 [avibe.bot](https://docs.mia-studio.example/friday-demo)，官网还是 [avibe.bot](https://avibe.bot)，本地稿见 [草稿](/Users/me/plan.md)。',
  '',
  '![演示页面预览](https://cdn.mia-studio.example/friday-preview.png)',
].join('\n');

const THREADS: MailThread[] = [
  thread('t_radio', '想约一期播客', COO, [
    ours(RADIO, 10 * MIN, '你好，\n\n我们是 Lumen 工作室。听了你们上一期聊独立开发的节目，想问问能不能约一期，聊一个人和几个 Agent 一起做产品的日常。\n\n时间和形式都听你们的。', {
      state: 'asks',
      first: true,
    }),
  ]),
  thread('t_editor', '想给贵刊投一篇稿：一个人的 Agent 团队', COO, [
    ours(EDITOR, 12 * MIN, TO_EDITOR, { state: 'asks', first: true }),
  ]),
  thread('t_chen', '展位平面图，终稿', WAIBI, [
    came(CHEN, 26 * HOUR, '平面图定稿了，文件有点大，分两封发。\n\n入口从右边挪到了左边，水电的位置没动。你看一下尺寸对不对。', {
      files: [{ name: '展位平面图-终稿.pdf', size: 2_204_113, id: 'letter_00000000000000000000000011_0', picture: null }],
      // Too large for the letter: it waits until he asks for it.
      later: [{ n: 0, name: '现场照片.jpg', size: 6_291_456, state: 'waits' }],
      laterUntil: ahead(5 * DAY),
      left: [{ name: '展会录像说明.mp4', size: 27_262_976 }],
    }),
    ours(CHEN, 25 * HOUR, '收到，尺寸我对过了，没问题。\n\n入口挪到左边这点我记下了，搭建的师傅周四到。'),
    came(CHEN, 35 * MIN, '好的。另外搭建时间能不能提前到周四上午？下午场地要给别的展商用。'),
  ], { unread: true }),
  thread('t_zhou', '现场的照片', WAIBI, [
    came(ZHOU, 6 * HOUR, '刚在现场拍的。光线不太好，看看能不能用。', {
      files: [{ name: '现场.jpg', size: 412_077, id: PICTURE_ID, picture: { width: 768, height: 512 } }],
    }),
    ours(ZHOU, 20 * MIN, '周琪你好，\n\n照片收到了，可以用。方便的话周四前把原图发我，我这边排版要用。', { state: 'asks' }),
  ], { box: 'strangers', reason: 'outside', deleteOn: ahead(24 * DAY) }),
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
  thread('t_shu', '', WAIBI, [
    came(SHU, 5 * HOUR, '你好，我是做语音输入法的。看到你们的更新说明，想问问延迟是怎么测的。'),
  ], { box: 'strangers', reason: 'avibe', deleteOn: ahead(30 * DAY) }),
  thread('t_hang', '', WAIBI, [
    came(HANG, 2 * DAY + HOUR, '我换了一台电脑，之前的信还在吗？'),
  ], { box: 'strangers', reason: 'new_key', deleteOn: ahead(28 * DAY) }),
  thread('t_bo', '', WAIBI, [
    ours(BO, 3 * DAY, '你好，看到你们做的河道监测，想问问数据能不能共享一份。', { delivery: 'taken' }),
    came(BO, 2 * DAY + 4 * HOUR, '可以，上个月的我整理一下发你。'),
  ]),
  thread('t_sun', '下周的排班', COO, [
    came(SUN, 4 * HOUR, '下周三我不在，排班往后挪一天可以吗？'),
  ], { box: 'strangers', reason: 'outside_waits', deleteOn: ahead(30 * DAY) }),
  thread('t_nobody', '', COO, [
    came(NOBODY, 3 * DAY + 5 * HOUR, '请查收。'),
  ], { box: 'strangers', reason: 'outside', addable: false, deleteOn: ahead(27 * DAY) }),
  thread('t_island', '', WAIBI, [
    ours(ISLAND, 9 * HOUR, '周五两点先连一次。议程我列了三项，你看一下有没有漏。', { delivery: 'taken' }),
    came(ISLAND, 8 * HOUR, ISLAND_MARKDOWN),
  ]),
  thread('t_deep_quote', '', WAIBI, [
    came(
      ISLAND,
      7 * HOUR,
      `下面是 24 层连续引用，测试窄屏下文字依然留在纸面内：\n\n${'> '.repeat(24)}第 24 层引用里的完整条款与日期（2026 年 12 月 30 日），不会滚出手机屏幕右侧。`,
    ),
  ]),
  thread('t_formatted_thread', '发布清单与校验命令', COO, [
    came(LIN, 3 * HOUR, '发版前麻烦把校验步骤和环境状态整理成一封发我。'),
    ours(LIN, 2 * HOUR, '1. 先核对变更记录与校验和\n2. 确认回滚脚本可独立执行\n| 环境 | 版本 | 状态 |\n| --- | --- | --- |\n| 预发 | v4.2.0-rc3 | 通过 |\n| 生产 | v4.2.0 | 待发布 |\n详见 [发布说明](https://status.harbor.example/release/v4.2.0)。\n```sh\ncurl -fsSL https://status.harbor.example/artifacts/v4.2.0/checksums-sha256.txt | shasum -a 256 --check\n```', {
      state: 'sent',
      stateAt: ago(2 * HOUR - MIN),
      html:
        '<ol><li value="1">先核对变更记录与校验和</li><li value="2">确认回滚脚本可独立执行</li></ol>'
        + '<table><thead><tr><th>环境</th><th>版本</th><th>状态</th></tr></thead>'
        + '<tbody><tr><td>预发</td><td>v4.2.0-rc3</td><td>通过</td></tr><tr><td>生产</td><td>v4.2.0</td><td>待发布</td></tr></tbody></table>'
        + '<p>详见 <a href="https://status.harbor.example/release/v4.2.0">发布说明</a> (https://status.harbor.example/release/v4.2.0)。</p>'
        + '<p><code>sh</code></p>'
        + '<pre><code>curl -fsSL https://status.harbor.example/artifacts/v4.2.0/checksums-sha256.txt | shasum -a 256 --check\n</code></pre>',
    }),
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
  thread('t_blocked', '本周快讯：十条你不能错过的消息', WAIBI, [
    came(BLOCKED, 3 * HOUR, '本周要点如下，点击查看全文。'),
  ], { box: 'junk', reason: 'blocked', deleteOn: ahead(30 * DAY) }),
  thread('t_prize', '恭喜！您的账户已中奖，请在 24 小时内确认', COO, [
    came(PRIZE, 9 * HOUR, '为保证奖金安全到账，请回复您的姓名、身份证号和银行卡号。', {
      files: [{ name: '领奖须知.pdf', size: 58_112, id: 'letter_00000000000000000000000015_0', picture: null }],
    }),
  ], { box: 'junk', reason: 'scam', deleteOn: ahead(21 * DAY) }),
];

const GB = 1024 ** 3;
const MB = 1024 ** 2;
const QA: MailParty = { kind: 'stranger', name: '小七', address: 'qa@harbor', proven: true };
const DEMO = { name: '周五演示.mov', size: 1.4 * GB, id: null, picture: null };
const POSTER = { name: '海报源文件.psd', size: 380 * MB, id: null, picture: null };
const NOTES = { name: '说明.pdf', size: 240 * 1024, id: null, picture: null };
const LARGE_TEXT = '周五演示要用的东西都在这里：录像、海报的源文件，还有一页说明。\n\n海报要改字的话，直接改源文件就行。';
/** Our letter with three files, and how far they are. */
const going = (up: Partial<NonNullable<MailLetter['up']>>) =>
  thread('t_files', '', WAIBI, [
    ours(ISLAND, 14 * MIN, LARGE_TEXT, { files: [DEMO, POSTER, NOTES], delivery: 'waiting', up: { gone: 0.4 * 1.78 * GB, size: 1.78 * GB, why: null, ...up } }),
  ]);
/** A letter that came, with files too large to lie in it. */
const coming = (who: MailParty, text: string, later: NonNullable<MailLetter['later']>, extra: Partial<MailThread> = {}, more: Partial<MailLetter> = {}) =>
  thread('t_files', '', WAIBI, [came(who, 50 * MIN, text, { later, laterUntil: ahead(5 * DAY + HOUR), ...more })], extra);
const LONG_NAME = '2026年第四季度产品发布会_现场多机位录像_最终剪辑版_v12_带字幕.mov';
const DISK = { why: 'no_such_file', name: DEMO.name, until: ahead(6 * DAY) } as const;
/** Files of a letter between two Avibes, on their way. */
const FILES = {
  goes: [going({})],
  disk: [going(DISK)],
  long: [
    thread('t_files', '', WAIBI, [
      ours(QA, 14 * MIN, LARGE_TEXT, {
        files: [{ ...DEMO, name: LONG_NAME }, NOTES], delivery: 'waiting', up: { gone: 0.4 * 1.4 * GB, size: 1.4 * GB, why: 'no_such_file', name: LONG_NAME, until: ahead(6 * DAY) },
      }),
    ]),
  ],
  rests: [going({ why: 'passes', until: ahead(6 * DAY) })],
  changed: [going({ why: 'file_changed', name: POSTER.name, ended: true })],
  card: [
    thread('t_files', '', WAIBI, [ours(QA, 6 * MIN, '你好，这是我们周五演示的录像，和一页说明。想请你看看第三分钟那一段。', { files: [DEMO, NOTES], state: 'asks', first: true })]),
  ],
  comes: [
    coming(ISLAND, '素材分三个文件，录像最大。先看说明就够了，别的不急。', [
      { n: 1, name: '现场录像.mov', size: 1.1 * GB, state: 'coming', here: 0.62 * 1.1 * GB },
      { n: 2, name: '分轨录音.zip', size: 640 * MB, state: 'waits' },
    ], {}, { files: [{ name: '说明.pdf', size: 180 * 1024, id: 'letter_00000000000000000000000021_1', picture: null }] }),
  ],
  stopped: [
    coming(ISLAND, '素材分两个文件，录像最大。', [
      { n: 0, name: '现场录像.mov', size: 1.1 * GB, state: 'coming', here: 0.625 * 1.1 * GB, rests: true },
      { n: 1, name: '分轨录音.zip', size: 640 * MB, state: 'waits' },
    ]),
  ],
  cannot: [
    coming(QA, '录像、录音和一个小工具，都给你。', [
      { n: 0, name: '现场录像.mov', size: 1.1 * GB, state: 'no_room', need: 320 * MB },
      { n: 1, name: '分轨录音.zip', size: 640 * MB, state: 'again' },
      { n: 2, name: '转码工具.exe', size: 48 * MB, state: 'program' },
    ], { box: 'strangers', reason: 'avibe', deleteOn: ahead(30 * DAY) }),
  ],
  list: [
    { ...going({}), id: 't_files' },
    { ...thread('t_files_disk', '', COO, [ours(QA, 31 * MIN, '录像和说明都在这里，你先看第三分钟。', { files: [DEMO], delivery: 'waiting', up: { gone: 0.62 * GB, size: 1.4 * GB, ...DISK } })]) },
    { ...thread('t_files_changed', '', WAIBI, [ours(BO, 52 * MIN, '上个月的数据整理好了，见附件。', { files: [POSTER], delivery: 'notSent', up: { gone: 0, size: 380 * MB, why: 'file_changed', name: '河道数据.zip', ended: true } })]) },
  ],
} satisfies Record<string, MailThread[]>;

/** A stranger's letter that he may want to block, and to report: an ordinary mail, one from another Avibe, and one
 *  from a long address under a long name. */
const pitch = (who: MailParty) =>
  thread('t_pitch', '三天让你的网站排到第一', WAIBI, [
    came(who, 18 * MIN, '你好！\n\n我们专做搜索排名，三天见效，不满意退全款。名额只剩两个，今天付定金再减一半。\n\n把你的手机号回给我，客服马上联系你。'),
  ], { unread: true, box: 'strangers', reason: who.kind === 'stranger' ? 'avibe' : 'outside', deleteOn: ahead(30 * DAY) });
const PITCHES = {
  mail: pitch({ kind: 'address', name: '李经理', address: 'li@acme.example', proven: true }),
  avibe: pitch(QA),
  long: pitch({
    kind: 'address',
    name: '全网搜索排名优化与品牌推广服务中心（官方唯一授权）客户经理李',
    address: 'li.customer-success.north-region@growth-marketing-services.acme.example',
    proven: true,
  }),
};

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
    ours: letters.some((one) => one.mine),
    about: [...letters].reverse().find((one) => !one.mine)?.who ?? null,
    people: threadPeople(each),
    count: letters.length,
    files: letters.some((one) => one.files.length > 0 || (one.left?.length ?? 0) > 0),
    newest: { id: last.id, at: last.at, mine: last.mine, text: firstWords(last).slice(0, 300), state: last.state, delivery: last.delivery, up: last.up },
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
  /** Fold the newest letter too. */
  closedNewest?: boolean;
  /** The folded middle of a long thread is shown. */
  unfolded?: boolean;
  /** The letter to the editor, as it would stand: how far it got, why it asks, a lookalike, changed meanwhile. */
  state?: SendState;
  why?: 'complained';
  lookalike?: boolean;
  /** The partner has a second address, so he can choose from which one it goes. */
  froms?: boolean;
  changed?: boolean;
  /** The partner the thread belongs to is no partner any more. */
  partnerGone?: boolean;
  /** The address somebody may be posing with is a long one. */
  longAddress?: boolean;
  /** A letter with large files more in the week (`t_files`). */
  files?: keyof typeof FILES;
  /** A stranger's letter more in the week (`t_pitch`). */
  pitch?: keyof typeof PITCHES;
  /** The question before he blocks its writer, over the page. */
  block?: Pick<BlockLetterDialogViewProps, 'who'> & Partial<BlockLetterDialogViewProps>;
}

const noop = () => undefined;

function listOf(which: ThreadsCase, week: MailThread[]): MailThreadRow[] {
  const box: MailBox = which === 'strangers' || which === 'junk' ? which : 'all';
  const rows = newestFirst(week.filter((each) => (box === 'all' ? each.box !== 'junk' : each.box === box)).map(rowOf));
  if (which === 'search') return rows.filter((each) => each.subject.includes('账单'));
  if (which === 'person') return rows.filter((each) => each.people.some((who) => who.address === LIN.address));
  if (which === 'search-none' || which === 'empty' || which === 'loading' || which === 'failed') return [];
  return rows;
}

/** The week, with the letter to the editor as a scene wants it. */
function weekOf({ state, why, lookalike, froms, longAddress, files, pitch: writer }: ThreadsScene): MailThread[] {
  if (files) return [...FILES[files], ...THREADS];
  if (writer) return [PITCHES[writer], ...THREADS];
  if (longAddress) {
    const long = (who: MailParty): MailParty => ({ ...who, address: 'li.gong.accounts-receivable@acme-pay-settlement.example' });
    return THREADS.map((each) => (each.id !== 't_posing' ? each : { ...each, letters: each.letters.map((one) => ({ ...one, who: long(one.who) })) }));
  }
  if (!state && !why && !lookalike && !froms) return THREADS;
  return THREADS.map((each) =>
    each.id !== 't_editor'
      ? each
      : {
          ...each,
          letters: each.letters.map((one) => ({
            ...one,
            ...(state ? { state, stateAt: ago(3 * MIN) } : {}),
            ...(froms ? { froms: [COO.address, 'press@lumen.avibe.example'] } : {}),
            ...(why ? { asksWhy: why, first: false, who: LIN } : {}),
            ...(lookalike ? { who: { ...one.who, address: 'chenmin@harbor-studi0.example' }, lookalike: { name: '陈敏', address: CHEN.address } } : {}),
          })),
        },
  );
}

function propsOf(scene: ThreadsScene, phone: boolean, title: string): ThreadsPageViewProps {
  const { which = 'all', open = null, letters = [], closedNewest = false, unfolded = false, changed = false, partnerGone = false } = scene;
  const week = weekOf(scene);
  const opened = week.find((each) => each.id === open) ?? null;
  const openIds = new Set(opened ? letters.map((place) => opened.letters[place]?.id ?? '') : []);
  if (opened && !closedNewest && opened.letters.length > 0) {
    openIds.add(opened.letters[opened.letters.length - 1].id);
  }
  return {
    tab: which === 'strangers' || which === 'junk' ? which : 'all',
    tabs: { strangers: true },
    onTab: noop,
    narrowed: which === 'person' ? { kind: 'person', name: '林晓' } : null,
    onClearNarrowed: noop,
    threads: listOf(which, week),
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
        open={openIds}
        onToggle={noop}
        unfolded={unfolded}
        onUnfold={noop}
        backLabel={title}
        onBack={phone ? noop : undefined}
        onTalk={noop}
        onAddPerson={noop}
        onBlock={noop}
        onNotJunk={noop}
        // The whole address only where a judgment put it there, as the page passes it.
        onNotJunkAll={opened.reason === 'spam' || opened.reason === 'advertising' || opened.reason === 'scam' ? noop : undefined}
        partnerGone={partnerGone}
        onOpenCard={noop}
        onOpenPartner={noop}
        onOpenPerson={noop}
        inContacts={(address) => CONTACTS.includes(address)}
        onDecide={noop}
        changedLetterId={changed ? opened.letters[opened.letters.length - 1].id : null}
      />
    ) : null,
  };
}

const blockDialog = ({ block }: ThreadsScene) =>
  block ? <BlockLetterDialogView open step="ask" report={false} onReport={noop} onConfirm={noop} onClose={noop} {...block} /> : null;

/** Mail on a phone: the list, or the thread that was opened from it. */
export function ThreadsPhoneScene(scene: ThreadsScene) {
  const { t } = useTranslation();
  return (
    <>
      <ThreadsPageView {...propsOf(scene, true, t('contacts.mail.title'))} />
      {blockDialog(scene)}
    </>
  );
}

/** Mail in the window: the list on the left at one width, and the open thread on the right. */
export function ThreadsDeskScene(scene: ThreadsScene) {
  const { t } = useTranslation();
  return (
    <>
      <DesktopScreen page={<ThreadsPageView {...propsOf(scene, false, t('contacts.mail.title'))} />} />
      {blockDialog(scene)}
    </>
  );
}

/** The letters that wait, as cards in the partner's chat: one that answers a letter, one long, one he declined. */
export function SendCardsScene() {
  const threadOf = (id: string) => THREADS.find((each) => each.id === id) ?? THREADS[0];
  const reply = threadOf('t_zhou');
  const long = threadOf('t_editor');
  const short = threadOf('t_radio');
  const last = (each: MailThread) => each.letters[each.letters.length - 1];
  return (
    <div className="flex min-h-full flex-col gap-4 bg-background p-4">
      <SendLetterCard
        letter={last(reply)}
        partner={reply.partner}
        subject={reply.subject}
        answers={{ name: '周琪', at: reply.letters[0].at }}
        now={DESIGN_NOW}
        inContacts={false}
        onAddPerson={noop}
        onDecide={noop}
        onOpenThread={noop}
      />
      <SendLetterCard letter={last(long)} partner={long.partner} subject={long.subject} now={DESIGN_NOW} inContacts={false} onAddPerson={noop} onDecide={noop} />
      <SendLetterCard
        letter={{ ...last(short), state: 'declined', stateAt: ago(2 * MIN) }}
        partner={short.partner}
        subject={short.subject}
        now={DESIGN_NOW}
        inContacts={false}
        onAddPerson={noop}
        onDecide={noop}
      />
    </div>
  );
}

/** Outgoing ordinary mail formatted once as E13 HTML: list, table, mismatched link, and a long wrapping line of code. */
export function FormattedSendCardScene() {
  const base = THREADS.find((each) => each.id === 't_editor') ?? THREADS[0];
  const letter: MailLetter = {
    id: 'l_formatted_card',
    at: ago(4 * MIN),
    mine: true,
    who: { kind: 'address', name: '林晓', address: 'linxiao@harbor.example', proven: true },
    from: COO.address,
    fromName: COO.name,
    subject: '发布清单与校验命令',
    state: 'asks',
    asksWhy: 'stranger',
    first: true,
    digest: 'd1a2b3:c4d5e6',
    files: [],
    text: '1. 先核对变更记录与校验和\n2. 确认回滚脚本可独立执行\n| 环境 | 版本 | 状态 |\n| --- | --- | --- |\n| 预发 | v4.2.0-rc3 | 通过 |\n| 生产 | v4.2.0 | 待发布 |\n详见 [发布说明](https://status.harbor.example/release/v4.2.0)。\n```sh\ncurl -fsSL https://status.harbor.example/artifacts/v4.2.0/checksums-sha256.txt | shasum -a 256 --check\n```',
    html:
      '<ol><li value="1">先核对变更记录与校验和</li><li value="2">确认回滚脚本可独立执行</li></ol>'
      + '<table><thead><tr><th>环境</th><th>版本</th><th>状态</th></tr></thead>'
      + '<tbody><tr><td>预发</td><td>v4.2.0-rc3</td><td>通过</td></tr><tr><td>生产</td><td>v4.2.0</td><td>待发布</td></tr></tbody></table>'
      + '<p>详见 <a href="https://status.harbor.example/release/v4.2.0">发布说明</a> (https://status.harbor.example/release/v4.2.0)。</p>'
      + '<p><code>sh</code></p>'
      + '<pre><code>curl -fsSL https://status.harbor.example/artifacts/v4.2.0/checksums-sha256.txt | shasum -a 256 --check\n</code></pre>',
  };
  return (
    <div className="flex min-h-full flex-col gap-4 bg-background p-4">
      <SendLetterCard
        letter={letter}
        partner={base.partner}
        subject={letter.subject ?? ''}
        now={DESIGN_NOW}
        inContacts={false}
        onAddPerson={noop}
        onDecide={noop}
      />
    </div>
  );
}

/** A partner's proposal to add somebody to Contacts in its own chat: waiting with a reason,
 *  then the quiet lines afterwards (in Contacts with a link to its card, and not in Contacts). */
export function ProposalCardsScene() {
  const noopAnswer = async () => ({ ok: true as const, data: undefined as never });
  return (
    <div className="flex min-h-full flex-col gap-5 bg-background p-4">
      <MailProposalCardFrame
        proposal={{
          id: 'prop_chat_1',
          bot: 'coo',
          bot_name: '运营',
          address: 'vibey@rk',
          reason: '对方负责这次联调，加进通讯录以后它的来信可以直接叫醒我。',
          at: ago(8 * MIN),
          session: 'ses_coo',
        }}
        partnerName={COO.name}
        avatar={COO.avatar}
        pending={false}
        onAnswer={noopAnswer}
      />
      <div className="flex flex-col gap-2 border-t border-border pt-4">
        <MailProposalSettledLine address="vibey@rk" cardHref="/contacts?friend=fr_rk" />
        <MailProposalSettledLine address="desk@atlas" cardHref={null} />
      </div>
    </div>
  );
}
