// Labels on contacts (the owner's words of 2026-12-24: he wants to group those in 通讯录). A label is given on
// a card, shows on that one's row, and one label narrows the list. No page to manage them (one that nobody
// carries is gone), no colours, no rule that follows a label.
//   list            the labels above the people, and on the rows of those who carry one
//   narrowed        one label pressed: those who carry it, partners and people alike, in their kinds
//   card            under the name: its labels, and the way to give one
//   card-none       somebody without a label
//   sheet           every label he has, this one's lit; a tap gives or takes at once; a new word below
//   desktop*        the same beside the list
// The shipped page, with the public design cast.
import { Route, Routes } from 'react-router-dom';

import { ContactsPage } from '@/components/workbench/contacts';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { buildBlockedEntries, buildFriends, buildPublicBots } from './contactsCast';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const [RELEASE, CUSTOMERS, FRIENDS] = isEn ? ['Release', 'Customers', 'Friends'] : ['发版', '客户', '朋友'];
/** In the order he made them. */
const MADE: Record<string, string> = { [RELEASE]: '2026-12-20T09:00:00Z', [CUSTOMERS]: '2026-12-21T09:00:00Z', [FRIENDS]: '2026-12-22T09:00:00Z' };
const labels = (...words: string[]) => ({ labels: Object.fromEntries(words.map((word) => [word, MADE[word]])) });
const OF: Record<string, object> = {
  release: labels(RELEASE),
  fr_harbor: labels(RELEASE, CUSTOMERS),
  fr_chen: labels(CUSTOMERS),
  fr_lin: labels(CUSTOMERS),
  fr_zhou: labels(FRIENDS),
};

/** The cast is dated by its own afternoon; the design clock stands on another day. */
const onClock = <T,>(value: T): T =>
  JSON.parse(JSON.stringify(value), (_, each) => (typeof each === 'string' && /^\d{4}-\d\d-\d\dT.*Z$/.test(each) ? new Date(Date.parse(each) - CAST_NOW + DESIGN_NOW).toISOString() : each));
const CAST_NOW = Date.parse('2026-12-24T15:00:00Z');

const fixtures: WorkbenchFixtures = workbenchFixtures(
  {
    ...(teamFixtures.api as Record<string, unknown>),
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/harness/waits/counts': { ok: true, counts: { waiting: 8, problem: 2 } },
    '/api/mail/friends': {
      cannot_check: false,
      friends: onClock(buildFriends(isEn).map((friend) => ({ ...friend, ...OF[friend.id] }))),
      proposals: [],
      blocked: onClock(buildBlockedEntries(isEn)),
      ordinary: true,
    },
    '/api/mail/friends/count': { waiting: 0 },
    '/api/mail/quiet': { count: 0, senders: [] },
    '/api/mail/strangers': { count: 0, senders: [] },
    '/api/mail/mailboxes': {
      avibe: 'lin',
      bots: ['release', 'pm'].map((bot) => ({ bot, open: true, names: [{ name: bot, note: '', writes_from: true, since: '2026-12-01T09:00:00Z', closed_at: null }] })),
    },
    '/api/topic-list/page': { rows: [], next: null },
  },
  {
    ...teamFixtures,
    letters: true,
    bots: onClock(buildPublicBots(isEn).map((bot) => ({ ...bot, ...OF[bot.handle] }))),
    botStatus: {},
    unreadBySession: {},
    inboxSessions: [],
  },
);

const HARBOR = '/contacts?friend=fr_harbor';
const page = (
  <Routes>
    <Route path="/contacts" element={<ContactsPage />} />
    <Route path="/contacts/:handle" element={<ContactsPage />} />
  </Routes>
);
const press = (word: string): FrameStep => `[data-label="${word}"]`;
const PLUS: FrameStep = '[data-card-labels-edit]';

const phone = (name: string, title: string, route = '/contacts', click?: FrameStep[], height = 844): FrameSpec => ({
  name, title, width: 390, height, status: 'shipped', route, fixtures, render: phoneShell('/*', page), ...(click ? { click } : {}),
});
const desktop = (name: string, title: string, click?: FrameStep[]): FrameSpec => ({
  name, title, width: 1440, height: 900, status: 'shipped', route: HARBOR, fixtures, render: () => <DesktopScreen page={page} />, ...(click ? { click } : {}),
});

const designFrames = frames([
  phone('list', '通讯录 · 标签：人上面一排，带标签的那几行后面也写着', '/contacts', undefined, 1160),
  phone('narrowed', '通讯录 · 点了一个标签：只剩带它的，伙伴和人都在', '/contacts', [press(RELEASE)]),
  phone('card', '名片 · 名字下面：它的标签，后面是加标签的地方', HARBOR),
  phone('card-none', '名片 · 还没有标签的一位', '/contacts/pm'),
  phone('sheet', '标签 · 所有标签都在，这一位的亮着；点一下就给或者拿掉，下面打一个新的', HARBOR, [PLUS]),
  desktop('desktop', '通讯录 · 桌面：名单上面一排标签，右边名片上是它的'),
  desktop('desktop-narrowed', '通讯录 · 桌面：点了「客户」', [press(CUSTOMERS)]),
  desktop('desktop-sheet', '通讯录 · 桌面：给这一位标签', [PLUS]),
]);

export default designFrames;
