// Mail as a mailbox: one row is one matter, and a thread opened from it (ui/design: abilities/mail-threads/*).
// The shipped `ThreadsPageView` and `ThreadView` on a made-up week of mail: every case a row, the list and an open
// thread can be in, phone and window.
import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import photoUrl from '../../assets/blog-header-night.jpg';
import { FormattedSendCardScene, PICTURE_ID, ProposalCardsScene, SendCardsScene, ThreadsDeskScene, ThreadsPhoneScene, type ThreadsScene } from './mailThreadsScenes';

const shellBots = [
  bot('main', '', '你的第一联系人：和你商量，替你分派和跟进', { kind: 'mascot' }),
  bot('coo', '运营', '对外联系与宣传', { kind: 'emoji', emoji: '📣', hue: 24 }),
];
const fixtures: WorkbenchFixtures = workbenchFixtures(
  { ...(teamFixtures.api as Record<string, unknown>), '/api/config': { ...settingsConfig, language: undefined }, [`/api/media/${PICTURE_ID}`]: photoUrl },
  { ...teamFixtures, bots: shellBots, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);
const ROUTE = '/contacts';

const phone = (name: string, title: string, scene: ThreadsScene = {}, more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  width: 390,
  height: 844,
  status: 'shipped',
  route: ROUTE,
  fixtures,
  render: phoneShell(ROUTE, <ThreadsPhoneScene {...scene} />),
  ...more,
});
const desk = (name: string, title: string, scene: ThreadsScene = {}, more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  width: 1440,
  height: 900,
  status: 'shipped',
  route: ROUTE,
  fixtures,
  render: () => <ThreadsDeskScene {...scene} />,
  ...more,
});

const files = (which: NonNullable<ThreadsScene['files']>): ThreadsScene => ({ open: 't_files', files: which });
const PITCH: ThreadsScene = { which: 'strangers', open: 't_pitch', pitch: 'mail' };
const LI = { address: 'li@acme.example' };
const LONG = { address: 'li.customer-success.north-region@growth-marketing-services.acme.example' };

const designFrames = frames([
  phone('phone', '邮件 · 手机 · 全部：一行一件事，1 封、3 封、12 封，没读的加粗', {}, { height: 1340 }),
  phone('phone-thread', '邮件 · 手机 · 点开：三封，旧的收成一行，最新的打开', { open: 't_chen' }),
  phone('phone-markdown', '邮件 · 手机 · Avibe 之间：一封收起、一封打开，列表、表格、外链、拒链与完整图片地址', { open: 't_island' }, { height: 1120 }),
  phone('phone-stranger', '邮件 · 手机 · 陌生人的来信：能做的两件事，和一个说明', { open: 't_notion' }),
  phone('phone-stranger-popover', '邮件 · 手机 · 点陌生人的头像：完整地址、复制、没验证说明与全部来信', { open: 't_wang' }, { click: ['[data-letter-face="popover"]'] }),
  phone('phone-stranger-info', '邮件 · 手机 · 点开说明：每个按钮会做什么', { open: 't_notion' }, { click: ['[aria-label="{t:contacts.mail.thread.whatTheButtonsDo}"]'] }),
  phone('phone-waiting', '邮件 · 手机 · 陌生人的来信，伙伴的回信等你发送', { open: 't_zhou' }, { height: 1100 }),
  phone('phone-waiting-first', '邮件 · 手机 · 第一次写给这个地址：等你发送', { open: 't_editor' }, { height: 1400 }),
  phone('phone-waiting-from', '邮件 · 手机 · 伙伴有两个地址：等你发送时能换从哪个发', { open: 't_editor', froms: true }, { height: 1400 }),
  phone('phone-posing', '邮件 · 手机 · 用了李工的地址，没通过验证', { open: 't_posing' }),
  phone('phone-posing-long', '邮件 · 手机 · 冒名的地址很长：整个都在，不截断', { open: 't_posing', longAddress: true }),
  phone('phone-strange-avibe', '邮件 · 手机 · 另一台 Avibe 上的陌生人', { open: 't_shu' }),
  phone('phone-new-key', '邮件 · 手机 · 写过信，但它的钥匙换了', { open: 't_hang' }),
  phone('phone-waits', '邮件 · 手机 · 在通讯录里，但域名不提供证明', { open: 't_sun' }),
  phone('phone-nobody', '邮件 · 手机 · 信里没有能用的寄信地址', { open: 't_nobody' }),
  phone('phone-strange-avibe-all', '邮件 · 手机 · 伙伴给它写过信的另一台 Avibe，不在通讯录里', { open: 't_bo' }),
  phone('phone-strangers', '邮件 · 手机 · 陌生人', { which: 'strangers' }),
  phone('phone-junk', '邮件 · 手机 · 垃圾箱', { which: 'junk' }),
  phone('phone-junk-thread', '邮件 · 手机 · 垃圾箱里的一封：为什么在这里，是谁判断的', { which: 'junk', open: 't_prize' }),
  phone('phone-junk-blocked', '邮件 · 手机 · 垃圾箱里你拉黑的：只说交给伙伴', { which: 'junk', open: 't_blocked' }),
  phone('phone-junk-partner-gone', '邮件 · 手机 · 垃圾箱：那个伙伴已经不在了', { which: 'junk', open: 't_prize', partnerGone: true }),
  phone('phone-search', '邮件 · 手机 · 搜索', { which: 'search' }),
  phone('phone-search-none', '邮件 · 手机 · 搜不到', { which: 'search-none' }),
  phone('phone-person', '邮件 · 手机 · 只看一个人的', { which: 'person' }),
  phone('phone-empty', '邮件 · 手机 · 没有信', { which: 'empty' }),
  phone('phone-loading', '邮件 · 手机 · 第一次读', { which: 'loading' }),
  phone('phone-failed', '邮件 · 手机 · 读不到', { which: 'failed' }),
  desk('desktop', '邮件 · 1440 的窗口 · 还没点开：列表在左，宽度不变'),
  desk('desktop-thread', '邮件 · 1440 的窗口 · 三封，旧的收成一行', { open: 't_chen' }),
  desk('desktop-thread-open', '邮件 · 1440 的窗口 · 点开第一封：附件，和没带过来的那个', { open: 't_chen', letters: [0] }, { height: 1100 }),
  desk('desktop-twelve', '邮件 · 1440 的窗口 · 十二封，中间收成一行，同事也在里面', { open: 't_lin' }),
  desk('desktop-twelve-all', '邮件 · 1440 的窗口 · 十二封都摊开', { open: 't_lin', unfolded: true }, { height: 1200 }),
  desk('desktop-posing', '邮件 · 1440 的窗口 · 李工真的那一串，和冒他名字的那一封', { open: 't_posing' }),
  desk('desktop-stranger', '邮件 · 1440 的窗口 · 陌生人的来信：三封验证码', { open: 't_notion' }),
  desk('desktop-explained', '邮件 · 1440 的窗口 · 鼠标停在按钮上：它会做什么', { open: 't_notion' }, { hover: '[data-thread-act="add"]', wait: 600 }),
  desk('desktop-waiting-reply', '邮件 · 1440 的窗口 · 陌生人寄来一张图，伙伴的回信等你发送', { open: 't_zhou', letters: [0] }, { height: 1400 }),
  desk('desktop-waiting', '邮件 · 1440 的窗口 · 第一次写给这个地址：等你发送', { open: 't_editor' }, { height: 1100 }),
  desk('desktop-waiting-from', '邮件 · 1440 的窗口 · 伙伴有两个地址：等你发送时能换从哪个发', { open: 't_editor', froms: true }, { height: 1100 }),
  desk('desktop-lookalike', '邮件 · 1440 的窗口 · 地址很像通讯录里的人：两个回答一样重', { open: 't_editor', lookalike: true }, { height: 1100 }),
  desk('desktop-complained', '邮件 · 1440 的窗口 · 有人标成了垃圾：写给通讯录里的人也先问', { open: 't_editor', why: 'complained' }, { height: 1100 }),
  desk('desktop-changed', '邮件 · 1440 的窗口 · 点的时候信已经改过：没有发出', { open: 't_editor', changed: true }, { height: 1100 }),
  desk('desktop-sending', '邮件 · 1440 的窗口 · 正在发送', { open: 't_editor', state: 'sending' }, { height: 1100 }),
  desk('desktop-sent', '邮件 · 1440 的窗口 · 发出去以后', { open: 't_editor', state: 'sent' }, { height: 1100 }),
  desk('desktop-declined', '邮件 · 1440 的窗口 · 你没让发', { open: 't_editor', state: 'declined' }, { height: 1100 }),
  desk('desktop-taken-back', '邮件 · 1440 的窗口 · 伙伴自己收回了', { open: 't_editor', state: 'taken_back' }, { height: 1100 }),
  desk('desktop-day-full', '邮件 · 1440 的窗口 · 今天的额度用完了', { open: 't_editor', state: 'day_full' }, { height: 1100 }),
  desk('desktop-uncertain', '邮件 · 1440 的窗口 · 发到一半断了', { open: 't_editor', state: 'uncertain' }, { height: 1100 }),
  desk('desktop-friend', '邮件 · 1440 的窗口 · 一位联系人，没有标题', { open: 't_island' }),
  desk('desktop-long', '邮件 · 1440 的窗口 · 很长的标题，没验证的陌生人', { open: 't_wang' }),
  desk('desktop-came-back', '邮件 · 1440 的窗口 · 我们的信退回来了', { open: 't_tang' }),
  desk('desktop-junk', '邮件 · 1440 的窗口 · 垃圾箱', { which: 'junk', open: 't_prize' }),
  desk('desktop-1200', '邮件 · 1200 的窗口', { open: 't_chen' }, { width: 1200, height: 800 }),
  {
    name: 'phone-cards',
    title: '邮件 · 手机 · 伙伴聊天里的卡片：回信、很长的一封、没让发的一封',
    width: 390,
    height: 1720,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <SendCardsScene />,
  },
  {
    name: 'phone-formatted-card',
    title: '手机 · 发出前卡片（带格式的普通邮件：列表、表格、文字与地址不同的链接、长代码行）',
    width: 390,
    height: 760,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <FormattedSendCardScene />,
  },
  {
    name: 'phone-proposal-cards',
    title: '邮件 · 手机 · 伙伴聊天里想加联系人：带理由的卡片，和回答后的两行',
    width: 390,
    height: 520,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <ProposalCardsScene />,
  },
  // Files of a letter between two Avibes go before it, and are fetched when somebody wants them.
  phone('phone-files-goes', '邮件 · 手机 · 我们的信带三个大文件：正在传，40%', files('goes')),
  phone('phone-files-disk', '邮件 · 手机 · 传到一半停了：文件不在原来的地方', files('disk')),
  phone('phone-files-rests', '邮件 · 手机 · 传到一半停了：会自己接着传', files('rests')),
  phone('phone-files-changed', '邮件 · 手机 · 没寄出：文件在传完之前改过了', files('changed')),
  phone('phone-files-card', '邮件 · 手机 · 给陌生人的信带着 1.4 GB：等你发送', files('card')),
  phone('phone-files-comes', '邮件 · 手机 · 来信的三个文件：到了的、正在取的、等你取的', files('comes')),
  phone('phone-files-stopped', '邮件 · 手机 · 取到一半停了：会自己接着取', files('stopped')),
  phone('phone-files-cannot', '邮件 · 手机 · 取不了的：放不下、打不开了、陌生人的程序', files('cannot')),
  phone('phone-files-list', '邮件 · 手机 · 列表：正在传、停住、没寄出', { files: 'list' }),
  phone('phone-files-small', '邮件 · 最小的手机 · 很长的文件名', files('long'), { width: 320, height: 640 }),
  desk('desktop-files-disk', '邮件 · 1440 的窗口 · 传到一半停了：文件不在原来的地方', files('disk')),
  desk('desktop-files-comes', '邮件 · 1440 的窗口 · 来信的三个文件', files('comes')),
  // Blocking a stranger asks once, and offers to report the letter.
  phone('phone-block', '邮件 · 手机 · 拉黑陌生人：先问一句，举报没有勾', { ...PITCH, block: { who: LI } }),
  phone('phone-block-report', '邮件 · 手机 · 拉黑陌生人：勾了举报，按钮跟着变', { ...PITCH, block: { who: LI, report: true } }),
  phone('phone-block-failed', '邮件 · 手机 · 没有拉黑成功：什么都没有举报，再按一次', { ...PITCH, block: { who: LI, report: true, error: '没有拉黑，再试一次。' } }),
  phone('phone-block-unsent', '邮件 · 手机 · 已经拉黑了，举报没有发出去', { ...PITCH, block: { who: LI, step: 'unsent' } }),
  phone('phone-block-used-up', '邮件 · 手机 · 已经拉黑了，今天举报的次数用完了', { ...PITCH, block: { who: LI, step: 'usedUp' } }),
  phone('phone-block-small', '邮件 · 最小的手机 · 很长的名字和地址：地址整个都在', { ...PITCH, pitch: 'long', block: { who: LONG, report: true } }, { width: 320, height: 568 }),
  phone('phone-block-avibe', '邮件 · 手机 · 来自另一台 Avibe：拉黑的是整台', { ...PITCH, pitch: 'avibe', block: { who: { avibe: 'harbor' } } }),
  desk('desktop-block', '邮件 · 1440 的窗口 · 拉黑陌生人：先问一句，举报没有勾', { ...PITCH, block: { who: LI } }),
  desk('desktop-block-report', '邮件 · 1440 的窗口 · 拉黑陌生人：勾了举报，按钮跟着变', { ...PITCH, block: { who: LI, report: true } }),
  phone('phone-deep-quote', '邮件 · 手机 · 24 层嵌套引用：缩进封顶后文字仍留在纸面内', { open: 't_deep_quote' }, { height: 540 }),
  phone('phone-formatted-thread', '邮件 · 手机 · 线程里发出的带格式普通邮件（打开）', { open: 't_formatted_thread' }, { height: 920 }),
]);

export default designFrames;
