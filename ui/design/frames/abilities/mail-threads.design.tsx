// Mail as a mailbox: one row is one matter, and a thread opened from it (ui/design: abilities/mail-threads/*).
// The shipped `ThreadsPageView` and `ThreadView` on a made-up week of mail: every case a row, the list and an open
// thread can be in, phone and window.
import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import photoUrl from '../../assets/blog-header-night.jpg';
import { PICTURE_ID, ThreadsDeskScene, ThreadsPhoneScene, type ThreadsScene } from './mailThreadsScenes';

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

const designFrames = frames([
  phone('phone', '邮件 · 手机 · 全部：一行一件事，1 封、3 封、12 封，没读的加粗', {}, { height: 980 }),
  phone('phone-thread', '邮件 · 手机 · 点开：三封，旧的收成一行，最新的打开', { open: 't_chen' }),
  phone('phone-stranger', '邮件 · 手机 · 陌生人的来信：能做的两件事，和一个说明', { open: 't_zhou' }),
  phone('phone-stranger-info', '邮件 · 手机 · 点开说明：每个按钮会做什么', { open: 't_zhou' }, { click: ['[aria-label="{t:contacts.mail.thread.whatTheButtonsDo}"]'] }),
  phone('phone-posing', '邮件 · 手机 · 用了李工的地址，没通过验证', { open: 't_posing' }),
  phone('phone-strangers', '邮件 · 手机 · 陌生人', { which: 'strangers' }),
  phone('phone-junk', '邮件 · 手机 · 垃圾箱', { which: 'junk' }),
  phone('phone-junk-thread', '邮件 · 手机 · 垃圾箱里的一封', { which: 'junk', open: 't_prize' }),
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
  desk('desktop-stranger', '邮件 · 1440 的窗口 · 陌生人的来信，带一张图', { open: 't_zhou' }, { height: 1000 }),
  desk('desktop-explained', '邮件 · 1440 的窗口 · 鼠标停在按钮上：它会做什么', { open: 't_zhou' }, { height: 1000, hover: '[data-thread-act="add"]', wait: 600 }),
  desk('desktop-friend', '邮件 · 1440 的窗口 · 好友的伙伴，没有标题', { open: 't_island' }),
  desk('desktop-long', '邮件 · 1440 的窗口 · 很长的标题，没验证的陌生人', { open: 't_wang' }),
  desk('desktop-came-back', '邮件 · 1440 的窗口 · 我们的信退回来了', { open: 't_tang' }),
  desk('desktop-junk', '邮件 · 1440 的窗口 · 垃圾箱', { which: 'junk', open: 't_prize' }),
  desk('desktop-1200', '邮件 · 1200 的窗口', { open: 't_chen' }, { width: 1200, height: 800 }),
]);

export default designFrames;
