// Demo data for the 现场 drawings: an invented small product team (the shell's demo Bots), so the cards read
// like a real day without being anyone's. Sentences are what an asking Agent would write: each background
// line at most two phone lines, depth behind 「问它一句」 and 「看原文」.
import type { Bot } from '@/lib/bots';

import { demoBots, researchBot } from '../../shell/fixtures';

const [, cso, pm] = demoBots;
export const bots = { pm, cso } satisfies Record<string, Bot>;
export type BotKey = keyof typeof bots;
export const botList = [...demoBots, researchBot];

/** What kind of answer a question takes. `do` is something only the reader can do by hand. */
export type QType = 'one' | 'many' | 'text' | 'approve' | 'do';

/** How much the reader's answer is holding up: a session has stopped for it; it is for today; no hurry. */
export type Urgency = 'blocking' | 'today' | 'later';

export interface Option {
  id: string;
  label: string;
  /** What happens once this is chosen. */
  then?: string;
  /** A long text the option stands for (a wording); the reader may rewrite it. */
  quote?: string;
  /** A few words for it, where the answer is listed. */
  short?: string;
}

export interface Question {
  id: string;
  type: QType;
  /** The question, short enough for a collapsed row. */
  title: string;
  options?: Option[];
  /** The asker's suggestion, one line. */
  suggest?: string;
  /** A chosen wording can be rewritten. */
  rewritable?: boolean;
  placeholder?: string;
  /** May be left unanswered. */
  optional?: boolean;
  /** An approval: the one thing the Passkey signs, as from -> to. */
  change?: { what: string; where: string; from: string; to: string };
}

export interface Attachment {
  kind: 'pr' | 'doc' | 'shots' | 'vault';
  label: string;
  note?: string;
}

export interface Decision {
  id: string;
  title: string;
  by: BotKey;
  /** The dispatch chain below the Bot, when a Session it dispatched asked. */
  chain?: string[];
  /** Where the material came from, in a few words. */
  source?: string;
  /** When it was asked, where the record says. */
  asked?: string;
  urgency: Urgency;
  /** The one small line that says what the answer is holding up. */
  holds: string;
  now: string;
  why: string;
  ifNot: string;
  questions: Question[];
  attachments?: Attachment[];
}

// ---- 产品经理 --------------------------------------------------------------------------------------------

export const weekly: Decision = {
  id: 'weekly',
  title: '每周用量报告 上不上这一版',
  by: 'pm',
  source: '材料来自「发布负责人」的三轮审读',
  urgency: 'today',
  holds: '今天 · 队友在等',
  now: '队友提了一个新页面（改动 #212）：每周一早上给团队发一份用量报告。审读已过，还剩两处文案和一个界面缺陷没改。',
  why: '报告会把每个人的用量发给全团队看。上不上、首屏怎么写、谁能看明细，是你定的。',
  ifNot: '改动一直开着；我们不批准也不合并。',
  attachments: [
    { kind: 'pr', label: '改动 #212', note: '队友 · 开着' },
    { kind: 'doc', label: '三轮审读结论', note: '第 3 轮' },
    { kind: 'shots', label: '12 张截图', note: '这一版的每个状态' },
  ],
  questions: [
    {
      id: 'ship',
      type: 'one',
      title: '上不上这一版',
      suggest: '进 2.5、默认关闭',
      options: [
        { id: 'in', label: '进 2.5，默认关闭', then: '队友改完剩下几处就合；装 2.5 的团队在设置里能打开它。' },
        { id: 'next', label: '等下一个版本', then: '改动留着，2.5 不带它；队友那边我去说。' },
        { id: 'no', label: '不做', then: '关掉这个改动。' },
      ],
    },
    {
      id: 'copy',
      type: 'one',
      title: '首屏那段话写什么',
      suggest: '用加长版',
      rewritable: true,
      options: [
        {
          id: 'short',
          label: '现在这版，一句话',
          quote: '每周一早上，团队里每个人都会收到上一周的用量报告：谁用了多少、花在哪些项目上。可随时在这里关闭。',
        },
        {
          id: 'long',
          label: '加长版，多说四点',
          quote: '报告只统计用量，不含对话内容；成员能看到彼此的总量；所有者能看到每个项目的明细；数据保留 90 天。',
        },
      ],
    },
    {
      id: 'where',
      type: 'one',
      title: '谁能看到明细',
      suggest: '先只给所有者',
      options: [
        { id: 'owner', label: '只有所有者（现在的做法）', then: '成员只看到自己的那一行。' },
        { id: 'all', label: '所有成员都能看', then: '每个人都能看到别人花在哪些项目上；有人可能不愿意。' },
      ],
    },
  ],
};

/** The follow-up the reader asks on the card (「问它一句」), and what the Session answers. */
export const weeklyAsk = {
  q: '成员看不到别人的明细，是怎么验证的？',
  a: '接口先验登录、再验所有者，成员请求明细得到 403；这些都有新加的测试，第三轮审读用反例跑过。没验证过的：真实团队里的邮件送达，要等你在场时用正式账号试一次。',
};
export const askPresets = ['我没看前面，讲一下', '各选项的后果', '你建议哪个，为什么'];

export const notes: Decision = {
  id: 'notes',
  title: '2.4 的更新公告写哪几项',
  by: 'pm',
  urgency: 'later',
  holds: '不急 · 在对话里被刷走过三次',
  now: '2.4 正式版昨晚已在所有渠道发布，发布说明已上线；面向用户的那条公告还没写。',
  why: '公告以你的名义发，写哪几项是你的取舍。',
  ifNot: '不发公告，用户只能从发布说明里自己找。',
  attachments: [{ kind: 'doc', label: '2.4 发布说明', note: '已上线' }],
  questions: [
    {
      id: 'items',
      type: 'many',
      title: '写哪几项',
      suggest: '前四项',
      options: [
        { id: 'export', label: '导出：PDF、Markdown 和整本打包', short: '导出' },
        { id: 'search', label: '搜索按项目单独建索引', short: '按项目搜索' },
        { id: 'themes', label: '可选的主题从 1 个变成 12 个', short: '主题' },
        { id: 'share', label: '分享链接可以设有效期', short: '分享有效期' },
        { id: 'offline', label: '离线时也能打开最近的 20 篇', short: '离线阅读' },
        { id: 'feedback', label: '反馈入口移到帮助菜单', short: '反馈入口' },
        { id: 'restart', label: '更新后的重启提示在各端统一', short: '重启提示' },
      ],
    },
    { id: 'more', type: 'text', title: '还想加的一句话', placeholder: '可以不填', optional: true },
  ],
};

export const reindex: Decision = {
  id: 'reindex',
  title: '设置里加「单个项目手动重建索引」吗',
  by: 'pm',
  urgency: 'later',
  holds: '不急',
  now: '2.4 起，索引按项目单独建，一个项目重建不再拖慢别的项目。想手动重建，只能对全部项目点「重建」。',
  why: '这是设置里多一个按钮，属于你定的界面取舍。',
  ifNot: '维持现状。',
  questions: [
    {
      id: 'do',
      type: 'one',
      title: '做不做',
      suggest: '做',
      options: [
        { id: 'yes', label: '做', then: '每个项目旁多一个「重建索引」，一个小改动。' },
        { id: 'no', label: '不做', then: '等它自己重建，或对全部项目点「重建」。' },
      ],
    },
  ],
};

export const reviewRounds: Decision = {
  id: 'reviewRounds',
  title: '文案和界面审读也加到两轮吗',
  by: 'pm',
  asked: '今天 16:35',
  urgency: 'later',
  holds: '不急',
  now: '你下午定了安全相关的改动一律两轮审读。文案和界面审读还是一轮，我没把这两项算进去。',
  why: '审读轮数一直是你点的。',
  ifNot: '文案和界面继续一轮。',
  questions: [
    {
      id: 'rounds',
      type: 'one',
      title: '审读几轮',
      options: [
        { id: 'keep', label: '留在一轮', then: '花费不变。' },
        { id: 'up', label: '一起提到两轮', then: '每次审读更慢，标准和安全改动一致。' },
      ],
    },
  ],
};

export const signingKey: Decision = {
  id: 'signingKey',
  title: '安装包签名的密码改为保护档',
  by: 'pm',
  chain: ['发布负责人', '安装包签名'],
  urgency: 'blocking',
  holds: '安装包签名 停着等',
  now: '安装包的签名流程昨天已经整条跑通。签名密钥的密码目前在保险库的标准档。',
  why: '改为保护档后，每次用这个密码都要你的 Passkey；这一步是单向的，改了回不去。',
  ifNot: '密码留在标准档，Agent 不用你在场就能拿它给安装包签名。',
  questions: [
    {
      id: 'approve',
      type: 'approve',
      title: '把这个密码改为保护档',
      change: { what: 'INSTALLER_SIGNING_PASSWORD', where: '保险库', from: '标准档', to: '保护档' },
      options: [
        { id: 'yes', label: '批准', then: '以后每次用这个密码都要你的 Passkey；这一步改了回不去。' },
        { id: 'no', label: '不改', then: '密码留在标准档。' },
      ],
    },
  ],
};

export const storeShots: Decision = {
  id: 'storeShots',
  title: '商店页的截图用哪一组',
  by: 'pm',
  chain: ['商店上架'],
  urgency: 'later',
  holds: '不急 · 审核通过前定',
  now: '2.5 已提交商店审核，今天是第 3 天。商店页的截图两组都已做好，现在挂的是浅色那组。',
  why: '商店页是用户第一眼看到的样子，属于你定的。',
  ifNot: '继续用浅色那组。',
  questions: [
    {
      id: 'shots',
      type: 'one',
      title: '用哪一组',
      options: [
        { id: 'light', label: '浅色', then: '保持现在这组。' },
        { id: 'dark', label: '深色', then: '审核通过后换成深色那组，不用重新提交。' },
      ],
    },
  ],
};
