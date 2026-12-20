// Draft copy for 现场, by the key each string would take in src/i18n when the component ships. Chinese is the
// copy; English is a working translation that proves the layout holds (a phone column name has about 54 px:
// eight letters sit well, nine or ten touch the edge). 「现场」 has no English name yet: "Board" stands in.
export type Lang = 'zh' | 'en';

const zh = {
  'live.title': '现场',
  'live.count': '{bots} 位伙伴 · {sessions} 个会话',
  'live.phase.you': '等你',
  'live.phase.stuck': '卡住',
  'live.phase.go': '推进中',
  'live.phase.wait': '等待中',
  'live.phase.done': '今天完成',
  'live.asks': '{n} 件找你',
  'live.clear': '没有事找你',
  'live.expand': '展开',
  'live.collapse': '收起',
  'live.more': '还有 {n}',
  'live.empty': '这一列现在没有会话',
  'live.card.from': '{who} 派出',
  'live.card.stuckOn': '卡在 {what}',
  'live.card.waitFor': '等 {what}',
  'live.card.asksYou': '问你',
  'live.panel.wrote': '它 {age}写的',
  'live.panel.asksYou': '它问你',
  'live.panel.ask': '问它一句…',
  'live.panel.toChat': '去它的对话',
  'live.panel.close': '关闭',
  'live.matter.wrote': '{age}写的',
};

export type CopyKey = keyof typeof zh;

const en: Record<CopyKey, string> = {
  'live.title': 'Board',
  'live.count': '{bots} Bots · {sessions} Sessions',
  'live.phase.you': 'Needs you',
  'live.phase.stuck': 'Stuck',
  'live.phase.go': 'Working',
  'live.phase.wait': 'Waiting',
  'live.phase.done': 'Done today',
  'live.asks': '{n} for you',
  'live.clear': 'Nothing for you',
  'live.expand': 'Open',
  'live.collapse': 'Close',
  'live.more': '{n} more',
  'live.empty': 'Nothing here right now',
  'live.card.from': 'from {who}',
  'live.card.stuckOn': 'Stuck on {what}',
  'live.card.waitFor': 'Waiting for {what}',
  'live.card.asksYou': 'asks you',
  'live.panel.wrote': 'it wrote this {age}',
  'live.panel.asksYou': 'It asks you',
  'live.panel.ask': 'Ask it…',
  'live.panel.toChat': 'Open its chat',
  'live.panel.close': 'Close',
  'live.matter.wrote': 'wrote this {age}',
};

export const COPY: Record<Lang, Record<CopyKey, string>> = { zh, en };

/** The string for `key` in `lang`, with `{name}` places filled from `vars`. */
export const t = (lang: Lang, key: CopyKey, vars: Record<string, string | number> = {}) => COPY[lang][key].replace(/\{(\w+)\}/g, (_, name: string) => String(vars[name] ?? ''));
