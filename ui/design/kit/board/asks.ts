// 找你: what waits on the reader. Every ask is a message that carries an envelope, written by its author: one
// line that stands alone (the subject), whether a reply is wanted or it is only worth a look, and whether the
// author's own work has stopped for it (blocked), it is for today, or there is no hurry. So "a Session that
// waits for you" is not a second kind of thing: it is an ask whose `when` is blocked.
// Only two people close an ask: its author (a later message) and the reader (clearing the row; opening one
// that only wants a look). A reply or a tapped button is a fact on the row, not a closure: such a row stays
// listed, last, until its author closes it.
// One kind of row is not a message: a request to the Vault that waits for the reader's approval (`vault`).
// The system lists it from the request itself, under 停着等, and it leaves when the request is approved,
// denied or expires; nobody clears it. Its Session need not have stopped, so it does not mark the Session.
// Invented for the shell's two demo Bots: 9 and 6 asks, as on a real busy day. Each text is `[zh, en]`;
// English is for checking that the layout holds, not final copy.
import type { BotKey } from './cases';
import { type Lang, t as copy } from './copy';

export type When = 'blocked' | 'today' | 'whenever';
/** Where a row stands in the list: by how pressing it is, then the ones only worth a look, then the ones
 *  the reader has replied to. */
export type Tier = When | 'read' | 'answered';
export const TIERS: Tier[] = ['blocked', 'today', 'whenever', 'read', 'answered'];

/** A request to the Vault that waits for the reader. */
export interface VaultAsk {
  type: 'access' | 'sign' | 'delete' | 'provision';
  /** The secret's name. A summary of a signing request may withhold it. */
  name: string | null;
  /** Approving it takes the reader's Passkey. */
  passkey: boolean;
  /** How long until it expires. */
  left: string;
}

export interface Ask {
  id: string;
  /** The Bot in whose lane its Session is; null when it is in no Bot's (a Session of no Bot, the command line). */
  bot: BotKey | null;
  /** The Session that wrote it, when it has a card on the board. */
  session?: string;
  /** Who raised it: the Session's title. Left out when the Bot itself did. */
  by?: string;
  subject: string;
  expects: 'reply' | 'read';
  when: When;
  age: string;
  /** The buttons the message itself carries. */
  buttons?: string[];
  /** The reader replied to it (a tapped button, or a reply bound to the message); its author has not closed it. */
  answered?: { at: string; text?: string };
  /** It belongs to the 2.5 release (the page of one matter). */
  matter?: boolean;
  /** It is a request to the Vault, not a message. */
  vault?: VaultAsk;
}

type T = [zh: string, en: string];
interface Row {
  id: string;
  bot: BotKey | null;
  when: When;
  subject: T;
  age: T;
  expects?: 'read';
  session?: string;
  by?: T;
  buttons?: T[];
  answered?: { at: T; text?: T };
  matter?: boolean;
}

const YESTERDAY: T = ['昨天', 'yesterday'];
const H3: T = ['3 小时前', '3 h ago'];
const DONE: T = ['做完了', 'Done'];
const SIGNING: T = ['安装包签名', 'Release signing'];
const DISK: T = ['磁盘巡检', 'Disk patrol'];

const ROWS: Row[] = [
  // ---- 产品经理: 9 ----
  { id: 'signing', bot: 'pm', when: 'blocked', subject: ['安装包签名的密码改为保护档', 'Move the signing password to Protected'], age: YESTERDAY, session: 'signing', by: SIGNING, matter: true },
  { id: 'weekly', bot: 'pm', when: 'today', subject: ['每周用量报告上不上 2.5', 'Weekly usage report: in 2.5 or not'], age: H3, matter: true },
  { id: 'notes', bot: 'pm', when: 'whenever', subject: ['2.4 的更新公告写哪几项', 'What the 2.4 announcement lists'], age: YESTERDAY },
  { id: 'reindex', bot: 'pm', when: 'whenever', subject: ['设置里加「单个项目手动重建索引」吗', 'Add “rebuild one project’s index” to Settings?'], age: YESTERDAY, buttons: [['做', 'Do it'], ['不做', 'Skip']] },
  { id: 'rounds', bot: 'pm', when: 'whenever', subject: ['文案和界面审读也加到两轮吗', 'Two review rounds for copy and interface too?'], age: ['1 小时前', '1 h ago'], buttons: [['留在一轮', 'Keep one'], ['一起提到两轮', 'Two for all']] },
  { id: 'shots', bot: 'pm', when: 'whenever', subject: ['商店页的截图用哪一组', 'Which screenshots for the store page'], age: H3, session: 'store', by: ['商店上架', 'Store listing'], buttons: [['浅色', 'Light'], ['深色', 'Dark']], matter: true },
  { id: 'backup', bot: 'pm', when: 'whenever', subject: ['把签名文件另存一份离线备份', 'Keep an offline copy of the signing file'], age: YESTERDAY, by: SIGNING, buttons: [DONE], matter: true },
  { id: 'extkey', bot: 'pm', when: 'whenever', subject: ['把扩展的备用密钥存进密码管理器', 'Store the extension’s standby key in the password manager'], age: YESTERDAY, buttons: [DONE] },
  { id: 'reset', bot: 'pm', when: 'whenever', subject: ['另一台电脑上做一次 Passkey 重置', 'Reset the Passkey on the other computer'], age: ['3 天前', '3 days ago'], buttons: [DONE] },
  // ---- 首席安全官: 6 ----
  { id: 'rotate', bot: 'cso', when: 'blocked', subject: ['密钥第三阶段轮换：给一个时段', 'Key rotation, phase 3: name a slot'], age: H3, session: 'rotate', by: ['密钥轮换', 'Key rotation'] },
  { id: 'token', bot: 'cso', when: 'today', subject: ['删掉那枚「旧部署」令牌', 'Delete the “old deploy” token'], age: YESTERDAY, buttons: [['我已删', 'Deleted'], ['先留着', 'Keep it']] },
  { id: 'wrapup', bot: 'cso', when: 'whenever', subject: ['权限收尾：这次做哪几步', 'Permissions wrap-up: which steps this time'], age: ['2 天前', '2 days ago'] },
  { id: 'panel', bot: 'cso', when: 'whenever', subject: ['代理机上的旧面板删不删', 'Remove the old panel on the proxy host?'], age: ['5 小时前', '5 h ago'], session: 'fleet', by: ['代理机队', 'Proxy fleet'], buttons: [['删除', 'Remove'], ['保留', 'Keep']] },
  { id: 'storekey', bot: 'cso', when: 'whenever', subject: ['给商店签名密钥换新', 'Renew the store signing key'], age: YESTERDAY, buttons: [['现在换', 'Now'], ['过审后再换', 'After review']] },
  { id: 'update', bot: 'cso', when: 'whenever', subject: ['挑个时间装系统更新（约 15 GB，要重启）', 'Pick a time for the system update (15 GB, needs a restart)'], age: H3, session: 'disk', by: DISK },
  // ---- only worth a look ----
  { id: 'built', bot: 'pm', when: 'whenever', expects: 'read', subject: ['2.5rc1 三个平台都已打包，升级测试通过', '2.5rc1 is built for three platforms; the upgrade test passed'], age: ['20 分钟前', '20 min ago'], session: 'rc', by: ['2.5rc1 安装包', '2.5rc1 installers'], matter: true },
  { id: 'freed', bot: 'cso', when: 'whenever', expects: 'read', subject: ['外置盘腾出 170 GB', 'Freed 170 GB on the external drive'], age: H3, session: 'disk', by: DISK },
  { id: 'outage', bot: 'cso', when: 'whenever', expects: 'read', subject: ['每天 04:00 断网的原因找到了：规则更新，已改成每周一次', 'Found the daily 04:00 outage: rule updates, now weekly'], age: ['6 小时前', '6 h ago'], session: 'route', by: ['路由规则', 'Routing rules'] },
  // ---- replied to, not yet closed by its author ----
  { id: 'relnotes', bot: 'pm', when: 'today', subject: ['2.5rc1 的发布说明这样发可以吗', 'Are the 2.5rc1 release notes fine to publish?'], age: YESTERDAY, by: ['发布负责人', 'Release lead'], answered: { at: ['昨天 18:03', 'yesterday 18:03'] }, matter: true },
];

/** The asks of the busy day. */
export const asks = (lang: Lang = 'zh'): Ask[] => {
  const t = (text: T) => text[lang === 'en' ? 1 : 0];
  return ROWS.map((row) => ({
    id: row.id,
    bot: row.bot,
    when: row.when,
    expects: row.expects ?? 'reply',
    subject: t(row.subject),
    age: t(row.age),
    session: row.session,
    by: row.by && t(row.by),
    buttons: row.buttons?.map(t),
    answered: row.answered && { at: t(row.answered.at), text: row.answered.text && t(row.answered.text) },
    matter: row.matter,
  }));
};

interface VaultRow {
  id: string;
  bot: BotKey | null;
  type: VaultAsk['type'];
  name: string | null;
  passkey?: boolean;
  left: T;
  session?: string;
  by: T;
}

const MIN28: T = ['28 分钟', '28 min'];
const VAULT: VaultRow[] = [
  { id: 'v-upload', bot: 'pm', type: 'access', name: 'STORE_UPLOAD_KEY', passkey: true, left: MIN28, session: 'store', by: ['商店上架', 'Store listing'] },
  { id: 'v-sign', bot: 'cso', type: 'sign', name: 'RELEASE_SIGNING_KEY', left: ['12 分钟', '12 min'], session: 'rotate', by: ['密钥轮换', 'Key rotation'] },
  { id: 'v-btc', bot: 'cso', type: 'sign', name: null, passkey: true, left: ['25 分钟', '25 min'], by: ['冷钱包对账', 'Cold wallet check'] },
  { id: 'v-fill', bot: 'cso', type: 'provision', name: 'STORE_SIGNING_KEY_NEW', left: ['6 天', '6 days'], session: 'rotate', by: ['密钥轮换', 'Key rotation'] },
  { id: 'v-cdn', bot: null, type: 'access', name: 'CLOUDFLARE_API_TOKEN', left: ['21 分钟', '21 min'], session: 'cdn', by: ['刷新线上 CDN 缓存', 'Purge the CDN cache'] },
];

/** The busy day with requests to the Vault waiting as well: one for the first Bot, three for the second, and
 *  one from a Session of no Bot. They are the newest in 停着等, so they lead it. `only` keeps some of them. */
export const withVault = (lang: Lang = 'zh', only?: string[]): Ask[] => {
  const t = (text: T) => text[lang === 'en' ? 1 : 0];
  const requests = VAULT.filter((row) => !only || only.includes(row.id)).map((row): Ask => {
    const vault = { type: row.type, name: row.name, passkey: row.passkey ?? false, left: t(row.left) };
    const subject = row.name === null ? copy(lang, 'live.vault.unnamed') : `${copy(lang, `live.vault.${row.type}`)} · ${row.name}`;
    return { id: row.id, bot: row.bot, when: 'blocked', expects: 'reply', subject, age: '', session: row.session, by: t(row.by), vault };
  });
  return [...requests, ...asks(lang)];
};

/** Two asks whose buttons do not fit beside their words, and one whose buttons do. */
export const manyButtons = (lang: Lang = 'zh'): Ask[] => {
  const t = (text: T) => text[lang === 'en' ? 1 : 0];
  const rows: Row[] = [
    { id: 'rollout', bot: 'pm', when: 'blocked', subject: ['这次灰度发布先放哪几个平台', 'Which platforms go into the first staged rollout'], age: ['45 分钟前', '45 min ago'], by: ['发布负责人', 'Release lead'], buttons: [['macOS', 'macOS'], ['Windows', 'Windows'], ['iOS TestFlight', 'iOS TestFlight'], ['全平台一起发', 'All platforms']] },
    { id: 'window', bot: 'pm', when: 'today', subject: ['密钥轮换窗口要不要顺延到周一上午', 'Move the key rotation window to Monday morning?'], age: ['2 小时前', '2 h ago'], by: ['密钥轮换', 'Key rotation'], buttons: [['按原计划今晚 22:00 切，不等周一', 'Keep tonight at 22:00 and do not wait for Monday'], ['顺延到周一', 'Move to Monday']] },
    { id: 'shots', bot: 'pm', when: 'whenever', subject: ['商店页的截图用哪一组', 'Which screenshots for the store page'], age: H3, by: ['商店上架', 'Store listing'], buttons: [['浅色', 'Light'], ['深色', 'Dark']] },
  ];
  return rows.map((row) => ({ id: row.id, bot: row.bot, when: row.when, expects: 'reply', subject: t(row.subject), age: t(row.age), by: row.by && t(row.by), buttons: row.buttons?.map(t) }));
};

const NORMAL = ['signing', 'weekly', 'notes', 'wrapup', 'outage'];
/** The same day around noon: three for one Bot, one for the other, one to look at. */
export const normalAsks = (lang: Lang = 'zh') => asks(lang).filter((ask) => NORMAL.includes(ask.id));

export const tierOf = (ask: Ask): Tier => (ask.answered ? 'answered' : ask.expects === 'read' ? 'read' : ask.when);

/** What is listed, most pressing first; `bot` keeps one Bot's, and null what is in no Bot's lane. */
export const listed = (all: Ask[], bot?: BotKey | null): Ask[] =>
  all
    .filter((ask) => bot === undefined || ask.bot === bot)
    .map((ask, index) => ({ ask, index }))
    .sort((a, b) => TIERS.indexOf(tierOf(a.ask)) - TIERS.indexOf(tierOf(b.ask)) || a.index - b.index)
    .map(({ ask }) => ask);

/** On a desktop a row's buttons sit beside its words unless there are more than two of them or their labels
 *  are long; then they go under the words, as they always do on a phone. */
export const stacked = (buttons: string[] = []) => buttons.length > 2 || buttons.some((label) => label.length > 14) || buttons.join('').length > 22;

/** What still wants a reply from the reader. Only these are counted (N 件找你, 还有 N 件). */
export const open = (all: Ask[]) => all.filter((ask) => ask.expects === 'reply' && !ask.answered);
export const count = (all: Ask[], tier: Tier) => all.filter((ask) => tierOf(ask) === tier).length;

/** The same asks after the reader tapped one of an ask's buttons (`text`) or sent a reply bound to it: it is
 *  a fact on the row, not a closure. */
export const replied = (all: Ask[], id: string, text: string | undefined, at: string): Ask[] => all.map((ask) => (ask.id === id ? { ...ask, answered: { at, text } } : ask));
/** The same asks after the reader cleared one. */
export const cleared = (all: Ask[], id: string): Ask[] => all.filter((ask) => ask.id !== id);

/** What is listed beyond the lines a summary shows: how many more still want a reply; when none does, what
 *  is only worth a look, or what the reader has replied to. Nothing listed, no tail. */
export const tail = (all: Ask[], shown: number, lang: Lang) => {
  const rest = open(all).length - shown;
  if (rest > 0) return copy(lang, 'live.asks.more', { n: rest });
  if (count(all, 'read') > 0) return copy(lang, 'live.asks.looks', { n: count(all, 'read') });
  if (count(all, 'answered') > 0) return copy(lang, 'live.asks.replied', { n: count(all, 'answered') });
  return null;
};
