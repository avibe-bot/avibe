// The Sessions on 现场: an invented day for the shell's two demo Bots, in the proportions of a real busy day
// (36 Sessions: 2 waiting on the reader, 1 stuck, 5 working, 15 waiting, 13 done today). A Session's line is
// what its own self-description says it is doing. Each text is `[zh, en]`; English is for checking that the
// layout holds, not final copy.
import type { BotKey, QType } from './cases';
import type { Lang } from './copy';
import type { Phase } from './marks';

export interface Sess {
  id: string;
  title: string;
  phase: Phase;
  /** One line: what it is doing (or, when done, what came of it). */
  line: string;
  /** Whom or what it waits for. */
  waits?: string;
  /** How old its self-description is. */
  age: string;
  /** The Session that dispatched it, when that is not the Bot itself. */
  parent?: string;
  /** Open questions it has for the reader that do not stop it. */
  asks?: QType[];
  /** The reader's answer is what it has stopped for. */
  stopped?: string;
}

export interface Lane {
  bot: BotKey;
  name: string;
  /** The Bot's own conversation: what it is doing, in one line. */
  line: string;
  /** What the Bot itself has waiting on the reader, in all. */
  asks: number;
  sessions: Sess[];
}

type T = [zh: string, en: string];
interface Row {
  id: string;
  phase: Phase;
  title: T;
  line: T;
  age: T;
  waits?: T;
  parent?: T;
  stopped?: T;
  asks?: QType[];
}

const NOW: T = ['刚刚', 'just now'];
const H3: T = ['3 小时前', '3 h ago'];
const RELEASE: T = ['发布负责人', 'Release lead'];

const pm: Row[] = [
  { id: 'signing', phase: 'you', title: ['安装包签名', 'Release signing'], line: ['签名流程已整条跑通', 'Signing flow ran end to end'], stopped: ['等你把签名密码改为保护档', 'Waiting for you to move the signing password to Protected'], age: ['昨天', 'yesterday'], parent: RELEASE, asks: ['approve'] },

  { id: 'search', phase: 'go', title: ['搜索改造', 'Search rework'], line: ['索引重建到一半，还要 20 分钟', 'Index rebuild half-way, 20 min left'], age: NOW },
  { id: 'onboard', phase: 'go', title: ['新手引导', 'Onboarding'], line: ['三步引导已接上；在补空状态的文案', 'Three steps wired; writing the empty-state copy'], age: ['5 分钟前', '5 min ago'] },
  { id: 'release', phase: 'go', title: RELEASE, line: ['2.5 列车：主干比 2.4 多 7 个提交', '2.5 train: main is 7 commits ahead of 2.4'], age: NOW },
  { id: 'designer', phase: 'go', title: ['设计师', 'Designer'], line: ['在画导出页的两种排法，手机和桌面各一张', 'Drawing two layouts of the export page, phone and desktop'], age: NOW },

  { id: 'sync', phase: 'wait', title: ['设备同步', 'Device sync'], line: ['改动已推上去', 'Change pushed'], waits: ['审读和 CI', 'review and CI'], age: ['20 分钟前', '20 min ago'] },
  { id: 'rc', phase: 'wait', title: ['2.5rc1 安装包', '2.5rc1 installers'], line: ['三个平台都已打包', 'Built for three platforms'], waits: ['发布证明', 'the release proof'], age: ['1 小时前', '1 h ago'], parent: RELEASE },
  { id: 'import', phase: 'wait', title: ['数据导入', 'Data import'], line: ['解析器写完了', 'Parser written'], waits: ['样本文件', 'sample files'], age: ['2 小时前', '2 h ago'] },
  { id: 'login', phase: 'wait', title: ['登录验收', 'Sign-in acceptance'], line: ['走查脚本已备好', 'Walk script ready'], waits: ['上一个改动合入', 'the previous change to merge'], age: ['2 小时前', '2 h ago'] },
  { id: 'store', phase: 'wait', title: ['商店上架', 'Store listing'], line: ['已提交审核', 'Submitted for review'], waits: ['商店审核 · 第 3 天', 'store review · day 3'], age: H3, asks: ['one'] },
  { id: 'mail', phase: 'wait', title: ['改名邮件走查', 'Rename email walk'], line: ['三种邮件都已改好', 'All three emails updated'], waits: ['明天 10:00', 'tomorrow 10:00'], age: H3 },
  { id: 'perf', phase: 'wait', title: ['性能优化', 'Performance'], line: ['首屏快了三成', 'First paint 30% faster'], waits: ['下一个 RC', 'the next RC'], age: ['4 小时前', '4 h ago'] },
  { id: 'merge', phase: 'wait', title: ['合并助手', 'Merge helper'], line: ['今天合了 6 个', 'Merged 6 today'], waits: ['有可合的改动', 'something to merge'], age: ['4 小时前', '4 h ago'] },
  { id: 'docs', phase: 'wait', title: ['帮助文档', 'Help docs'], line: ['导出一节写完了', 'Export section written'], waits: ['截图定稿', 'final screenshots'], age: ['5 小时前', '5 h ago'] },

  { id: 'export', phase: 'done', title: ['导出页重做', 'Export page redo'], line: ['两种格式都已合入', 'Both formats merged'], age: ['1 小时前', '1 h ago'] },
  { id: 'trial', phase: 'done', title: ['提示文案试验', 'Prompt copy trial'], line: ['两种写法各试 30 次', 'Two wordings, 30 runs each'], age: ['1 小时前', '1 h ago'] },
  { id: 'reads', phase: 'done', title: ['三轮审读', 'Three review rounds'], line: ['两位审读各读一遍，问题都关了', 'Two reviewers read it; all findings closed'], age: H3, parent: RELEASE },
  { id: 'teammate', phase: 'done', title: ['队友的三个改动', 'Teammate’s three changes'], line: ['审过并合入', 'Reviewed and merged'], age: ['6 小时前', '6 h ago'] },
  { id: 'history', phase: 'done', title: ['页面历史打包', 'Page history bundling'], line: ['两个改动都已合入', 'Both changes merged'], age: ['6 小时前', '6 h ago'] },
  { id: 'image', phase: 'done', title: ['图片压缩', 'Image compression'], line: ['体积小了四成', '40% smaller'], age: ['8 小时前', '8 h ago'] },
  { id: 'qa', phase: 'done', title: ['正式包复检', 'Release re-check'], line: ['08:30 复检通过', 'Passed at 08:30'], age: ['8 小时前', '8 h ago'] },
  { id: 'drafts', phase: 'done', title: ['发布草稿', 'Release drafts'], line: ['已合入', 'Merged'], age: ['9 小时前', '9 h ago'], parent: RELEASE },
  { id: 'crash', phase: 'done', title: ['崩溃上报', 'Crash reports'], line: ['两类崩溃已归并', 'Two crash groups merged'], age: ['12 小时前', '12 h ago'] },
];

const cso: Row[] = [
  { id: 'rotate', phase: 'you', title: ['密钥轮换', 'Key rotation'], line: ['第三阶段轮换已备好', 'Phase 3 rotation is ready'], stopped: ['等你批准；今天两个时段没等到，已取消', 'Waiting for your approval; two slots today passed and were cancelled'], age: H3 },

  { id: 'drill', phase: 'stuck', title: ['隔离演练', 'Isolation drill'], line: ['五户隔离演练，连续两次被磁盘门禁拦下', 'Five-tenant drill, stopped twice by the disk gate'], waits: ['门禁规则 · 机器时段', 'gate rule · machine slot'], age: H3 },

  { id: 'verify', phase: 'go', title: ['上线核验', 'Go-live check'], line: ['新版本昨晚已上线；在核对后续合入的改动，准备下周的走查', 'New version went live last night; checking later merges, preparing next week’s walk'], age: ['40 分钟前', '40 min ago'] },

  { id: 'runner', phase: 'wait', title: ['构建机暴露面调查', 'Build runner exposure'], line: ['每日空跑已放行', 'Daily dry run cleared'], waits: ['定时采样', 'scheduled sampling'], age: ['26 分钟前', '26 min ago'] },
  { id: 'cert', phase: 'wait', title: ['证书核验', 'Certificate check'], line: ['上线前汇报', 'Report before go-live'], waits: ['周三上午', 'Wednesday morning'], age: ['26 分钟前', '26 min ago'] },
  { id: 'monitor', phase: 'wait', title: ['本机资源监控', 'Local resource monitor'], line: ['清出约 2 GB', 'Freed about 2 GB'], waits: ['资源告警', 'resource alerts'], age: ['2 小时前', '2 h ago'] },
  { id: 'ci', phase: 'wait', title: ['CI 权限收紧', 'CI permissions'], line: ['改动已备好', 'Change ready'], waits: ['周一 09:00', 'Monday 09:00'], age: H3 },
  { id: 'deps', phase: 'wait', title: ['依赖升级', 'Dependency upgrade'], line: ['两个高危已有临时规避', 'Two high findings worked around'], waits: ['上游修复版 · 已等 2 天', 'the upstream fix · 2 days'], age: H3 },
  { id: 'fleet', phase: 'wait', title: ['代理机队', 'Proxy fleet'], line: ['日检 46/46 通过', 'Daily check 46/46'], waits: ['每日核验', 'the daily check'], age: ['5 小时前', '5 h ago'], asks: ['one'] },

  { id: 'disk', phase: 'done', title: ['磁盘巡检', 'Disk patrol'], line: ['外置盘腾出 170 GB', 'Freed 170 GB on the external drive'], age: H3, asks: ['text'] },
  { id: 'gate', phase: 'done', title: ['部署门禁', 'Deploy gate'], line: ['只读检查通过，81 项测试', 'Read-only checks pass, 81 tests'], age: ['4 小时前', '4 h ago'] },
  { id: 'route', phase: 'done', title: ['路由规则', 'Routing rules'], line: ['每天 04:00 断网：规则更新改成每周一次', 'Daily 04:00 outage: rule updates now weekly'], age: ['6 小时前', '6 h ago'] },
  { id: 'secread', phase: 'done', title: ['安全审读', 'Security review'], line: ['1 个高危，作者已修', '1 high finding, fixed by the author'], age: ['8 小时前', '8 h ago'] },
];

const pick = (lang: Lang) => (text: T) => text[lang === 'en' ? 1 : 0];
const build = (rows: Row[], lang: Lang): Sess[] => {
  const t = pick(lang);
  return rows.map((row) => ({ id: row.id, phase: row.phase, title: t(row.title), line: t(row.line), age: t(row.age), waits: row.waits && t(row.waits), parent: row.parent && t(row.parent), stopped: row.stopped && t(row.stopped), asks: row.asks }));
};

export const lanes = (lang: Lang = 'zh'): Lane[] => [
  { bot: 'pm', name: pick(lang)(['产品经理', 'Product Manager']), line: pick(lang)(['2.4 已发布；在带 2.5 和新手引导', '2.4 is out; running 2.5 and onboarding']), asks: 9, sessions: build(pm, lang) },
  { bot: 'cso', name: pick(lang)(['首席安全官', 'Security Lead']), line: pick(lang)(['依赖、权限和密钥的收尾', 'Wrapping up dependencies, permissions and keys']), asks: 6, sessions: build(cso, lang) },
];

const working = (s: Sess): Sess => ({ ...s, phase: 'go', stopped: undefined, waits: undefined, asks: undefined });

/** The same day with nothing stopped for the reader, nothing stuck and nothing a Bot wants from them: the
 *  summary on a quiet day. */
export const quietLanes = (lang: Lang = 'zh'): Lane[] => lanes(lang).map((lane) => ({ ...lane, asks: 0, sessions: lane.sessions.map((s) => (s.phase === 'you' || s.phase === 'stuck' ? working(s) : s)) }));

const NORMAL_ASKS: Record<BotKey, number> = { pm: 3, cso: 1 };
const STILL_WORKING = ['export', 'trial', 'reads', 'teammate', 'history', 'gate', 'route'];

/** The same day around noon, as an ordinary day looks in the summary: one Session has stopped for the reader,
 *  nothing is stuck, the second Bot has no line at all, and some of what is done by evening is still in work. */
export const normalLanes = (lang: Lang = 'zh'): Lane[] =>
  lanes(lang).map((lane) => ({
    ...lane,
    asks: NORMAL_ASKS[lane.bot],
    sessions: lane.sessions.map((s) => ((lane.bot === 'cso' && (s.phase === 'you' || s.phase === 'stuck')) || STILL_WORKING.includes(s.id) ? working(s) : s)),
  }));

/** The same day after the reader answered one of a Bot's asks. `resumed` is a Session that had stopped for that
 *  answer: it goes back to work, so its line leaves the summary and its dot turns mint. */
export const answered = (all: Lane[], bot: BotKey, resumed?: { id: string; line: string; age: string }): Lane[] =>
  all.map((lane) =>
    lane.bot !== bot
      ? lane
      : { ...lane, asks: lane.asks - 1, sessions: lane.sessions.map((s) => (resumed && s.id === resumed.id ? { ...s, phase: 'go' as Phase, stopped: undefined, line: resumed.line, age: resumed.age } : s)) },
  );

export const PHASES: Phase[] = ['you', 'stuck', 'go', 'wait', 'done'];
export const count = (all: Lane[], phase: Phase) => all.reduce((n, lane) => n + lane.sessions.filter((s) => s.phase === phase).length, 0);
export const total = (all: Lane[]) => all.reduce((n, lane) => n + lane.sessions.length, 0);

/** A Session's whole self-description, as the panel shows it: labelled short paragraphs, its own words. */
export interface Digest {
  rows: { label: string; text: string }[];
}
export const digests: Record<string, Record<Lang, Digest>> = {
  signing: {
    zh: {
      rows: [
        { label: '在做', text: '安装包的签名流程昨天已经整条跑通。签名密钥的密码目前在保险库的标准档。' },
        { label: '停在哪', text: '等你批准把这个密码改为保护档。' },
      ],
    },
    en: {
      rows: [
        { label: 'Doing', text: 'The installer signing flow ran end to end yesterday. The signing key’s password sits in the Vault’s Standard tier.' },
        { label: 'Stopped at', text: 'Waiting for you to approve moving this password to Protected.' },
      ],
    },
  },
};
