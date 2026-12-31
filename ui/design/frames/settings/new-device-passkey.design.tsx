// PROPOSED 2027-01-01, for the owner's look before a line of it is written: THE PASSKEY AS THIRD WAY for a new
// device. 「新设备需要我确认」 is on, none of his devices is with him and he is not at the computer: on the waiting
// page he presses a third way, a page of its own (confirm.avibe.bot) shows which Avibe asks, he touches, and he is
// in. His own Avibe checks the answer.
//   wait-*      the waiting page: the third way beside the two it has; busy while the answer is checked; an answer
//               that was not taken; after the fifth. Where no key was made the page is today's, without a word.
//   in-phone    let in: the page is his Avibe.
//   stray-*     an answer came back into a browser that had asked for none: refused, and said so.
//   confirm-*   the page itself, asked to confirm; make-*, asked to make the key (kit/confirm-page).
//   keys-*      设置 › 设备: one line under the switch, the sheet with the keys, making one, taking one away.
// The waiting page, the warning and Settings are the shipped components with the proposed parts in them; the page
// itself is a mock in the kit. Every name and address is made up; 203.0.113.0/24 is a range kept for examples.
import type { ReactNode } from 'react';

import { DevicesPageView } from '@/components/devices/DevicesPageView';
import { StrayConfirmPage, WaitingPage, type NewDevice, type WaitPasskey } from '@/components/devices/NewDevice';
import type { Device, PasskeyEntry, PasskeysState } from '@/components/devices/types';
import { InboxPage } from '@/components/workbench/InboxPage';

import { frames, type FrameSpec } from '../../frame';
import { ConfirmPage, SystemAsks, type ConfirmState } from '../../kit/confirm-page';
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
  name, title, ...size, status: 'proposed',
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

// ----- The page itself -----

const confirm = (name: string, title: string, state: ConfirmState, more: { purpose?: 'prove' | 'make'; avibe?: string; system?: boolean } = {}, size = PHONE): FrameSpec => ({
  name, title, ...size, status: 'proposed',
  render: () => {
    const page = <ConfirmPage avibe={more.avibe ?? HOST} purpose={more.purpose} state={state} />;
    return more.system ? <SystemAsks>{page}</SystemAsks> : page;
  },
});

// ----- 设置 › 设备 -----

const listed = (extra: Partial<Device>): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account: ACCOUNT, client: { kind: 'app', version: '3.3.1', platform: 'iOS 26.1' }, functions: [], ...extra,
});
const macbook = (extra: Partial<Device> = {}) => listed({ id: 'host', kind: 'host', name: pick('Max 的 MacBook Pro', 'Max’s MacBook Pro'), account: undefined, client: { kind: 'runtime', version: '3.3.1', platform: 'macOS' }, ...extra });
const iphone = (extra: Partial<Device> = {}) => listed({ record: { at: at(20 * DAY), country: 'CN', ip: '203.0.113.9', seen: 'direct', yes: { by: 'guardOn' } }, ...extra });

const icloud: PasskeyEntry = { id: 'k1', name: pick('iCloud 钥匙串', 'iCloud Keychain'), at: at(12 * DAY) };
const onePassword: PasskeyEntry = { id: 'k2', name: '1Password', at: at(3 * DAY) };
const unknownKeeper: PasskeyEntry = { id: 'k3', name: 'Chrome · Windows', at: at(40 * DAY) };
const five: PasskeyEntry[] = [onePassword, icloud, unknownKeeper, { id: 'k4', name: pick('Google 密码管理器', 'Google Password Manager'), at: at(60 * DAY) }, { id: 'k5', name: pick('iCloud 钥匙串', 'iCloud Keychain'), at: at(90 * DAY) }];

/** `where`: at the computer that runs Avibe (its session carries no account, and a key can be made there), or on his
 *  confirmed phone (keys can be seen and taken away, not made). */
const settings = (name: string, title: string, where: 'host' | 'phone', passkeys: PasskeysState, more: { guardOn?: boolean } = {}): FrameSpec => {
  const atHost = where === 'host';
  const guardOn = more.guardOn ?? true;
  const page: ReactNode = (
    <DevicesPageView
      reach={atHost ? { state: 'on', host: HOST, tunnel: 'up', ms: 120, direct: true } : { state: 'on', host: HOST, account: ACCOUNT, tunnel: 'up', ms: 120, direct: true }}
      viewerAccount={atHost ? undefined : ACCOUNT}
      bulk={atHost ? 'all_remote' : 'other_sessions'}
      devices={atHost ? [macbook({ self: true }), iphone()] : [macbook(), iphone({ self: true })]}
      guard={{ on: guardOn }} guardOn={guardOn}
      passkeys={{ ...passkeys, canCreate: atHost }}
    />
  );
  return {
    name, title, ...(atHost ? { width: 1280, height: 900 } : { width: 390, height: 1000 }), status: 'proposed',
    route: '/settings/remote-access', fixtures: settingsFixtures(), render: settingsPage('remote-access', page),
  };
};

const designFrames = frames([
  // 1 · The waiting page.
  waits('wait-phone', '等待页 · 手机 · 有通行密钥：第三种方式排在原来两种后面', 'offered'),
  waits('wait-desktop', '等待页 · 桌面 · 三种并排', 'offered', DESKTOP),
  waits('wait-none-phone', '等待页 · 手机 · 没有创建过通行密钥：和今天一样，一个字也不提'),
  waits('wait-none-desktop', '等待页 · 桌面 · 没有创建过通行密钥：和今天一样', undefined, DESKTOP),
  waits('wait-checking-phone', '等待页 · 手机 · 从那一页回来：按钮的位置换成「正在确认…」', 'busy'),
  waits('wait-failed-phone', '等待页 · 手机 · 没有通过：一行字，可以再试', 'failed'),
  waits('wait-ended-phone', '等待页 · 手机 · 第五次没有通过：这次不能再用', 'ended'),
  { name: 'in-phone', title: '等待页 · 手机 · 通过了：这一页直接变成他的 Avibe', ...PHONE, status: 'proposed', route: '/inbox', fixtures: inside, render: phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />) },

  // 3 · An answer in a browser that had asked for none.
  { name: 'stray-phone', title: '警告 · 手机 · 确认回到了一个没有在等的浏览器：已经拒绝，被拒绝的那一次写在下面', ...PHONE, status: 'proposed', render: () => <StrayConfirmPage device={device} host={HOST} /> },
  { name: 'stray-again-phone', title: '警告 · 手机 · 再打开这一页：只有这两句', ...PHONE, status: 'proposed', render: () => <StrayConfirmPage device={null} host={HOST} /> },
  { name: 'stray-desktop', title: '警告 · 桌面 · 同一页', ...DESKTOP, status: 'proposed', render: () => <StrayConfirmPage device={device} host={HOST} /> },

  // 2 · confirm.avibe.bot.
  confirm('confirm-phone', 'confirm.avibe.bot · 手机 · 请他确认：哪个 Avibe 在问，大字，一个按钮', 'ask'),
  confirm('confirm-desktop', 'confirm.avibe.bot · 桌面 · 同一页', 'ask', {}, DESKTOP),
  confirm('confirm-long-phone', 'confirm.avibe.bot · 手机 · 名字很长：在 .avibe.bot 前面折行', 'ask', { avibe: 'harbor-studio-release-desk.avibe.bot' }),
  confirm('confirm-system-phone', 'confirm.avibe.bot · 手机 · 按下之后：系统自己的窗口（演示）', 'ask', { system: true }),
  confirm('confirm-failed-phone', 'confirm.avibe.bot · 手机 · 取消了，或者没有通过：一行字，按钮还在', 'failed'),
  confirm('confirm-returning-phone', 'confirm.avibe.bot · 手机 · 通过了：正在回去', 'returning'),
  confirm('confirm-expired-phone', 'confirm.avibe.bot · 手机 · 过了两分钟', 'expired'),
  confirm('confirm-invalid-phone', 'confirm.avibe.bot · 手机 · 打开它的不是一个 Avibe 的地址：说明白，没有按钮', 'invalid'),
  confirm('make-desktop', 'confirm.avibe.bot · 桌面 · 在运行 Avibe 的电脑上创建通行密钥', 'ask', { purpose: 'make' }, DESKTOP),
  confirm('make-failed-desktop', 'confirm.avibe.bot · 桌面 · 创建时取消了，或者没有完成', 'failed', { purpose: 'make' }, DESKTOP),

  // 4 · 设置 › 设备, and 5 · the line under the switch.
  settings('keys-none-desktop', '「设备」页 · 电脑上 · 开关开着，还没有通行密钥：开关下面多一行；那句话和今天一样', 'host', { keys: [] }),
  settings('keys-none-sheet-desktop', '「设备」页 · 电脑上 · 点开「通行密钥」：是做什么的，和创建', 'host', { keys: [], open: true }),
  settings('keys-some-desktop', '「设备」页 · 电脑上 · 有两把：开关下面那句话变了', 'host', { keys: [onePassword, icloud] }),
  settings('keys-sheet-desktop', '「设备」页 · 电脑上 · 两把：名字、哪天创建、删除', 'host', { keys: [onePassword, icloud], open: true }),
  settings('keys-fresh-sheet-desktop', '「设备」页 · 电脑上 · 刚从那一页回来：新的一把排在最前', 'host', { keys: [{ id: 'k0', name: pick('iCloud 钥匙串', 'iCloud Keychain'), at: at(0), fresh: true }, onePassword], open: true }),
  settings('keys-remove-sheet-desktop', '「设备」页 · 电脑上 · 点了「删除」：在这一行里问一句', 'host', { keys: [onePassword, icloud], open: true, asking: 'k2' }),
  settings('keys-full-sheet-desktop', '「设备」页 · 电脑上 · 已经五把：不能再创建，写着为什么', 'host', { keys: five, open: true }),
  settings('keys-off-desktop', '「设备」页 · 电脑上 · 开关关着但钥匙还在：那一行留着', 'host', { keys: [icloud] }, { guardOn: false }),
  settings('keys-phone', '「设备」页 · 他的手机上 · 开关下面的那一行', 'phone', { keys: [onePassword, icloud] }),
  settings('keys-sheet-phone', '「设备」页 · 他的手机上 · 能看、能删，不能创建：写着只能在哪里', 'phone', { keys: [onePassword, unknownKeeper], open: true }),
]);

export default designFrames;
