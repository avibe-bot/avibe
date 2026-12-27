// 「邮件」: the one list of letters behind 通讯录, and a letter opened from it (ui/design: abilities/mail/*).
// The shipped `LettersListView` on made-up letters: every case a row and the list can be in, phone and window.
import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import chartUrl from '../../assets/weekly-messages-chart.svg';
import { MailDeskScene, MailPhoneScene, type MailCase } from './mailScenes';

const shellBots = [
  bot('main', '', '你的第一联系人：和你商量，替你分派和跟进', { kind: 'mascot' }),
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', '首席安全官', '依赖与权限的安全审计', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];
/** What `/api/mail/friends/read` answers for the letter the frames open: ordinary mail with two files and a picture, to a partner. */
const openedLetter = {
  '/api/mail/friends/read?id=frd_chen&bot=pm': {
    id: 'ltr_3',
    mine: false,
    partner: { bot: 'pm', name: '产品经理' },
    friend: { address: 'chen@hengxin-law.example', name: '陈律师' },
    address: 'chen@hengxin-law.example',
    at: new Date(DESIGN_NOW - 3 * 60 * 60_000).toISOString(),
    state: null,
    reason: null,
    uncertain: false,
    subject: '服务协议修订稿（第三版）',
    text: '附件是修订稿和批注对照表，第 4.2 条的责任上限按上次电话里说的改了。\n\n另外两处小改动我也标出来了，都在批注里。你看完以后回我一句就行，不用逐条答。',
    older: null,
    more: 0,
    proof: 'domain',
    cut: false,
    files: [
      { name: '服务协议-修订稿-v3.docx', size: 482_113, id: 'letter_00000000000000000000000003_0' },
      { name: '修改处.png', size: 86_412, id: 'letter_00000000000000000000000003_2', width: 960, height: 540 },
      { name: '批注对照表.pdf', size: 304_877, id: 'letter_00000000000000000000000003_1' },
    ],
    missing: [],
    more_missing: 0,
  },
  '/api/media/letter_00000000000000000000000003_2': chartUrl,
};
const fixtures: WorkbenchFixtures = workbenchFixtures(
  { ...(teamFixtures.api as Record<string, unknown>), '/api/config': { ...settingsConfig, language: undefined }, ...openedLetter },
  { ...teamFixtures, bots: shellBots, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);
const ROUTE = '/contacts';

const phone = (name: string, title: string, which: MailCase, open = false, height = 844): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'shipped',
  route: ROUTE,
  fixtures,
  render: phoneShell(ROUTE, <MailPhoneScene which={which} open={open} />),
});
const desk = (name: string, title: string, which: MailCase, open: boolean, width = 1440, height = 900): FrameSpec => ({
  name,
  title,
  width,
  height,
  status: 'shipped',
  route: ROUTE,
  fixtures,
  render: () => <MailDeskScene which={which} open={open} />,
});

const designFrames = frames([
  phone('phone', '邮件 · 手机 · 全部：好友、普通邮件、伙伴寄出的、陌生人、没寄出的', 'all', false, 980),
  phone('phone-letter', '邮件 · 手机 · 点开一封', 'all', true),
  phone('phone-strangers', '邮件 · 手机 · 陌生人', 'strangers'),
  phone('phone-junk', '邮件 · 手机 · 垃圾箱', 'junk'),
  phone('phone-friend', '邮件 · 手机 · 从好友的名片进来', 'friend'),
  phone('phone-partner', '邮件 · 手机 · 从伙伴的名片进来', 'partner'),
  phone('phone-one', '邮件 · 手机 · 只有一封', 'one'),
  phone('phone-empty', '邮件 · 手机 · 没有信', 'empty'),
  phone('phone-many', '邮件 · 手机 · 很多封，还有更早的', 'many', false, 980),
  phone('phone-loading', '邮件 · 手机 · 第一次读', 'loading'),
  phone('phone-failed', '邮件 · 手机 · 读不到', 'failed'),
  phone('phone-stale', '邮件 · 手机 · 没读到更新的', 'stale'),
  desk('desktop', '邮件 · 1440 的窗口 · 左边列表，右边打开的信', 'all', true),
  desk('desktop-list', '邮件 · 1440 的窗口 · 还没打开信，列表通栏', 'all', false),
  desk('desktop-1200', '邮件 · 1200 的窗口', 'all', true, 1200, 800),
  desk('desktop-junk', '邮件 · 1440 的窗口 · 垃圾箱', 'junk', false),
]);

export default designFrames;
