// Shipped 现场 one-level scale frames (ui/design: board/board-shipped-scale/*).
// Synthetic fictional fixtures matching the designer's one-level stills (s2, s4, s6):
// a lane of 12+ first-level cards with subtree dot rows (short, multi-state, warm dot, and
// capped overflow fade), risen full and dense cards carrying 「X 派出」, quiet Bots, 其他会话,
// and top-level `total: 331`.
import { InboxPage } from '@/components/workbench/InboxPage';
import type {
  BoardBot,
  BoardPhase,
  BoardSession,
  BoardUnderCounts,
  BoardUnderLetter,
  EnvelopeRow,
} from '@/lib/board';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';
import { phoneShell } from '../workbench/fixtures';

const minsAgo = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const repeat = (letter: BoardUnderLetter, n: number): BoardUnderLetter[] =>
  Array.from({ length: n }, () => letter);

type T = [zh: string, en: string];

const rosterZh = [
  bot('pm', '产品经理', '版本规划与进度', { kind: 'emoji', emoji: '🧭', hue: 265 }),
  bot('ops', '运维伙伴', '构建、发布与环境', { kind: 'emoji', emoji: '⚙️', hue: 42 }),
  bot('sec', '安全伙伴', '巡查与审计', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
  bot('qa', '测试伙伴', '回归与验收', { kind: 'emoji', emoji: '🧪', hue: 150 }),
];

const rosterEn = [
  bot('pm', 'Product Lead', 'Releases and priorities', { kind: 'emoji', emoji: '🧭', hue: 265 }),
  bot('ops', 'Ops Partner', 'Builds, deploys, and environments', { kind: 'emoji', emoji: '⚙️', hue: 42 }),
  bot('sec', 'Security Partner', 'Patrols and audits', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
  bot('qa', 'QA Partner', 'Regression and checks', { kind: 'emoji', emoji: '🧪', hue: 150 }),
];

const botsZh: BoardBot[] = [
  { handle: 'pm', name: '产品经理', sentence: '2.5 列车推进中；12 条主线各带一组子会话，卡上只画一层' },
  { handle: 'ops', name: '运维伙伴', sentence: null },
  { handle: 'sec', name: '安全伙伴', sentence: null },
  { handle: 'qa', name: '测试伙伴', sentence: null },
];

const botsEn: BoardBot[] = [
  { handle: 'pm', name: 'Product Lead', sentence: '2.5 train in flight; 12 leads with subtree dot rows on one level' },
  { handle: 'ops', name: 'Ops Partner', sentence: null },
  { handle: 'sec', name: 'Security Partner', sentence: null },
  { handle: 'qa', name: 'QA Partner', sentence: null },
];

interface ScaleRawSession {
  id: string;
  bot: 'pm' | 'ops' | 'sec' | 'qa' | null;
  state: BoardPhase;
  title: T;
  line: T | null;
  minutesAgo: number;
  waits?: T;
  parent?: T;
  risen?: boolean;
  blocked?: boolean;
  asks_open?: number;
  under?: BoardUnderLetter[];
  under_total?: number;
  under_counts?: BoardUnderCounts;
}

const SCALE_RAW: ScaleRawSession[] = [
  // pm (14 cards: 1 risen stuck, 4 go, 3 wait incl. 1 risen blocked, 6 done -> folds to 5 + 还有 1)
  {
    id: 'sc_risen_stuck',
    bot: 'pm',
    state: 'stuck',
    title: ['签名包校验失败', 'Signed bundle verification'],
    line: null,
    minutesAgo: 43,
    parent: ['2.5 预发布演练', '2.5 pre-release drill'],
    risen: true,
  },
  {
    id: 'sc_search',
    bot: 'pm',
    state: 'go',
    title: ['全文搜索与存档三项改动', 'Full-text search and archive trio'],
    line: ['索引切流已合入，下一步切 rc10；还剩标题编辑器的细节打磨', 'Index cutover merged; cutting rc10 next; editor title polish left'],
    minutesAgo: 3 * 24 * 60,
    under: ['g', 'd'],
    under_total: 2,
    under_counts: { s: 0, g: 1, w: 0, d: 1 },
  },
  {
    id: 'sc_board_lead',
    bot: 'pm',
    state: 'go',
    title: ['看板大规模改造总控', 'Board scale overhaul lead'],
    line: ['接口截断、缓存与点阵三条线并行推进；等待今晚回归验证', 'Feed cap, cache, and dot rows moving in parallel; ready for tonight’s walk'],
    minutesAgo: 2,
    under: [...repeat('g', 2), ...repeat('d', 13)],
    under_total: 15,
    under_counts: { s: 0, g: 2, w: 0, d: 13 },
  },
  {
    id: 'sc_pm_self',
    bot: 'pm',
    state: 'go',
    title: ['产品经理', 'Product Lead'],
    line: null,
    minutesAgo: 1,
  },
  {
    id: 'sc_train',
    bot: 'pm',
    state: 'go',
    title: ['2.5 发布协调', '2.5 Release Coordination'],
    line: ['读取限流已合入，点阵与右侧面板并行；等设计核对截屏', 'Read ceiling merged; dot row and panel in parallel; awaiting design review'],
    minutesAgo: 2,
    under: ['s', 'g', 'g', ...repeat('d', 6)],
    under_total: 9,
    under_counts: { s: 1, g: 2, w: 0, d: 6 },
  },
  {
    id: 'sc_risen_wait',
    bot: 'pm',
    state: 'wait',
    title: ['收件箱未读角标改动', 'Inbox unread badge writer'],
    line: null,
    minutesAgo: 14,
    parent: ['多端收件箱主控', 'Multi-surface inbox lead'],
    risen: true,
    blocked: true,
    asks_open: 1,
  },
  {
    id: 'sc_devices',
    bot: 'pm',
    state: 'wait',
    title: ['设备能力统一设计', 'Unified device capabilities'],
    line: ['设备改名走查定在今天中午 12:15，备选明天 10:00', 'Device rename walk at 12:15 today, fallback tomorrow 10:00'],
    minutesAgo: 35,
  },
  {
    id: 'sc_direct',
    bot: 'pm',
    state: 'wait',
    title: ['直连通道第一阶段', 'Direct transport: Phase 0'],
    line: null,
    minutesAgo: 48,
    under: ['s', 'd', 'd', 'd'],
    under_total: 4,
    under_counts: { s: 1, g: 0, w: 0, d: 3 },
  },
  {
    id: 'sc_merge',
    bot: 'pm',
    state: 'done',
    title: ['合入巡查助手', 'Merge patrol helper'],
    line: ['发布冻结期只读巡查，未自动合入', 'Read-only patrol during release hold; no auto-merge'],
    minutesAgo: 20,
  },
  {
    id: 'sc_triage',
    bot: 'pm',
    state: 'done',
    title: ['需求池整理', 'Backlog triage'],
    line: null,
    minutesAgo: 45,
  },
  {
    id: 'sc_startup',
    bot: 'pm',
    state: 'done',
    title: ['修复启动路由竞态', 'Fix startup route registration race'],
    line: ['改动已合入并清理临时工作区', 'Merged and cleaned up worktree'],
    minutesAgo: 90,
    under: ['d'],
    under_total: 1,
    under_counts: { s: 0, g: 0, w: 0, d: 1 },
  },
  {
    id: 'sc_copy',
    bot: 'pm',
    state: 'done',
    title: ['回复文案核对', 'Reply wording check'],
    line: null,
    minutesAgo: 120,
  },
  {
    id: 'sc_inbox_lead',
    bot: 'pm',
    state: 'done',
    title: ['多端收件箱主控', 'Multi-surface inbox lead'],
    line: ['全部改动已就绪，等主线解冻后依次合入', 'All changes ready; queued behind release hold'],
    minutesAgo: 150,
    under: repeat('d', 60),
    under_total: 239,
    under_counts: { s: 0, g: 0, w: 0, d: 239 },
  },
  {
    id: 'sc_extra_done',
    bot: 'pm',
    state: 'done',
    title: ['导出页截图复检', 'Export page screenshot check'],
    line: ['浅深两色均通过', 'Passed in light and dark'],
    minutesAgo: 210,
  },
  // ops (1 stuck, 1 go, 4 done)
  {
    id: 'ops_ci',
    bot: 'ops',
    state: 'stuck',
    title: ['构建流水线部署（接任）', 'CI & deploy pipeline (handover)'],
    line: null,
    minutesAgo: 10,
  },
  {
    id: 'ops_harden',
    bot: 'ops',
    state: 'go',
    title: ['运行环境安全加固', 'Runtime security hardening'],
    line: null,
    minutesAgo: 2,
  },
  {
    id: 'ops_runner',
    bot: 'ops',
    state: 'done',
    title: ['构建机暴露面核查', 'Self-hosted runner audit'],
    line: null,
    minutesAgo: 80,
  },
  {
    id: 'ops_keys',
    bot: 'ops',
    state: 'done',
    title: ['轮换测试环境密钥', 'Rotate staging credentials'],
    line: null,
    minutesAgo: 130,
  },
  {
    id: 'ops_self',
    bot: 'ops',
    state: 'done',
    title: ['运维伙伴', 'Ops Partner'],
    line: null,
    minutesAgo: 190,
  },
  {
    id: 'ops_cert',
    bot: 'ops',
    state: 'done',
    title: ['生产证书只读核验', 'Production cert read-only check'],
    line: null,
    minutesAgo: 240,
  },
  // sec & qa: quiet lanes (1 done each)
  {
    id: 'sec_self',
    bot: 'sec',
    state: 'done',
    title: ['安全伙伴', 'Security Partner'],
    line: null,
    minutesAgo: 160,
  },
  {
    id: 'qa_self',
    bot: 'qa',
    state: 'done',
    title: ['测试伙伴', 'QA Partner'],
    line: null,
    minutesAgo: 180,
  },
  // 其他会话 (null lane): 1 go with 21 multi-state dots (incl. warm dot), 7 done (folds to 5 + 还有 2)
  {
    id: 'other_release',
    bot: null,
    state: 'go',
    title: ['版本发布总控', 'Release train lead'],
    line: ['rc8 已打标；第一阶段构建运行中，桌面签名包随后启动', 'rc8 tagged; wheel stage running, signed Desktop bundle next'],
    minutesAgo: 8,
    under: ['s', 's', 'g', 'g', 'b', ...repeat('d', 16)],
    under_total: 21,
    under_counts: { s: 2, g: 2, w: 1, d: 16 },
  },
  {
    id: 'other_d1',
    bot: null,
    state: 'done',
    title: ['行情回测脚本', 'Market backtest script'],
    line: null,
    minutesAgo: 60,
  },
  {
    id: 'other_d2',
    bot: null,
    state: 'done',
    title: ['日志归档清理', 'Log archive cleanup'],
    line: null,
    minutesAgo: 95,
  },
  {
    id: 'other_d3',
    bot: null,
    state: 'done',
    title: ['检索词表更新', 'Search glossary refresh'],
    line: null,
    minutesAgo: 110,
  },
  {
    id: 'other_d4',
    bot: null,
    state: 'done',
    title: ['首屏性能优化', 'First-paint performance'],
    line: null,
    minutesAgo: 140,
    under: repeat('d', 8),
    under_total: 8,
    under_counts: { s: 0, g: 0, w: 0, d: 8 },
  },
  {
    id: 'other_d5',
    bot: null,
    state: 'done',
    title: ['回复快捷项整理', 'Quick-reply templates'],
    line: null,
    minutesAgo: 200,
  },
  {
    id: 'other_d6',
    bot: null,
    state: 'done',
    title: ['依赖升级巡检', 'Dependency upgrade check'],
    line: null,
    minutesAgo: 260,
    under: ['d', 'd'],
    under_total: 2,
    under_counts: { s: 0, g: 0, w: 0, d: 2 },
  },
  {
    id: 'other_d7',
    bot: null,
    state: 'done',
    title: ['月度账单核对', 'Monthly invoice check'],
    line: null,
    minutesAgo: 310,
  },
];

function buildScaleSessions(lang: 'zh' | 'en'): BoardSession[] {
  const pick = (text: T) => text[lang === 'en' ? 1 : 0];
  return SCALE_RAW.map((row) => ({
    session_id: row.id,
    title: pick(row.title),
    lane_bot_handle: row.bot,
    dispatched_by_title: row.parent ? pick(row.parent) : null,
    state: row.state,
    state_source: row.line ? 'digest' : 'system',
    state_at: minsAgo(row.minutesAgo),
    line: row.line ? pick(row.line) : null,
    waits_on: row.waits ? pick(row.waits) : null,
    blocked: row.blocked === true,
    asks_open: row.asks_open ?? 0,
    under: row.under ?? [],
    under_total: row.under_total ?? (row.under?.length ?? 0),
    under_counts: row.under_counts,
    risen: row.risen === true,
  }));
}

function buildScaleAsks(lang: 'zh' | 'en'): EnvelopeRow[] {
  return [
    {
      message_id: 'ask_inbox_badge',
      session_id: 'sc_risen_wait',
      session_title: lang === 'en' ? 'Inbox unread badge writer' : '收件箱未读角标改动',
      lane_bot_handle: 'pm',
      bot_handle: null,
      dispatched_by_session_id: 'sc_inbox_lead',
      dispatched_by_title: lang === 'en' ? 'Multi-surface inbox lead' : '多端收件箱主控',
      subject:
        lang === 'en'
          ? 'Show the unread count on the Bot face or only in Inbox?'
          : '未读数放在伙伴头像上，还是只留在收件箱里？',
      expects: 'reply',
      when: 'blocked',
      created_at: minsAgo(14),
      answered_at: null,
      buttons: [],
      chosen: null,
    },
  ];
}

function makeScaleFixtures(lang: 'zh' | 'en'): WorkbenchFixtures {
  const bots = lang === 'en' ? botsEn : botsZh;
  const roster = lang === 'en' ? rosterEn : rosterZh;
  const sessions = buildScaleSessions(lang);
  const rows = buildScaleAsks(lang);
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: lang },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, total: 331, omitted: 0, truncated: false, bots, sessions },
    '/api/inbox/envelopes': { enabled: true, rows, truncated: false },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: roster,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: {},
  });
}

const desktopInbox = () => <DesktopScreen page={<InboxPage onOpenSearch={() => {}} />} />;

const PhoneInbox = phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />);
const phoneInbox = () => <PhoneInbox />;

const BOTH_THEMES: ('light' | 'dark')[] = ['light', 'dark'];
const base = {
  themes: BOTH_THEMES,
  route: '/inbox',
  status: 'shipped' as const,
  reducedMotion: true,
};

const open = ['[data-live-handle="closed"]'];

const designFrames: FrameSpec[] = frames([
  {
    ...base,
    width: 1440,
    height: 1420,
    name: 'desktop-dots',
    title: '现场（实装 · 一层与点阵）· 桌面 · 12+ 一层卡、下级点阵（含多态、黄点与超宽淡出）、浮起卡「X 派出」、331 总会话计数',
    fixtures: makeScaleFixtures('zh'),
    click: open,
    render: desktopInbox,
  },
  {
    ...base,
    width: 1440,
    height: 1420,
    name: 'desktop-dots-en',
    title: 'Board (shipped · one-level dot rows) · Desktop · EN · 12+ first-level cards, subtree dot rows with overflow fade, risen cards, 331 total',
    fixtures: makeScaleFixtures('en'),
    click: open,
    render: desktopInbox,
  },
  {
    ...base,
    width: 390,
    height: 920,
    name: 'phone-dots-go',
    title: '现场（实装 · 一层与点阵）· 手机 · 推进中 · 一层全卡配单行下级点阵（含 21 点多态与黄点）',
    fixtures: makeScaleFixtures('zh'),
    click: [...open, '[data-live-count="go"]'],
    render: phoneInbox,
  },
  {
    ...base,
    width: 390,
    height: 920,
    name: 'phone-dots-done',
    title: '现场（实装 · 一层与点阵）· 手机 · 今天完成 · 紧凑卡配单行点阵与超宽末段淡出（239 下级会话）',
    fixtures: makeScaleFixtures('zh'),
    click: [...open, '[data-live-count="done"]'],
    render: phoneInbox,
  },
  {
    ...base,
    width: 390,
    height: 920,
    name: 'phone-dots-en',
    title: 'Board (shipped · one-level dot rows) · Phone · EN · Working column with dot rows and 331 total',
    fixtures: makeScaleFixtures('en'),
    click: [...open, '[data-live-count="go"]'],
    render: phoneInbox,
  },
]);

export default designFrames;
