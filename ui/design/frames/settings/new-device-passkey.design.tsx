// The passkey as third way for a new device (docs/plans/new-device-sign-in.md, Part 3): 「新设备需要我确认」 is on, none of his
// devices is with him and he is not at the computer. It is the passkey he signs in to avibe.bot with; it counts once this Avibe
// has itself checked a touch with it, asked for by him where he is in.
//   on-*        the touch at the switch: the lines after turning it on ask; back from the touch
//   row-*       设置 › 设备, the row under the switch: none on the account; one that does not count; turned off by signing a
//               device out; those that count
//   wait-*      the waiting page: the third way beside the two it has; busy while the answer is checked; an answer that was
//               not taken; a page that did not open; after the fifth. Where none counts nothing is said of it.
//   in-phone    let in: the page is his Avibe.
//   stray-*     an answer came back into a browser that had asked for none: refused, and said so.
// The page that asks for the touch, confirm.avibe.bot, is in a repository of its own (avibe-bot/confirm-page).
// Every name and address is made up; 203.0.113.0/24 is a range kept for examples.
import type { ReactNode } from 'react';

import { DevicesPageView } from '@/components/devices/DevicesPageView';
import { StrayConfirmPage, WaitingPage, type NewDevice, type WaitPasskey } from '@/components/devices/NewDevice';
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

/** The names he gave them at avibe.bot; a new one is named there after where it was made. */
const KEY_PHONE = 'iPhone · Safari';
const KEY_MAC = 'Mac · Chrome';
/** Turned on a moment ago, here: two devices were signed in then. */
const JUST_ON: GuardState = { on: true, justOn: { known: 2 } };

/** `where`: at the computer that runs Avibe (its session carries no account), or on his confirmed phone. The touch
 *  can be given at either. */
const settings = (name: string, title: string, where: 'host' | 'phone', passkey: PasskeyWay | undefined, guard: GuardState = { on: true }, able = true): FrameSpec => {
  const atHost = where === 'host';
  const page: ReactNode = (
    <DevicesPageView
      reach={atHost ? { state: 'on', host: HOST, tunnel: 'up', ms: 120, direct: true } : { state: 'on', host: HOST, account: ACCOUNT, tunnel: 'up', ms: 120, direct: true }}
      viewerAccount={atHost ? undefined : ACCOUNT}
      bulk={atHost ? 'all_remote' : 'other_sessions'}
      devices={atHost ? [macbook({ self: true }), iphone()] : [macbook(), iphone({ self: true })]}
      guard={guard} guardOn={guard.on}
      passkey={passkey} onEnablePasskey={able ? () => {} : undefined}
    />
  );
  return {
    name, title, ...(atHost ? { width: 1280, height: 900 } : { width: 390, height: 1000 }), status: 'shipped',
    route: '/settings/remote-access', fixtures: settingsFixtures(), render: settingsPage('remote-access', page),
  };
};

const designFrames = frames([
  // The waiting page.
  waits('wait-phone', '等待页 · 手机 · 有通行密钥：第三种方式排在原来两种后面', 'offered'),
  waits('wait-desktop', '等待页 · 桌面 · 三种并排', 'offered', DESKTOP),
  waits('wait-none-phone', '等待页 · 手机 · 没有启用的通行密钥：和今天一样，一个字也不提'),
  waits('wait-none-desktop', '等待页 · 桌面 · 没有启用的通行密钥：和今天一样', undefined, DESKTOP),
  waits('wait-checking-phone', '等待页 · 手机 · 从那一页回来：按钮的位置换成「正在确认…」', 'busy'),
  waits('wait-failed-phone', '等待页 · 手机 · 没有通过：一行字，可以再试', 'failed'),
  waits('wait-unopened-phone', '等待页 · 手机 · 那一页没有打开：一行字，可以再试', 'unopened'),
  waits('wait-ended-phone', '等待页 · 手机 · 第五次没有通过：这次不能再用', 'ended'),
  { name: 'in-phone', title: '等待页 · 手机 · 通过了：这一页直接变成他的 Avibe', ...PHONE, status: 'shipped', route: '/inbox', fixtures: inside, render: phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />) },

  // An answer in a browser that had asked for none.
  { name: 'stray-phone', title: '警告 · 手机 · 确认回到了一个没有在等的浏览器：已经拒绝，被拒绝的那一次写在下面', ...PHONE, status: 'shipped', render: () => <StrayConfirmPage device={device} host={HOST} /> },
  { name: 'stray-again-phone', title: '警告 · 手机 · 再打开这一页：只有这两句', ...PHONE, status: 'shipped', render: () => <StrayConfirmPage device={null} host={HOST} /> },
  { name: 'stray-desktop', title: '警告 · 桌面 · 同一页', ...DESKTOP, status: 'shipped', render: () => <StrayConfirmPage device={device} host={HOST} /> },

  // The touch at the switch, on a confirmed phone and at the computer.
  settings('on-ask-phone', '「设备」页 · 手机 · 刚打开开关，账号里有通行密钥：问一次，「知道了」就是不理', 'phone', { state: 'there', ask: true }, JUST_ON),
  settings('on-ask-desktop', '「设备」页 · 电脑上 · 刚打开开关：同样两行', 'host', { state: 'there', ask: true }, JUST_ON),
  settings('on-done-phone', '回到「设备」页 · 启用了：那一行写着它的名字，开关下面那句话也变了', 'phone', { state: 'counts', names: [KEY_PHONE], fresh: true }, JUST_ON),
  settings('on-missed-phone', '回到「设备」页 · 没有完成：一行字，按钮还在', 'phone', { state: 'there', ask: true, failed: true }, JUST_ON),
  settings('on-plain-phone', '「设备」页 · 手机 · 刚打开开关，账号里没有通行密钥：和今天一样，什么也不问', 'phone', { state: 'none' }, JUST_ON),

  // The row under the switch.
  settings('row-none-phone', '那一行 · 手机 · 账号里没有通行密钥：通往 avibe.bot 的账号页', 'phone', { state: 'none' }),
  settings('row-there-phone', '那一行 · 手机 · 有一把，还没有启用：一个按钮', 'phone', { state: 'there' }),
  settings('row-stopped-phone', '那一行 · 手机 · 退出过一台设备，所以停用了：写着为什么', 'phone', { state: 'there', stopped: { device: 'iPhone 17 Pro', counted: true } }),
  settings('row-signed-out-phone', '那一行 · 手机 · 还没启用过，但退出过一台设备：先说那台', 'phone', { state: 'there', stopped: { device: 'iPhone 17 Pro', counted: false } }),
  settings('row-counts-phone', '那一行 · 手机 · 启用了：它的名字', 'phone', { state: 'counts', names: [KEY_PHONE] }),
  settings('row-counts-two-phone', '那一行 · 手机 · 两把都启用了', 'phone', { state: 'counts', names: [KEY_PHONE, KEY_MAC] }),
  settings('row-none-desktop', '那一行 · 电脑上 · 账号里没有通行密钥', 'host', { state: 'none' }),
  settings('row-there-desktop', '那一行 · 电脑上 · 有一把，还没有启用', 'host', { state: 'there' }),
  settings('row-stopped-desktop', '那一行 · 电脑上 · 退出过一台设备，所以停用了', 'host', { state: 'there', stopped: { device: 'iPhone 17 Pro', counted: true } }),
  settings('row-counts-desktop', '那一行 · 电脑上 · 启用了', 'host', { state: 'counts', names: [KEY_PHONE] }),
  settings('row-missed-desktop', '那一行 · 电脑上 · 从那一页回来，没有完成', 'host', { state: 'there', failed: true }),
  settings('row-there-elsewhere-phone', '那一行 · 手机 · 这里打不开那一页（旧版 App、主屏幕上的网页）：写着在哪里启用，没有按钮', 'phone', { state: 'there' }, { on: true }, false),
  settings('row-stopped-elsewhere-phone', '那一行 · 手机 · 停用了，这里打不开那一页', 'phone', { state: 'there', stopped: { device: 'iPhone 17 Pro', counted: true } }, { on: true }, false),
  settings('row-there-elsewhere-desktop', '那一行 · 桌面 · 这里打不开那一页（桌面应用里打开的是另一台电脑的 Avibe）', 'host', { state: 'there' }, { on: true }, false),
  settings('row-stopped-elsewhere-desktop', '那一行 · 桌面 · 停用了，这里打不开那一页', 'host', { state: 'there', stopped: { device: 'iPhone 17 Pro', counted: true } }, { on: true }, false),
  settings('row-off-desktop', '「设备」页 · 电脑上 · 开关关着：没有那一行', 'host', { state: 'there' }, { on: false }),
]);

export default designFrames;
