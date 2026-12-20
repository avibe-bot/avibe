// One matter, for the page a Bot writes about it: the 2.5 release of the invented team. A matter is a few
// words of the Bot's own (a title, one sentence, the dates ahead) around the same live pieces the board
// shows: the asks about it (找你, once), and the Sessions working on it, whichever Bot runs them.
import { type Ask, asks, listed } from './asks';
import type { BotKey } from './cases';
import type { Lang } from './copy';
import type { Phase } from './marks';
import { type Lane, lanes } from './sessions';

type T = [zh: string, en: string];

export interface Step {
  label: string;
  when: string;
  /** Behind us, being worked towards, or still ahead: drawn with the board's own marks. */
  state: Extract<Phase, 'done' | 'go' | 'wait'>;
}

export interface Matter {
  title: string;
  by: BotKey;
  /** How old the Bot's own words on the page are. */
  wrote: string;
  /** Where it stands, in one sentence. */
  line: string;
  steps: Step[];
  /** What is listed for the reader about it, most pressing first. */
  asks: Ask[];
}

const SESSIONS: Record<BotKey, string[]> = {
  pm: ['signing', 'release', 'onboard', 'rc', 'login', 'store', 'reads', 'teammate', 'drafts'],
  cso: ['verify', 'cert', 'gate', 'secread'],
};

const STEPS: { label: T; when: T; state: Step['state'] }[] = [
  { label: ['2.5rc1', '2.5rc1'], when: ['昨天', 'yesterday'], state: 'done' },
  { label: ['定版', 'Freeze'], when: ['周四', 'Thu'], state: 'go' },
  { label: ['安装包', 'Installers'], when: ['周五', 'Fri'], state: 'wait' },
  { label: ['上架', 'Store'], when: ['下周一', 'Mon'], state: 'wait' },
];

export const release = (lang: Lang = 'zh'): Matter => {
  const pick = (text: T) => text[lang === 'en' ? 1 : 0];
  return {
    title: pick(['2.5 发布', '2.5 release']),
    by: 'pm',
    wrote: pick(['5 分钟前', '5 min ago']),
    line: pick(['主干比 2.4 多 7 个提交；rc1 三个平台都已打包。', 'Main is 7 commits ahead of 2.4; rc1 is packaged for all three platforms.']),
    steps: STEPS.map((step) => ({ label: pick(step.label), when: pick(step.when), state: step.state })),
    asks: listed(asks(lang).filter((ask) => ask.matter)),
  };
};

/** The board's lanes, keeping only the Sessions that work on the release. `all` is the day (the busy one
 *  unless a frame shows another). */
export const releaseLanes = (lang: Lang = 'zh', all: Lane[] = lanes(lang)): Lane[] =>
  all
    .map((lane) => ({ ...lane, sessions: lane.sessions.filter((session) => lane.bot !== null && SESSIONS[lane.bot].includes(session.id)) }))
    .filter((lane) => lane.sessions.length > 0);
