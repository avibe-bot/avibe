// 通讯录 (Contacts), those he has added: the list, somebody a partner proposes, adding, their cards,
// own second Avibe, stopped key-change card, and blocked entries.
// Rendered from the shipped Contacts components using the public design cast only.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import {
  BlockedCardScene,
  EditFriendScene,
  FriendCardScene,
  FriendsBookScene,
  AddAvibeScene,
  AddOutsideScene,
  OutsidePersonScene,
  PartnerReadOnlyAddressesScene,
} from './contactsFriendsFixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const shellBots = [
  bot('main', '', isEn ? "The user's main Bot and first point of contact." : '你的第一联系人：商量、分派、跟进', { kind: 'mascot' }),
  bot('release', isEn ? 'Release lead' : '发布负责人', isEn ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
  bot('pm', isEn ? 'Product manager' : '产品经理', isEn ? 'Backlog and priorities' : '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
];
const api = {
  ...(teamFixtures.api as Record<string, unknown>),
  '/api/config': { ...settingsConfig, language: undefined },
  '/api/mail/friends': { cannot_check: false, friends: [], proposals: [], blocked: [], ordinary: true },
  '/api/mail/friends/find': { result: 'outside', address: 'li@acme.example', name: isEn ? 'Lee' : '李工' },
};
const fixtures: WorkbenchFixtures = workbenchFixtures(api, {
  ...teamFixtures,
  bots: shellBots,
  botStatus: {},
  unreadBySession: {},
  inboxSessions: [],
});

/** 添加 with an Avibe's address: what `/api/mail/friends/find` answers, a place that is there or one that has an old friend's name now. */
const lookedUp = (former: boolean): WorkbenchFixtures => ({
  ...fixtures,
  letters: true,
  api: { ...fixtures.api, '/api/mail/friends/find': { result: 'found', avibe: 'harbor', same_owner: false, former } },
});

const ROUTE = '/contacts';
const phoneFrame = (name: string, title: string, node: ReactNode, height = 844): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'shipped',
  route: ROUTE,
  fixtures,
  render: phoneShell(ROUTE, node),
});

const designFrames = frames([
  phoneFrame('book-friends', '通讯录 · 联系人与已拉黑', <FriendsBookScene />, 1120),
  phoneFrame('book-proposed', '通讯录 · 一位伙伴想加一位', <FriendsBookScene proposed />, 1100),
  phoneFrame('friend-card', '通讯录 · 外面联系人的名片', <FriendCardScene variant="outside" />),
  phoneFrame('friend-card-late', '通讯录 · 名片上有还没送到的信', <FriendCardScene variant="late" />),
  { ...phoneFrame('friend-card-menu', '通讯录 · 名片的更多操作', <FriendCardScene variant="outside" />), click: ['[data-friend-menu]'] },
  phoneFrame('friend-card-own', '通讯录 · 我的另一台 Avibe 名片', <FriendCardScene variant="own" />),
  phoneFrame('friend-card-stopped', '通讯录 · 钥匙换了的名片', <FriendCardScene variant="stopped" />),
  phoneFrame('blocked-card', '通讯录 · 已拉黑的联系人', <BlockedCardScene variant="friend" />),
  phoneFrame('blocked-stranger-card', '通讯录 · 已拉黑的陌生人', <BlockedCardScene variant="request" />),
  phoneFrame('blocked-whole-card', '通讯录 · 单独拉黑的一位，它整台也拉黑着：一起取消', <BlockedCardScene variant="whole" />),
  phoneFrame('outside-person', '通讯录 · 外面的人', <OutsidePersonScene />),
  phoneFrame('outside-person-no-proof', '通讯录 · 外面的人，域名不提供证明', <OutsidePersonScene proof="no_rule" />),
  // The dialog looks an address up half a second after the last key.
  { ...phoneFrame('outside-add', '通讯录 · 加一个普通邮箱', <AddOutsideScene />), fixtures: { ...fixtures, letters: true }, wait: 1500 },
  { ...phoneFrame('add-found', '通讯录 · 添加，那台 Avibe 查到了', <AddAvibeScene />), fixtures: lookedUp(false), wait: 1500 },
  { ...phoneFrame('add-former', '通讯录 · 添加，这个名字现在是另一台 Avibe 的', <AddAvibeScene />), fixtures: lookedUp(true), wait: 1500 },
  phoneFrame('edit-friend', '通讯录 · 改名字和备注', <EditFriendScene />),
  phoneFrame('partner-card-readonly', '通讯录 · 伙伴名片（管理者/查看者只读邮箱）', <PartnerReadOnlyAddressesScene />),
  {
    name: 'desktop-friends',
    title: '通讯录 · 桌面双栏（联系人与名片）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <FriendsBookScene desktop />,
  },
]);

export default designFrames;
