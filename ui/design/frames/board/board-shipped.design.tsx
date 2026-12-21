// Shipped 现场 opened four-column board frames (ui/design: board/board-shipped/*).
// Renders real InboxPage + LiveBoardMount + LivePage + Board / BoardPhone backed by fixtures.api
// (`GET /api/board` and `GET /api/inbox/envelopes`) with `sessionWhiteboard: true`, opened via
// real pointer clicks on the summary's foot handle (`[data-live-handle="closed"]`).
// Light theme only: `live` tokens currently define light values only (plan §12).
import { AsksListMount, LiveBoardMount } from '@/components/board';
import { InboxPage } from '@/components/workbench/InboxPage';
import type {
  BoardBot,
  BoardPhase,
  BoardSession,
  BoardUnderCode,
  EnvelopeRow,
  SessionDispatchRow,
} from '@/lib/board';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, mainBot, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';
import { phoneShell } from '../workbench/fixtures';

const minsAgo = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const zhBots = [
  mainBot,
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('pub', '发布', '发版节奏与渠道同步', { kind: 'emoji', emoji: '📦', hue: 145 }),
  bot('ops', '运维', '机器巡检与值守', { kind: 'emoji', emoji: '🛠️', hue: 280 }),
  bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const enBots = [
  mainBot,
  bot('pm', 'Product Manager', 'Backlog and priorities', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('pub', 'Release', 'Release train and channels', { kind: 'emoji', emoji: '📦', hue: 145 }),
  bot('ops', 'Ops', 'Host checks and on-call', { kind: 'emoji', emoji: '🛠️', hue: 280 }),
  bot('cso', 'Security Lead', 'Weekly dependency and permission audits', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
];

const boardBotsZh: BoardBot[] = [
  { handle: 'pm', name: '产品经理', sentence: '2.4 已发布；在带 2.5 和新手引导' },
  { handle: 'cso', name: '首席安全官', sentence: '依赖、权限和密钥的收尾' },
];

const boardBotsEn: BoardBot[] = [
  { handle: 'pm', name: 'Product Manager', sentence: '2.4 is out; running 2.5 and onboarding' },
  { handle: 'cso', name: 'Security Lead', sentence: 'Wrapping up dependencies, permissions and keys' },
];

const boardBotsC12Zh: BoardBot[] = [
  { handle: 'pm', name: '产品经理', sentence: '2.4 已发布；在带 2.5 和新手引导' },
  { handle: 'pub', name: '发布', sentence: '今天暂无发版会话' },
  { handle: 'ops', name: '运维', sentence: '机房维护与证书提醒' },
  { handle: 'cso', name: '首席安全官', sentence: '依赖、权限和密钥的收尾' },
];

const boardBotsC12En: BoardBot[] = [
  { handle: 'pm', name: 'Product Manager', sentence: '2.4 is out; running 2.5 and onboarding' },
  { handle: 'pub', name: 'Release', sentence: 'No release sessions today' },
  { handle: 'ops', name: 'Ops', sentence: 'Host maintenance and certificate checks' },
  { handle: 'cso', name: 'Security Lead', sentence: 'Wrapping up dependencies, permissions and keys' },
];

type T = [zh: string, en: string];
interface RawSession {
  id: string;
  bot: 'pm' | 'cso' | null;
  state: BoardPhase;
  title: T;
  line: T | null;
  minutesAgo: number;
  waits?: T;
  parentId?: string;
  parent?: T;
  blocked?: boolean;
}

const RELEASE: T = ['发布负责人', 'Release lead'];

const BUSY_RAW: RawSession[] = [
  // pm: 4 go, 10 wait (signing blocked), 9 done
  { id: 'signing', bot: 'pm', state: 'wait', title: ['安装包签名', 'Release signing'], line: ['签名流程已整条跑通', 'Signing flow ran end to end'], minutesAgo: 24 * 60, parentId: 'release', parent: RELEASE, blocked: true },
  { id: 'search', bot: 'pm', state: 'go', title: ['搜索改造', 'Search rework'], line: ['索引重建到一半，还要 20 分钟', 'Index rebuild half-way, 20 min left'], minutesAgo: 0 },
  { id: 'onboard', bot: 'pm', state: 'go', title: ['新手引导', 'Onboarding'], line: ['三步引导已接上；在补空状态的文案', 'Three steps wired; writing the empty-state copy'], minutesAgo: 5 },
  { id: 'release', bot: 'pm', state: 'go', title: RELEASE, line: ['2.5 列车：主干比 2.4 多 7 个提交', '2.5 train: main is 7 commits ahead of 2.4'], minutesAgo: 0 },
  { id: 'designer', bot: 'pm', state: 'go', title: ['设计师', 'Designer'], line: ['在画导出页的两种排法，手机和桌面各一张', 'Drawing two layouts of the export page, phone and desktop'], minutesAgo: 0 },
  { id: 'sync', bot: 'pm', state: 'wait', title: ['设备同步', 'Device sync'], line: ['改动已推上去', 'Change pushed'], waits: ['审读和 CI', 'review and CI'], minutesAgo: 20 },
  { id: 'rc', bot: 'pm', state: 'wait', title: ['2.5rc1 安装包', '2.5rc1 installers'], line: ['三个平台都已打包', 'Built for three platforms'], waits: ['发布证明', 'the release proof'], minutesAgo: 60, parent: RELEASE },
  { id: 'import', bot: 'pm', state: 'wait', title: ['数据导入', 'Data import'], line: ['解析器写完了', 'Parser written'], waits: ['样本文件', 'sample files'], minutesAgo: 120 },
  { id: 'login', bot: 'pm', state: 'wait', title: ['登录验收', 'Sign-in acceptance'], line: ['走查脚本已备好', 'Walk script ready'], waits: ['上一个改动合入', 'the previous change to merge'], minutesAgo: 120 },
  { id: 'store', bot: 'pm', state: 'wait', title: ['商店上架', 'Store listing'], line: ['已提交审核', 'Submitted for review'], waits: ['商店审核 · 第 3 天', 'store review · day 3'], minutesAgo: 180 },
  { id: 'mail', bot: 'pm', state: 'wait', title: ['改名邮件走查', 'Rename email walk'], line: ['三种邮件都已改好', 'All three emails updated'], waits: ['明天 10:00', 'tomorrow 10:00'], minutesAgo: 180 },
  { id: 'perf', bot: 'pm', state: 'wait', title: ['性能优化', 'Performance'], line: ['首屏快了三成', 'First paint 30% faster'], waits: ['下一个 RC', 'the next RC'], minutesAgo: 240 },
  { id: 'merge', bot: 'pm', state: 'wait', title: ['合并助手', 'Merge helper'], line: ['今天合了 6 个', 'Merged 6 today'], waits: ['有可合的改动', 'something to merge'], minutesAgo: 240 },
  { id: 'docs', bot: 'pm', state: 'wait', title: ['帮助文档', 'Help docs'], line: ['导出一节写完了', 'Export section written'], waits: ['截图定稿', 'final screenshots'], minutesAgo: 300 },
  { id: 'export', bot: 'pm', state: 'done', title: ['导出页重做', 'Export page redo'], line: ['两种格式都已合入', 'Both formats merged'], minutesAgo: 60 },
  { id: 'trial', bot: 'pm', state: 'done', title: ['提示文案试验', 'Prompt copy trial'], line: ['两种写法各试 30 次', 'Two wordings, 30 runs each'], minutesAgo: 60 },
  { id: 'reads', bot: 'pm', state: 'done', title: ['三轮审读', 'Three review rounds'], line: ['两位审读各读一遍，问题都关了', 'Two reviewers read it; all findings closed'], minutesAgo: 180, parent: RELEASE },
  { id: 'teammate', bot: 'pm', state: 'done', title: ['队友的三个改动', 'Teammate’s three changes'], line: ['审过并合入', 'Reviewed and merged'], minutesAgo: 360 },
  { id: 'history', bot: 'pm', state: 'done', title: ['页面历史打包', 'Page history bundling'], line: ['两个改动都已合入', 'Both changes merged'], minutesAgo: 360 },
  { id: 'image', bot: 'pm', state: 'done', title: ['图片压缩', 'Image compression'], line: ['体积小了四成', '40% smaller'], minutesAgo: 480 },
  { id: 'qa', bot: 'pm', state: 'done', title: ['正式包复检', 'Release re-check'], line: ['08:30 复检通过', 'Passed at 08:30'], minutesAgo: 480 },
  { id: 'drafts', bot: 'pm', state: 'done', title: ['发布草稿', 'Release drafts'], line: ['已合入', 'Merged'], minutesAgo: 540, parent: RELEASE },
  { id: 'crash', bot: 'pm', state: 'done', title: ['崩溃上报', 'Crash reports'], line: ['两类崩溃已归并', 'Two crash groups merged'], minutesAgo: 720 },
  // cso: 1 stuck, 1 go, 7 wait (rotate blocked), 4 done
  { id: 'rotate', bot: 'cso', state: 'wait', title: ['密钥轮换', 'Key rotation'], line: ['第三阶段已备好；今天两个时段都过了，已取消', 'Phase 3 is ready; today’s two slots passed and were cancelled'], minutesAgo: 180, blocked: true },
  { id: 'drill', bot: 'cso', state: 'stuck', title: ['隔离演练', 'Isolation drill'], line: ['五户隔离演练，连续两次被磁盘门禁拦下', 'Five-tenant drill, stopped twice by the disk gate'], waits: ['门禁规则 · 机器时段', 'gate rule · machine slot'], minutesAgo: 180 },
  { id: 'verify', bot: 'cso', state: 'go', title: ['上线核验', 'Go-live check'], line: ['新版本昨晚已上线；在核对后续合入的改动，准备下周的走查', 'New version went live last night; checking later merges, preparing next week’s walk'], minutesAgo: 40 },
  { id: 'runner', bot: 'cso', state: 'wait', title: ['构建机暴露面调查', 'Build runner exposure'], line: ['每日空跑已放行', 'Daily dry run cleared'], waits: ['定时采样', 'scheduled sampling'], minutesAgo: 26 },
  { id: 'cert', bot: 'cso', state: 'wait', title: ['证书核验', 'Certificate check'], line: ['上线前汇报', 'Report before go-live'], waits: ['周三上午', 'Wednesday morning'], minutesAgo: 26 },
  { id: 'monitor', bot: 'cso', state: 'wait', title: ['本机资源监控', 'Local resource monitor'], line: ['清出约 2 GB', 'Freed about 2 GB'], waits: ['资源告警', 'resource alerts'], minutesAgo: 120 },
  { id: 'ci', bot: 'cso', state: 'wait', title: ['CI 权限收紧', 'CI permissions'], line: ['改动已备好', 'Change ready'], waits: ['周一 09:00', 'Monday 09:00'], minutesAgo: 180 },
  { id: 'deps', bot: 'cso', state: 'wait', title: ['依赖升级', 'Dependency upgrade'], line: ['两个高危已有临时规避', 'Two high findings worked around'], waits: ['上游修复版 · 已等 2 天', 'the upstream fix · 2 days'], minutesAgo: 180 },
  { id: 'fleet', bot: 'cso', state: 'wait', title: ['代理机队', 'Proxy fleet'], line: ['日检 46/46 通过', 'Daily check 46/46'], waits: ['每日核验', 'the daily check'], minutesAgo: 300 },
  { id: 'disk', bot: 'cso', state: 'done', title: ['磁盘巡检', 'Disk patrol'], line: ['外置盘腾出 170 GB', 'Freed 170 GB on the external drive'], minutesAgo: 180 },
  { id: 'gate', bot: 'cso', state: 'done', title: ['部署门禁', 'Deploy gate'], line: ['只读检查通过，81 项测试', 'Read-only checks pass, 81 tests'], minutesAgo: 240 },
  { id: 'route', bot: 'cso', state: 'done', title: ['路由规则', 'Routing rules'], line: ['每天 04:00 断网：规则更新改成每周一次', 'Daily 04:00 outage: rule updates now weekly'], minutesAgo: 360 },
  { id: 'secread', bot: 'cso', state: 'done', title: ['安全审读', 'Security review'], line: ['1 个高危，作者已修', '1 high finding, fixed by the author'], minutesAgo: 480 },
];

const OTHER_RAW: RawSession[] = [
  { id: 'other-build', bot: null, state: 'stuck', title: ['导出脚本构建失败', 'Export script build failed'], line: null, minutesAgo: 14 },
  { id: 'renew', bot: null, state: 'go', title: ['给域名续费', 'Renew the domain'], line: null, minutesAgo: 8 },
  { id: 'cdn', bot: null, state: 'wait', title: ['刷新线上 CDN 缓存', 'Purge the CDN cache'], line: null, minutesAgo: 9 },
  { id: 'paper', bot: null, state: 'done', title: ['读论文：检索增强', 'Reading: retrieval augmentation'], line: null, minutesAgo: 180 },
  { id: 'invoices', bot: null, state: 'done', title: ['整理十二月发票', 'Sort the December invoices'], line: null, minutesAgo: 180 },
];

function buildSessions(lang: 'zh' | 'en', quiet = false, includeOther = false): BoardSession[] {
  const pick = (text: T) => text[lang === 'en' ? 1 : 0];
  const quietWorking = new Set(['signing', 'rotate', 'drill']);
  const openAsksBySession = new Map<string, number>();
  const allAsks = includeOther
    ? [...(lang === 'en' ? BUSY_ASKS_EN : BUSY_ASKS_ZH), ...(lang === 'en' ? OTHER_ASKS_EN : OTHER_ASKS_ZH)]
    : lang === 'en'
      ? BUSY_ASKS_EN
      : BUSY_ASKS_ZH;
  if (!quiet) {
    for (const row of allAsks) {
      if (row.expects === 'reply' && !row.answered_at) {
        openAsksBySession.set(row.session_id, (openAsksBySession.get(row.session_id) ?? 0) + 1);
      }
    }
  }
  const source = includeOther ? [...BUSY_RAW, ...OTHER_RAW] : BUSY_RAW;
  return source.map((row) => {
    const backToWork = quiet && quietWorking.has(row.id);
    return {
      session_id: row.id,
      title: pick(row.title),
      lane_bot_handle: row.bot,
      ...(row.parentId ? { dispatched_by_session_id: row.parentId } : {}),
      dispatched_by_title: row.parent ? pick(row.parent) : null,
      state: backToWork ? 'go' : row.state,
      state_source: row.line ? 'digest' : 'system',
      state_at: minsAgo(row.minutesAgo),
      line: row.line ? pick(row.line) : null,
      waits_on: backToWork ? null : row.waits ? pick(row.waits) : null,
      blocked: backToWork ? false : row.blocked === true,
      asks_open: backToWork ? 0 : (openAsksBySession.get(row.id) ?? 0),
    };
  });
}

function askRow(
  message_id: string,
  lane_bot_handle: string | null,
  subject: string,
  minutesAgo: number,
  extra: Partial<EnvelopeRow> = {},
): EnvelopeRow {
  return {
    message_id,
    session_id: extra.session_id ?? `ses_${message_id}`,
    session_title: null,
    lane_bot_handle,
    bot_handle: extra.session_title ? null : lane_bot_handle,
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject,
    expects: 'reply',
    when: 'whenever',
    created_at: minsAgo(minutesAgo),
    answered_at: null,
    buttons: [],
    chosen: null,
    ...extra,
  };
}

const BUSY_ASKS_ZH: EnvelopeRow[] = [
  // pm: 9 reply + 1 read + 1 answered
  askRow('signing', 'pm', '安装包签名的密码改为保护档', 24 * 60, { session_id: 'signing', when: 'blocked', session_title: '安装包签名' }),
  askRow('weekly', 'pm', '每周用量报告上不上 2.5', 180, { when: 'today' }),
  askRow('notes', 'pm', '2.4 的更新公告写哪几项', 24 * 60),
  askRow('reindex', 'pm', '设置里加「单个项目手动重建索引」吗', 25 * 60, { buttons: ['做', '不做'] }),
  askRow('rounds', 'pm', '文案和界面审读也加到两轮吗', 60, { buttons: ['留在一轮', '一起提到两轮'] }),
  askRow('shots', 'pm', '商店页的截图用哪一组', 180, { session_id: 'store', session_title: '商店上架', buttons: ['浅色', '深色'] }),
  askRow('backup', 'pm', '把签名文件另存一份离线备份', 24 * 60, { session_id: 'signing', session_title: '安装包签名', buttons: ['做完了'] }),
  askRow('extkey', 'pm', '把扩展的备用密钥存进密码管理器', 25 * 60, { buttons: ['做完了'] }),
  askRow('reset', 'pm', '另一台电脑上做一次 Passkey 重置', 72 * 60, { buttons: ['做完了'] }),
  askRow('built', 'pm', '2.5rc1 三个平台都已打包，升级测试通过', 20, { session_id: 'rc', expects: 'read', session_title: '2.5rc1 安装包' }),
  askRow('relnotes', 'pm', '2.5rc1 的发布说明这样发可以吗', 26 * 60, { session_id: 'release', when: 'today', session_title: '发布负责人', answered_at: minsAgo(14 * 60) }),
  // cso: 6 reply + 2 read
  askRow('rotate', 'cso', '密钥第三阶段轮换：给一个时段', 180, { session_id: 'rotate', when: 'blocked', session_title: '密钥轮换' }),
  askRow('token', 'cso', '删掉那枚「旧部署」令牌', 24 * 60, { when: 'today', buttons: ['我已删', '先留着'] }),
  askRow('wrapup', 'cso', '权限收尾：这次做哪几步', 48 * 60),
  askRow('panel', 'cso', '代理机上的旧面板删不删', 300, { session_id: 'fleet', session_title: '代理机队', buttons: ['删除', '保留'] }),
  askRow('storekey', 'cso', '给商店签名密钥换新', 24 * 60, { buttons: ['现在换', '过审后再换'] }),
  askRow('update', 'cso', '挑个时间装系统更新（约 15 GB，要重启）', 180, { session_id: 'disk', session_title: '磁盘巡检' }),
  askRow('freed', 'cso', '外置盘腾出 170 GB', 180, { session_id: 'disk', expects: 'read', session_title: '磁盘巡检' }),
  askRow('outage', 'cso', '每天 04:00 断网的原因找到了：规则更新，已改成每周一次', 360, { session_id: 'route', expects: 'read', session_title: '路由规则' }),
];

const BUSY_ASKS_EN: EnvelopeRow[] = [
  askRow('signing', 'pm', 'Move the signing password to Protected', 24 * 60, { session_id: 'signing', when: 'blocked', session_title: 'Release signing' }),
  askRow('weekly', 'pm', 'Weekly usage report: in 2.5 or not', 180, { when: 'today' }),
  askRow('notes', 'pm', 'What the 2.4 announcement lists', 24 * 60),
  askRow('reindex', 'pm', 'Add “rebuild one project’s index” to Settings?', 25 * 60, { buttons: ['Do it', 'Skip'] }),
  askRow('rounds', 'pm', 'Two review rounds for copy and interface too?', 60, { buttons: ['Keep one', 'Two for all'] }),
  askRow('shots', 'pm', 'Which screenshots for the store page', 180, { session_id: 'store', session_title: 'Store listing', buttons: ['Light', 'Dark'] }),
  askRow('backup', 'pm', 'Keep an offline copy of the signing file', 24 * 60, { session_id: 'signing', session_title: 'Release signing', buttons: ['Done'] }),
  askRow('extkey', 'pm', 'Store the extension’s standby key in the password manager', 25 * 60, { buttons: ['Done'] }),
  askRow('reset', 'pm', 'Reset the Passkey on the other computer', 72 * 60, { buttons: ['Done'] }),
  askRow('built', 'pm', '2.5rc1 is built for three platforms; the upgrade test passed', 20, { session_id: 'rc', expects: 'read', session_title: '2.5rc1 installers' }),
  askRow('relnotes', 'pm', 'Are the 2.5rc1 release notes fine to publish?', 26 * 60, { session_id: 'release', when: 'today', session_title: 'Release lead', answered_at: minsAgo(14 * 60) }),
  askRow('rotate', 'cso', 'Key rotation, phase 3: name a slot', 180, { session_id: 'rotate', when: 'blocked', session_title: 'Key rotation' }),
  askRow('token', 'cso', 'Delete the “old deploy” token', 24 * 60, { when: 'today', buttons: ['Deleted', 'Keep it'] }),
  askRow('wrapup', 'cso', 'Permissions wrap-up: which steps this time', 48 * 60),
  askRow('panel', 'cso', 'Remove the old panel on the proxy host?', 300, { session_id: 'fleet', session_title: 'Proxy fleet', buttons: ['Remove', 'Keep'] }),
  askRow('storekey', 'cso', 'Renew the store signing key', 24 * 60, { buttons: ['Now', 'After review'] }),
  askRow('update', 'cso', 'Pick a time for the system update (15 GB, needs a restart)', 180, { session_id: 'disk', session_title: 'Disk patrol' }),
  askRow('freed', 'cso', 'Freed 170 GB on the external drive', 180, { session_id: 'disk', expects: 'read', session_title: 'Disk patrol' }),
  askRow('outage', 'cso', 'Found the daily 04:00 outage: rule updates, now weekly', 360, { session_id: 'route', expects: 'read', session_title: 'Routing rules' }),
];

const OTHER_ASKS_ZH: EnvelopeRow[] = [
  askRow('other-cdn', null, '刷新线上 CDN 缓存前要清回源吗', 21, {
    session_id: 'cdn',
    when: 'blocked',
    session_title: '刷新线上 CDN 缓存',
  }),
  askRow('other-domain', null, '主域名续费 1 年还是 3 年', 50, {
    session_id: 'renew',
    when: 'today',
    session_title: '给域名续费',
  }),
  askRow('other-invoice', null, '十二月发票归档到哪个目录', 180, {
    session_id: 'invoices',
    when: 'whenever',
    session_title: '整理十二月发票',
  }),
];

const OTHER_ASKS_EN: EnvelopeRow[] = [
  askRow('other-cdn', null, 'Purge origin cache before clearing CDN?', 21, {
    session_id: 'cdn',
    when: 'blocked',
    session_title: 'Purge the CDN cache',
  }),
  askRow('other-domain', null, 'Renew the main domain for 1 or 3 years?', 50, {
    session_id: 'renew',
    when: 'today',
    session_title: 'Renew the domain',
  }),
  askRow('other-invoice', null, 'Which folder for the December invoices?', 180, {
    session_id: 'invoices',
    when: 'whenever',
    session_title: 'Sort the December invoices',
  }),
];

const OPS_ASKS_ZH: EnvelopeRow[] = [
  askRow('ops_window', 'ops', '今晚 23:00 重启备用构建机吗', 40, { when: 'today', buttons: ['重启', '改天'] }),
  askRow('ops_backup', 'ops', '冷备份保留周期从 30 天改到 14 天吗', 120, { buttons: ['同意', '维持 30 天'] }),
  askRow('ops_dns', 'ops', '清理两条过期测试域名记录', 240),
  askRow('ops_report', 'ops', '昨晚全量备份校验通过', 300, { expects: 'read' }),
];

const OPS_ASKS_EN: EnvelopeRow[] = [
  askRow('ops_window', 'ops', 'Restart the standby build host tonight at 23:00?', 40, { when: 'today', buttons: ['Restart', 'Later'] }),
  askRow('ops_backup', 'ops', 'Trim cold backup retention from 30 days to 14?', 120, { buttons: ['Approve', 'Keep 30 days'] }),
  askRow('ops_dns', 'ops', 'Remove two stale test DNS records', 240),
  askRow('ops_report', 'ops', 'Last night’s full backup check passed', 300, { expects: 'read' }),
];

function makeDispatchRow(
  session_id: string,
  title: string,
  state: BoardPhase,
  minutesAgo: number,
  extra: Partial<SessionDispatchRow> = {},
): SessionDispatchRow {
  const under: BoardUnderCode[] = extra.under ?? [];
  const counts = { s: 0, g: 0, w: 0, d: 0 };
  for (const code of under) {
    if (code === 'b') counts.w += 1;
    else counts[code] += 1;
  }
  return {
    session_id,
    title,
    state,
    state_at: minsAgo(minutesAgo),
    line: null,
    asks_open: 0,
    blocked: false,
    under,
    under_total: extra.under_total ?? under.length,
    under_counts: extra.under_counts ?? counts,
    ...extra,
  };
}

function panelDispatchesApi(lang: 'zh' | 'en'): Record<string, unknown> {
  const pick = (zhText: string, enText: string) => (lang === 'en' ? enText : zhText);
  return {
    '/api/board/sessions/release/dispatches': {
      line: pick(
        '2.5 列车：主干比 2.4 多 7 个提交；三平台安装包构建、审读与签名并行推进',
        '2.5 train: main is 7 commits ahead of 2.4; installers, review rounds and signing running in parallel',
      ),
      finished_more: 1,
      truncated: false,
      rows: [
        makeDispatchRow('rel_cert', pick('签名证书校验', 'Signing certificate check'), 'stuck', 7 * 60),
        makeDispatchRow('rel_build', pick('三平台安装包构建', 'Three-platform installer build'), 'go', 2, {
          line: pick('macOS 与 Linux 已出包，Windows 签名队列中', 'macOS and Linux built; Windows signing queued'),
          under: ['g', 'd', 'd'],
          under_total: 3,
        }),
        makeDispatchRow('rel_notes', pick('更新公告与改动汇总', 'Release notes & changelog'), 'go', 15, {
          under: ['g', 'w', 'd', 'd', 'd', 'd', 'd', 'd', 'd', 'd'],
          under_total: 10,
        }),
        makeDispatchRow('rel_export', pick('导出页重构复查', 'Export page redo check'), 'done', 32),
        makeDispatchRow('rel_copy', pick('收件箱空态文案', 'Inbox empty-state copy'), 'done', 4 * 60),
        makeDispatchRow('rel_scan', pick('依赖安全扫描', 'Dependency security scan'), 'done', 5 * 60),
        makeDispatchRow('rel_smoke', pick('本地回归冒烟', 'Local regression smoke'), 'done', 5 * 60),
        makeDispatchRow('rel_upgrade', pick('升级路径验证', 'Upgrade path check'), 'done', 6 * 60),
      ],
    },
    '/api/board/sessions/rel_build/dispatches': {
      line: pick(
        'macOS 与 Linux 已出包，Windows 签名队列中；构建产物校验全部通过',
        'macOS and Linux installers built; Windows signing queued; artifact checksums all green',
      ),
      finished_more: 0,
      truncated: false,
      rows: [
        makeDispatchRow('rel_win', pick('Windows 签名打包', 'Windows signed package'), 'go', 2),
        makeDispatchRow('rel_mac', pick('macOS 公证与打包', 'macOS notarize & bundle'), 'done', 24),
        makeDispatchRow('rel_linux', pick('Linux 发行包校验', 'Linux package verify'), 'done', 40),
      ],
    },
    '/api/board/sessions/signing/dispatches': new Response(
      JSON.stringify({ error: 'not_found' }),
      { status: 404, headers: { 'content-type': 'application/json' } },
    ),
  };
}

function makeFixtures(lang: 'zh' | 'en', quiet = false, includeOther = false): WorkbenchFixtures {
  const bots = lang === 'en' ? boardBotsEn : boardBotsZh;
  const roster = lang === 'en' ? enBots : zhBots;
  const sessions = buildSessions(lang, quiet, includeOther);
  const baseRows = lang === 'en' ? BUSY_ASKS_EN : BUSY_ASKS_ZH;
  const otherRows = lang === 'en' ? OTHER_ASKS_EN : OTHER_ASKS_ZH;
  const rows = quiet ? [] : includeOther ? [...baseRows, ...otherRows] : baseRows;
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: lang },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, bots, sessions },
    '/api/inbox/envelopes': { enabled: true, rows, truncated: false },
    ...panelDispatchesApi(lang),
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: roster,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

const C15_EXTRA_GO_RAW: RawSession[] = [
  { id: 'c15-go-5', bot: 'pm', state: 'go', title: ['导出页动效验收', 'Export motion check'], line: ['对照设计帧核对桌面与手机过渡曲线', 'Checking desktop and phone curves against frames'], minutesAgo: 12 },
  { id: 'c15-go-6', bot: 'pm', state: 'go', title: ['多语言文案校对', 'Locale copy audit'], line: ['补齐英文字段折行与截断宽度', 'Reviewing English wrap and truncation widths'], minutesAgo: 18 },
  { id: 'c15-go-7', bot: 'pm', state: 'go', title: ['安装包增量升级', 'Delta updater'], line: ['在测 macOS 签名包差分回退', 'Testing signed macOS delta rollback'], minutesAgo: 25 },
  { id: 'c15-go-8', bot: 'pm', state: 'go', title: ['离线队列重放', 'Offline queue replay'], line: ['核对断网恢复后的消息顺序', 'Verifying message order after reconnect'], minutesAgo: 35 },
  { id: 'c15-go-9', bot: 'pm', state: 'go', title: ['快捷键引导层', 'Shortcut hints'], line: ['按平台分流 macOS 与 Windows 提示', 'Splitting macOS and Windows shortcut hints'], minutesAgo: 48 },
];

function makeC15FoldFixtures(): WorkbenchFixtures {
  const pick = (text: T) => text[0];
  // 9 cards in 推进中 (`go`) for pm (4 from BUSY_RAW + 5 extra), 0 stuck so phone lands straight on 推进中.
  const baseSessions = buildSessions('zh', false, false).filter((s) => s.state !== 'stuck');
  const extraGo: BoardSession[] = C15_EXTRA_GO_RAW.map((row) => ({
    session_id: row.id,
    title: pick(row.title),
    lane_bot_handle: row.bot,
    dispatched_by_title: null,
    state: row.state,
    state_source: 'digest',
    state_at: minsAgo(row.minutesAgo),
    line: row.line ? pick(row.line) : null,
    waits_on: null,
    blocked: false,
    asks_open: 0,
  }));
  const sessions = [...baseSessions, ...extraGo];
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: 'zh' },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, bots: boardBotsZh, sessions },
    '/api/inbox/envelopes': { enabled: true, rows: BUSY_ASKS_ZH, truncated: false },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: zhBots,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

function makeC12Fixtures(lang: 'zh' | 'en'): WorkbenchFixtures {
  const bots = lang === 'en' ? boardBotsC12En : boardBotsC12Zh;
  const roster = lang === 'en' ? enBots : zhBots;
  const sessions = buildSessions(lang, false, false);
  const baseRows = lang === 'en' ? BUSY_ASKS_EN : BUSY_ASKS_ZH;
  const opsRows = lang === 'en' ? OPS_ASKS_EN : OPS_ASKS_ZH;
  const rows = [...baseRows, ...opsRows];
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: lang },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, bots, sessions },
    '/api/inbox/envelopes': { enabled: true, rows, truncated: true },
    'POST /api/inbox/envelopes/ops_dns/dismiss': { ok: true },
    'POST /api/inbox/envelopes/ops_dns/reopen': { ok: true },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: roster,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

const tallBotsZh: BoardBot[] = [
  { handle: 'main', name: '歪比', sentence: '日常协调与收尾' },
  { handle: 'pm', name: '产品经理', sentence: '2.4 已发布；在带 2.5 和新手引导' },
  { handle: 'cso', name: '首席安全官', sentence: '依赖、权限和密钥的收尾' },
  { handle: 'auditor', name: '审计', sentence: '在审阅 3.2.15 发布清单' },
  { handle: 'observer', name: '观察', sentence: '全链路指标采样' },
  { handle: 'regression', name: '回归', sentence: '多平台回归矩阵' },
  { handle: 'release', name: '发布', sentence: '3.2.15 发版检查' },
  { handle: 'security', name: '安全', sentence: '密钥与签名巡检' },
  { handle: 'ops', name: '运维', sentence: '网关与磁盘巡检' },
];

const tallRosterZh = [
  ...zhBots.filter((b) => b.handle !== 'pub' && b.handle !== 'ops'),
  bot('auditor', '审计', '发布清单审阅', { kind: 'emoji', emoji: '📋', hue: 140 }),
  bot('observer', '观察', '异常观察', { kind: 'emoji', emoji: '🔭', hue: 260 }),
  bot('regression', '回归', '回归测试', { kind: 'emoji', emoji: '🧪', hue: 160 }),
  bot('release', '发布', '发版管理', { kind: 'emoji', emoji: '🚀', hue: 15 }),
  bot('security', '安全', '安全门禁', { kind: 'emoji', emoji: '🔐', hue: 340 }),
  bot('ops', '运维', '巡检与监控', { kind: 'emoji', emoji: '⚙️', hue: 220 }),
];

function makeTallFixtures(): WorkbenchFixtures {
  const baseSessions = buildSessions('zh', false, true);
  const extraSessions: BoardSession[] = [
    {
      session_id: 'tall-main',
      title: '晨会待办汇总',
      lane_bot_handle: 'main',
      dispatched_by_title: null,
      state: 'done',
      state_source: 'digest',
      state_at: minsAgo(25),
      line: '已整理今日优先级',
      waits_on: null,
      blocked: false,
      asks_open: 0,
    },
    {
      session_id: 'tall-auditor',
      title: '3.2.15 变更审阅',
      lane_bot_handle: 'auditor',
      dispatched_by_title: null,
      state: 'go',
      state_source: 'system',
      state_at: minsAgo(8),
      line: '核对发布清单',
      waits_on: null,
      blocked: false,
      asks_open: 0,
    },
    {
      session_id: 'tall-observer',
      title: '延迟采样巡检',
      lane_bot_handle: 'observer',
      dispatched_by_title: null,
      state: 'done',
      state_source: 'digest',
      state_at: minsAgo(18),
      line: '两次采样均正常',
      waits_on: null,
      blocked: false,
      asks_open: 0,
    },
    {
      session_id: 'tall-reg',
      title: '3.2.15 回归窗口',
      lane_bot_handle: 'regression',
      dispatched_by_title: null,
      state: 'wait',
      state_source: 'digest',
      state_at: minsAgo(12),
      line: '等待批准回归发版窗口',
      waits_on: null,
      blocked: true,
      asks_open: 1,
    },
    {
      session_id: 'tall-release',
      title: '安装包构建校验',
      lane_bot_handle: 'release',
      dispatched_by_title: null,
      state: 'go',
      state_source: 'system',
      state_at: minsAgo(6),
      line: '生成签名摘要',
      waits_on: null,
      blocked: false,
      asks_open: 0,
    },
    {
      session_id: 'tall-security',
      title: '证书与门禁核查',
      lane_bot_handle: 'security',
      dispatched_by_title: null,
      state: 'wait',
      state_source: 'digest',
      state_at: minsAgo(14),
      line: '等外部扫描回执',
      waits_on: '扫描服务',
      blocked: false,
      asks_open: 0,
    },
    {
      session_id: 'tall-ops',
      title: '外置盘巡检',
      lane_bot_handle: 'ops',
      dispatched_by_title: null,
      state: 'go',
      state_source: 'system',
      state_at: minsAgo(4),
      line: null,
      waits_on: null,
      blocked: false,
      asks_open: 0,
    },
  ];
  const extraAsks: EnvelopeRow[] = [
    askRow('tall-reg-ask', 'regression', '是否批准 3.2.15 回归发版窗口？', 15, {
      session_id: 'tall-reg',
      when: 'blocked',
      session_title: '3.2.15 回归窗口',
    }),
    askRow('tall-obs-read', 'observer', '已完成今日两次采样', 35, {
      session_id: 'ses_observer',
      expects: 'read',
      answered_at: minsAgo(20),
    }),
  ];
  const api: Record<string, unknown> = {
    ...agentsApi,
    ...vaultApi({ grants: [], requests: [] }),
    '/api/devices/requests/pending': { requests: [], current_device_id: null },
    '/api/config': { ...settingsConfig, language: 'zh' },
    '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
    '/api/board': { enabled: true, bots: tallBotsZh, sessions: [...baseSessions, ...extraSessions] },
    '/api/inbox/envelopes': { enabled: true, rows: [...BUSY_ASKS_ZH, ...OTHER_ASKS_ZH, ...extraAsks], truncated: false },
  };
  return vaultFixtures(api, {
    sessionWhiteboard: true,
    bots: tallRosterZh,
    botStatus: { ses_pm: 'running' },
    inboxSessions: teamInbox,
    unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
  });
}

const desktopOver = (node: React.ReactNode) => () => (
  <div className="relative h-full">
    <DesktopScreen page={<InboxPage onOpenSearch={() => {}} />} />
    {node}
  </div>
);

const phoneOver = (node: React.ReactNode) => {
  const Phone = phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />);
  return () => (
    <div className="relative h-full overflow-hidden">
      <Phone />
      {node}
    </div>
  );
};
const desktopInbox = () => <DesktopScreen page={<InboxPage onOpenSearch={() => {}} />} />;
const PhoneInbox = phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />);
const phoneInbox = () => <PhoneInbox />;
const desktopStandaloneOpen = () => (
  <div className="page-glow-console h-full overflow-hidden px-10 py-8 text-foreground">
    <LiveBoardMount open onOpenChange={() => {}} phone={false} still />
  </div>
);

const base = {
  themes: ['light'] as ('light' | 'dark')[],
  route: '/inbox',
  status: 'shipped' as const,
  reducedMotion: true,
};
const D = { ...base, width: 1440, height: 1000 };
const P = { ...base, width: 390, height: 844 };

const BOTH_THEMES: ('light' | 'dark')[] = ['light', 'dark'];
const D_OTHER = { ...base, themes: BOTH_THEMES, width: 1440, height: 1240 };
const P_OTHER = { ...base, themes: BOTH_THEMES, width: 390, height: 960 };

const designFrames: FrameSpec[] = frames([
  {
    ...D,
    name: 'desktop',
    title: '现场（实装）· 桌面 · 忙的一天 · 展开后的四列看板：浮着的一条列头玻璃、泳道玻璃、停着等你的会话在「等待中」最前（黄点、实卡、找你），退后两列每条泳道最多 5 张',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...D,
    name: 'desktop-quiet',
    title: '现场（实装）· 桌面 · 没有事找你 · 展开后的四列看板：卡住为 0 灰显，泳道无「N 件找你」',
    fixtures: makeFixtures('zh', true),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...base,
    width: 840,
    height: 900,
    name: 'desktop-narrow',
    title: '现场（实装）· 窄桌面（840 px 含侧栏）· 容器宽小于 880 px 时切为条带加单列（列宽上限 448 px），侧栏保留，不挤扁四列',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...D,
    name: 'desktop-en',
    title: '现场（实装）· 桌面 · 英文 · 展开后的四列看板',
    fixtures: makeFixtures('en', false),
    render: desktopStandaloneOpen,
  },
  {
    ...P,
    name: 'phone',
    title: '现场（实装）· 手机 · 忙的一天 · 全屏覆盖顶栏与底栏，顶上一条四列计数与点阵，默认落在第一列有卡的「卡住」，右边露出「推进中」',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P,
    name: 'phone-wait',
    title: '现场（实装）· 手机 · 切到「等待中」：停着等你的黄点实卡在最前，其余两行卡写等谁，右边露出「今天完成」',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-count="wait"]'],
    render: phoneInbox,
  },
  {
    ...P,
    name: 'phone-quiet',
    title: '现场（实装）· 手机 · 没有事找你 · 卡住为 0，自动落在第一列有卡的「推进中」',
    fixtures: makeFixtures('zh', true),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P,
    name: 'phone-en',
    title: '现场（实装）· 手机 · 英文 · 四列全屏看板',
    fixtures: makeFixtures('en', false),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...D,
    name: 'desktop-closed',
    title: '现场（实装）· 桌面 · 展开后再点底部「收起」收回摘要，无残余内联样式',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-handle="open"]'],
    render: desktopInbox,
  },
  {
    ...P,
    name: 'phone-closed',
    title: '现场（实装）· 手机 · 展开后再点底部「收起」收回摘要，恢复收件箱顶栏与底栏',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-handle="open"]'],
    render: phoneInbox,
  },
  {
    ...D,
    name: 'desktop-open-press',
    title: '现场（实装）· 桌面 · 展开态下按住底部「收起」玻璃胶囊准备收回',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]'],
    press: '[data-live-handle="open"]',
    render: desktopInbox,
  },
  {
    ...P,
    name: 'phone-open-press',
    title: '现场（实装）· 手机 · 展开态下按住底部「收起」玻璃胶囊准备上推收回',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]'],
    press: '[data-live-handle="open"]',
    render: phoneInbox,
  },
  {
    ...D_OTHER,
    name: 'desktop-other',
    title: '现场（实装）· 桌面 · 含「其他会话」末条泳道：无头像、无那句话、30 px/28 px 对齐占位、卡住计数含失败项目会话',
    fixtures: makeFixtures('zh', false, true),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...D_OTHER,
    name: 'desktop-other-en',
    title: '现场（实装）· 桌面 · 英文 · 含 Other Sessions 末条泳道',
    fixtures: makeFixtures('en', false, true),
    render: desktopStandaloneOpen,
  },
  {
    ...P_OTHER,
    name: 'phone-other',
    title: '现场（实装）· 手机 · 含「其他会话」泳道：卡住列计数 2，末组为「其他会话」（左缘对齐、无占位）',
    fixtures: makeFixtures('zh', false, true),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    name: 'phone-other-en',
    title: '现场（实装）· 手机 · 英文 · 含 Other Sessions 泳道',
    fixtures: makeFixtures('en', false, true),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...D_OTHER,
    height: 1020,
    name: 'glance-other',
    title: '现场（实装）· 摘要 · 桌面 · 含「其他会话」末条：30 px 占位对齐伙伴名、固定点列、两条找你与「还有 1 件」',
    fixtures: makeFixtures('zh', false, true),
    render: desktopInbox,
  },
  {
    ...D_OTHER,
    height: 1020,
    name: 'glance-other-en',
    title: '现场（实装）· 摘要 · 桌面 · 英文 · 含 Other Sessions 末条',
    fixtures: makeFixtures('en', false, true),
    render: desktopInbox,
  },
  {
    ...P_OTHER,
    height: 1060,
    name: 'glance-other-phone',
    title: '现场（实装）· 摘要 · 手机 · 含「其他会话」末条：无占位左缘对齐、点阵、两条找你与「还有 1 件」',
    fixtures: makeFixtures('zh', false, true),
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 1060,
    name: 'glance-other-phone-en',
    title: '现场（实装）· 摘要 · 手机 · 英文 · 含 Other Sessions 末条',
    fixtures: makeFixtures('en', false, true),
    render: phoneInbox,
  },
  // C12: summary omits idle Bot (发布), board keeps all lanes in order, phone heads only where a Bot has a card (ask-only Bot 运维 once in 等待中), and truncated counts (+) + list notice.
  {
    ...D_OTHER,
    height: 1060,
    name: 'glance-c12',
    title: '现场（实装）· 摘要 · 桌面 · 闲置伙伴（发布）不出现，仅找你伙伴（运维）保留，截断计数带加号（还有 7+ 件）',
    fixtures: makeC12Fixtures('zh'),
    render: desktopInbox,
  },
  {
    ...D_OTHER,
    height: 1060,
    name: 'glance-c12-en',
    title: '现场（实装）· 摘要 · 桌面 · 英文 · 省略闲置伙伴与截断计数加号',
    fixtures: makeC12Fixtures('en'),
    render: desktopInbox,
  },
  {
    ...P_OTHER,
    height: 1120,
    name: 'glance-c12-phone',
    title: '现场（实装）· 摘要 · 手机 · 省略闲置伙伴（发布）、保留仅找你伙伴（运维）与截断加号',
    fixtures: makeC12Fixtures('zh'),
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 1120,
    name: 'glance-c12-phone-en',
    title: '现场（实装）· 摘要 · 手机 · 英文 · 省略闲置伙伴与截断加号',
    fixtures: makeC12Fixtures('en'),
    render: phoneInbox,
  },
  {
    ...D_OTHER,
    height: 1320,
    name: 'desktop-c12',
    title: '现场（实装）· 看板 · 桌面 · 闲置伙伴（发布）仍按原序保留为单头泳道，找你计数带加号（9+ 件找你 / 3+ 件找你）',
    fixtures: makeC12Fixtures('zh'),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...D_OTHER,
    height: 1320,
    name: 'desktop-c12-en',
    title: '现场（实装）· 看板 · 桌面 · 英文 · 全泳道保序与截断加号（9+ for you / 3+ for you）',
    fixtures: makeC12Fixtures('en'),
    render: desktopStandaloneOpen,
  },
  {
    ...P_OTHER,
    height: 844,
    name: 'phone-c12',
    title: '现场（实装）· 看板 · 手机 · 卡住列只显示有卡的伙伴（首席安全官 6+ 件找你），列内容与计数一致',
    fixtures: makeC12Fixtures('zh'),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 844,
    name: 'phone-c12-en',
    title: '现场（实装）· 看板 · 手机 · 英文 · Stuck 列只显示有卡的伙伴',
    fixtures: makeC12Fixtures('en'),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 980,
    name: 'phone-c12-wait',
    title: '现场（实装）· 看板 · 手机 · 等待中列：无今日会话但有找你的伙伴（运维 3+ 件找你）按原序单次出现',
    fixtures: makeC12Fixtures('zh'),
    click: ['[data-live-handle="closed"]', '[data-live-count="wait"]'],
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 980,
    name: 'phone-c12-wait-en',
    title: '现场（实装）· 看板 · 手机 · 英文 · Waiting 列中仅找你伙伴按原序单次出现',
    fixtures: makeC12Fixtures('en'),
    click: ['[data-live-handle="closed"]', '[data-live-count="wait"]'],
    render: phoneInbox,
  },
  {
    ...D_OTHER,
    height: 900,
    name: 'asks-truncated',
    title: '现场（实装）· 找你清单 · 桌面 · 截断列表末尾「更早的没有列出」位于底部撤销行上方',
    fixtures: makeC12Fixtures('zh'),
    click: ['[data-ask-id="ops_dns"] button[aria-label="{t:live.asks.clear}"]'],
    render: desktopOver(
      <AsksListMount botHandle="ops" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...D_OTHER,
    height: 900,
    name: 'asks-truncated-en',
    title: '现场（实装）· 找你清单 · 桌面 · 英文 · 截断提示 Earlier ones are not listed 位于撤销行上方',
    fixtures: makeC12Fixtures('en'),
    click: ['[data-ask-id="ops_dns"] button[aria-label="{t:live.asks.clear}"]'],
    render: desktopOver(
      <AsksListMount botHandle="ops" enabled surface="popover" className="absolute right-46 top-28 z-40" />,
    ),
  },
  {
    ...P_OTHER,
    height: 844,
    name: 'asks-truncated-phone',
    title: '现场（实装）· 找你清单 · 手机 · 截断提示「更早的没有列出」位于底部撤销行上方',
    fixtures: makeC12Fixtures('zh'),
    click: ['[data-ask-id="ops_dns"] button[aria-label="{t:live.asks.clear}"]'],
    render: phoneOver(<AsksListMount botHandle="ops" enabled surface="sheet" />),
  },
  {
    ...P_OTHER,
    height: 844,
    name: 'asks-truncated-phone-en',
    title: '现场（实装）· 找你清单 · 手机 · 英文 · 截断提示位于底部撤销行上方',
    fixtures: makeC12Fixtures('en'),
    click: ['[data-ask-id="ops_dns"] button[aria-label="{t:live.asks.clear}"]'],
    render: phoneOver(<AsksListMount botHandle="ops" enabled surface="sheet" />),
  },
  {
    ...base,
    width: 1440,
    height: 900,
    name: 'desktop-tall',
    title: '现场（实装）· 桌面 · 9 位伙伴 + 其他会话（摘要高于 900 px 视口）',
    fixtures: makeTallFixtures(),
    render: desktopInbox,
  },
  {
    ...base,
    width: 390,
    height: 844,
    name: 'phone-tall',
    title: '现场（实装）· 手机 · 9 位伙伴 + 其他会话（摘要高于 844 px 视口）',
    fixtures: makeTallFixtures(),
    render: phoneInbox,
  },
  // C15: fold at 5 in every column (including 卡住 / 推进中), on both desktop and phone; head counts & strip dots count all cards.
  {
    ...D_OTHER,
    height: 1260,
    name: 'desktop-c15-fold',
    title: '现场（实装）· 看板 · 桌面 · 推进中 9 张卡按 5 张折叠并显示「还有 4」，列头计数仍为全部 10 张',
    fixtures: makeC15FoldFixtures(),
    click: ['[data-live-handle="closed"]'],
    render: desktopInbox,
  },
  {
    ...P_OTHER,
    height: 960,
    name: 'phone-c15-fold',
    title: '现场（实装）· 看板 · 手机 · 推进中 9 张卡按 5 张折叠并显示「还有 4」，顶条计数 10 与全部圆点保留',
    fixtures: makeC15FoldFixtures(),
    click: ['[data-live-handle="closed"]'],
    render: phoneInbox,
  },
  {
    ...P_OTHER,
    height: 1420,
    name: 'phone-c15-unfolded',
    title: '现场（实装）· 看板 · 手机 · 点「还有 4」就地展开推进中全部 9 张卡，底部变为「收起」',
    fixtures: makeC15FoldFixtures(),
    click: ['[data-live-handle="closed"]', '[data-board-more="pm:go"]'],
    render: phoneInbox,
  },
  {
    ...D,
    themes: BOTH_THEMES,
    name: 'panel-desktop',
    title: '现场（实装）· 会话面板 · 桌面 · 点开「发布负责人」卡：右侧浮层玻璃面板（不挤看板）、卡上薄荷色描边、在做、它派出的（卡住/推进中在前，最近 5 条已完成与「还有 1」）、底部「去它的对话」',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-card="release"]'],
    render: desktopInbox,
  },
  {
    ...D,
    themes: BOTH_THEMES,
    name: 'panel-desktop-en',
    title: '现场（实装）· 会话面板 · 桌面 · 英文 · 点开 Release lead 卡：右侧玻璃面板与 It started 列表',
    fixtures: makeFixtures('en', false),
    click: ['[data-live-handle="closed"]', '[data-live-card="release"]'],
    render: desktopInbox,
  },
  {
    ...D,
    themes: BOTH_THEMES,
    name: 'panel-desktop-child',
    title: '现场（实装）· 会话面板 · 桌面 · 点开「它派出的」子行：同一面板切到该会话，顶行「产品经理 › 发布负责人」可点回上级',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-card="release"]', '[data-live-dispatch-row="rel_build"]'],
    render: desktopInbox,
  },
  {
    ...D,
    themes: BOTH_THEMES,
    name: 'panel-desktop-ask',
    title: '现场（实装）· 会话面板 · 桌面 · 点开停着等你的「安装包签名」：顶行上级链接、黄点状态、找你那一行，dispatches 404 时仅展示文案与「去它的对话」',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-card="signing"]'],
    render: desktopInbox,
  },
  {
    ...P,
    themes: BOTH_THEMES,
    name: 'panel-phone',
    title: '现场（实装）· 会话面板 · 手机 · 底部弹层（无自身模糊，背景遮罩模糊，最高 5/6 屏，内容可滚，「去它的对话」固定在底）',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-count="go"]', '[data-live-card="release"]'],
    render: phoneInbox,
  },
  {
    ...P,
    themes: BOTH_THEMES,
    name: 'panel-phone-child',
    title: '现场（实装）· 会话面板 · 手机 · 在弹层里点开一行：同一弹层切换内容与高度，顶行上级会话名带细下划线可点回',
    fixtures: makeFixtures('zh', false),
    click: ['[data-live-handle="closed"]', '[data-live-count="go"]', '[data-live-card="release"]', '[data-live-dispatch-row="rel_build"]'],
    render: phoneInbox,
  },
  {
    ...P,
    themes: BOTH_THEMES,
    name: 'panel-phone-en',
    title: '现场（实装）· 会话面板 · 手机 · 英文 · 底部弹层',
    fixtures: makeFixtures('en', false),
    click: ['[data-live-handle="closed"]', '[data-live-count="go"]', '[data-live-card="release"]'],
    render: phoneInbox,
  },
]);

export default designFrames;
