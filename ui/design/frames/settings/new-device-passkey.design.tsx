// The owner's passkey as third way for a new device (docs/plans/new-device-sign-in.md, Part 3): 「新设备需要我确认」 is on, none of
// his devices is with him and he is not at the computer. One key, made on this Avibe's own page and judged by this Avibe.
//   on-*        the lines after turning the switch on, and the row below them
//   row-*       设置 › 设备, the row under the switch: none yet, the one that counts, taking it away, stopped by signing a device
//               out, and made for an address this Avibe no longer has
//   page-*      the page the browser beside the computer opens, at this Avibe's own address: one button
//   wait-*      the waiting page: the third way beside the two it has. Where no key counts nothing is said of it
//   in-phone    let in: the page is his Avibe.
// Every name and address is made up; 203.0.113.0/24 is a range kept for examples.
import type { ReactNode } from 'react';

import { DevicesPageView } from '@/components/devices/DevicesPageView';
import { PasskeyPage, WaitingPage, type NewDevice, type PasskeyPageState, type WaitPasskey } from '@/components/devices/NewDevice';
import type { Device, GuardState, PasskeyWay } from '@/components/devices/types';
import { InboxPage } from '@/components/workbench/InboxPage';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { teamFixtures } from '../../shell/teamFixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);

const HOST = 'max-app.avibe.bot';
const ACCOUNT = 'max@example.test';
const PHONE = { width: 390, height: 844 };
const DESKTOP = { width: 1280, height: 800 };
const DAY = 86_400_000;
const at = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();

const device: NewDevice = {
  name: 'Safari · iPhone', kind: 'browser', account: ACCOUNT,
  record: { at: at(0), country: 'CN', ip: '203.0.113.24', seen: 'tunnel' },
};
const until = new Date(DESIGN_NOW + DAY).toISOString();

// ----- The waiting page -----

const waits = (name: string, title: string, passkey?: WaitPasskey, size = PHONE): FrameSpec => ({
  name, title, ...size, status: 'shipped',
  render: () => <WaitingPage device={device} state="waiting" until={until} passkey={passkey} />,
});

// ----- Let in: his Avibe -----

const inside = workbenchFixtures(teamFixtures.api as Record<string, unknown>, {
  projects: teamFixtures.projects,
  sessionsByProject: teamFixtures.sessionsByProject,
  bots: teamFixtures.bots,
  botStatus: {},
  unreadBySession: teamFixtures.unreadBySession,
  inboxSessions: teamFixtures.inboxSessions,
});

// ----- 设置 › 设备 -----

const listed = (extra: Partial<Device>): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account: ACCOUNT, client: { kind: 'app', version: '3.3.1', platform: 'iOS 26.1' }, functions: [], ...extra,
});
const macbook = (extra: Partial<Device> = {}) => listed({ id: 'host', kind: 'host', name: pick('Max 的 MacBook Pro', 'Max’s MacBook Pro'), account: undefined, client: { kind: 'runtime', version: '3.3.1', platform: 'macOS' }, ...extra });
const iphone = (extra: Partial<Device> = {}) => listed({ record: { at: at(20 * DAY), country: 'CN', ip: '203.0.113.9', seen: 'direct', yes: { by: 'guardOn' } }, ...extra });

const KEPT: PasskeyWay = { state: 'counts', keeper: '1password', madeAt: at(5 * DAY) };
const STOPPED: PasskeyWay = { ...KEPT, state: 'stopped', stopped: 'iPhone 17 Pro' };
/** Turned on a moment ago, here: two devices were signed in then. */
const JUST_ON: GuardState = { on: true, justOn: { known: 2 } };

/** `where`: at the computer that runs Avibe (its session carries no account), or on his confirmed phone. */
const settings = (name: string, title: string, where: 'host' | 'phone', passkey: PasskeyWay | undefined, guard: GuardState = { on: true }, able = true): FrameSpec => {
  const atHost = where === 'host';
  const page: ReactNode = (
    <DevicesPageView
      reach={atHost ? { state: 'on', host: HOST, tunnel: 'up', ms: 120, direct: true } : { state: 'on', host: HOST, account: ACCOUNT, tunnel: 'up', ms: 120, direct: true }}
      viewerAccount={atHost ? undefined : ACCOUNT}
      bulk={atHost ? 'all_remote' : 'other_sessions'}
      devices={atHost ? [macbook({ self: true }), iphone()] : [macbook(), iphone({ self: true })]}
      guard={guard} guardOn={guard.on}
      passkey={passkey} onMakePasskey={able ? () => {} : undefined} onRemovePasskey={() => {}}
    />
  );
  return {
    name, title, ...(atHost ? { width: 1280, height: 900 } : { width: 390, height: 1000 }), status: 'shipped',
    route: '/settings/remote-access', fixtures: settingsFixtures(), render: settingsPage('remote-access', page),
  };
};

// ----- The page in the browser beside the computer -----

const made = (name: string, title: string, state: PasskeyPageState, size = DESKTOP, again = false): FrameSpec => ({
  name, title, ...size, status: 'shipped', render: () => <PasskeyPage host={HOST} state={state} again={again} />,
});

const designFrames = frames([
  // The waiting page.
  waits('wait-phone', '等待页 · 手机 · 有通行密钥：第三种方式排在原来两种后面', 'offered'),
  waits('wait-desktop', '等待页 · 桌面 · 三种并排', 'offered', DESKTOP),
  waits('wait-none-phone', '等待页 · 手机 · 没有通行密钥：和今天一样，一个字也不提'),
  waits('wait-none-desktop', '等待页 · 桌面 · 没有通行密钥：和今天一样', undefined, DESKTOP),
  waits('wait-checking-phone', '等待页 · 手机 · 按下以后：按钮的位置换成「正在确认…」', 'busy'),
  waits('wait-failed-phone', '等待页 · 手机 · 没有通过：一行字，可以再试', 'failed'),
  waits('wait-missed-phone', '等待页 · 手机 · 中途取消了：一行字，可以再试', 'missed'),
  waits('wait-never-asked-phone', '等待页 · 手机 · iPhone App 里系统没有弹出通行密钥：改用浏览器', 'neverAsked'),
  waits('wait-ended-phone', '等待页 · 手机 · 第五次没有通过：这次不能再用', 'ended'),
  { name: 'in-phone', title: '等待页 · 手机 · 通过了：这一页直接变成他的 Avibe', ...PHONE, status: 'shipped', route: '/inbox', fixtures: inside, render: phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />) },

  // Just turned on, on a confirmed phone and at the computer.
  settings('on-none-phone', '「设备」页 · 手机 · 刚打开开关：下面那一行就在', 'phone', { state: 'none' }, JUST_ON),
  settings('on-none-desktop', '「设备」页 · 电脑上 · 刚打开开关', 'host', { state: 'none' }, JUST_ON),
  settings('on-done-phone', '「设备」页 · 手机 · 创建好了：那一行写着它在哪里', 'phone', { ...KEPT, madeAt: at(0), fresh: true }, JUST_ON),

  // The row under the switch.
  settings('row-none-phone', '那一行 · 手机 · 还没有创建', 'phone', { state: 'none' }),
  settings('row-counts-phone', '那一行 · 手机 · 有一把：在哪里、哪天创建，可以删除', 'phone', KEPT),
  settings('row-stopped-phone', '那一行 · 手机 · 退出过一台设备，所以停用了', 'phone', STOPPED),
  settings('row-moved-phone', '那一行 · 手机 · 地址变了', 'phone', { state: 'moved' }),
  settings('row-none-desktop', '那一行 · 电脑上 · 还没有创建', 'host', { state: 'none' }),
  settings('row-counts-desktop', '那一行 · 电脑上 · 有一把', 'host', KEPT),
  settings('row-stopped-desktop', '那一行 · 电脑上 · 退出过一台设备，所以停用了', 'host', STOPPED),
  settings('row-moved-desktop', '那一行 · 电脑上 · 地址变了', 'host', { state: 'moved' }),
  settings('row-missed-desktop', '那一行 · 电脑上 · 没有完成', 'host', { state: 'none', failed: true }),
  // The info sign opens under the pointer, and a click there would close it again: the frames rest the pointer on it.
  { ...settings('row-why-phone', '那一行 · 手机 · 点了标签旁边的 ⓘ：为什么单独一把', 'phone', { state: 'none' }), hover: '[data-passkey-row] button[aria-label]', hoverWait: 400 },
  { ...settings('row-why-counts-phone', '那一行 · 手机 · 有一把时，同一个 ⓘ', 'phone', KEPT), hover: '[data-passkey-row] button[aria-label]', hoverWait: 400 },
  { ...settings('row-why-desktop', '那一行 · 电脑上 · 鼠标停在 ⓘ 上', 'host', { state: 'none' }), hover: '[data-passkey-row] button[aria-label]', hoverWait: 400 },
  settings('row-none-elsewhere-phone', '那一行 · 手机 · 这里不能创建（App、主屏幕上的网页）：按钮的位置写着在哪里创建', 'phone', { state: 'none' }, { on: true }, false),
  settings('row-stopped-elsewhere-phone', '那一行 · 手机 · 停用了，这里不能验证：能删除，启用要到浏览器里', 'phone', STOPPED, { on: true }, false),
  settings('row-moved-elsewhere-phone', '那一行 · 手机 · 地址变了，这里不能创建', 'phone', { state: 'moved' }, { on: true }, false),
  settings('row-missed-phone', '那一行 · 手机 · 没有完成', 'phone', { state: 'none', failed: true }),
  settings('row-never-asked-phone', '那一行 · 手机 · iPhone App 里系统没有弹出通行密钥：改用浏览器', 'phone', { state: 'none', failed: 'neverAsked' }),
  { ...settings('row-remove-phone', '那一行 · 手机 · 点了「删除」：在这一行里问一句', 'phone', KEPT), click: ['[data-passkey-delete]'] },
  { ...settings('row-remove-stopped-phone', '那一行 · 手机 · 停用的那把，点了「删除」', 'phone', STOPPED), click: ['[data-passkey-delete]'] },
  { ...settings('row-remove-desktop', '那一行 · 电脑上 · 点了「删除」', 'host', KEPT), click: ['[data-passkey-delete]'] },
  settings('row-off-desktop', '「设备」页 · 电脑上 · 开关关着：没有那一行', 'host', KEPT, { on: false }),

  // The browser beside the computer itself.
  made('page-desktop', '电脑旁边的浏览器 · 他自己的地址，一个按钮', 'ready'),
  made('page-again-desktop', '电脑旁边的浏览器 · 停用以后再启用', 'ready', DESKTOP, true),
  made('page-busy-desktop', '电脑旁边的浏览器 · 系统正在问', 'busy'),
  made('page-failed-desktop', '电脑旁边的浏览器 · 中途取消了', 'failed'),
  made('page-done-desktop', '电脑旁边的浏览器 · 好了', 'done'),
  made('page-late-desktop', '电脑旁边的浏览器 · 过期了', 'late'),
  made('page-lost-desktop', '电脑旁边的浏览器 · 回应没有到', 'lost'),
  made('page-phone', '同一页 · 手机的宽度', 'ready', PHONE),
]);

export default designFrames;
