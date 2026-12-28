// 通讯录 (Contacts), Friends slice: outside friends, pending requests, proposals,
// own second Avibe, stopped key-change card, sent request, and blocked request entry.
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
  ExchangedLetterScene,
  FriendCardScene,
  FriendsBookScene,
  FriendsRequestsScene,
  AddAvibeScene,
  AddOutsideScene,
  OutsideLetterScene,
  OutsidePersonScene,
  PartnerReadOnlyAddressesScene,
  QuietLetterScene,
  SentRequestCardScene,
  StrangerLetterScene,
} from './contactsFriendsFixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const shellBots = [
  bot('main', '', isEn ? "The user's main Bot and first point of contact." : '你的第一联系人：商量、分派、跟进', { kind: 'mascot' }),
  bot('release', isEn ? 'Release lead' : '发布负责人', isEn ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
  bot('pm', isEn ? 'Product manager' : '产品经理', isEn ? 'Backlog and priorities' : '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
];
/** What `/api/mail/friends/read` answers: one letter from the friend, one of the partner's own. */
const exchangedLetters: Record<string, unknown> = (() => {
  const both = {
    partner: { bot: 'release', name: isEn ? 'Release lead' : '发布负责人' },
    friend: { address: 'ops@cedar', name: isEn ? 'Cedar Ops' : 'Cedar 运维' },
    reason: null,
    uncertain: false,
  };
  return {
    '/api/mail/friends/read?id=fr_cedar&bot=release': {
      ...both, id: 'xl_3', mine: false, address: 'ops@cedar', at: '2026-12-24T14:40:00Z', state: null,
      subject: isEn ? 'Friday build' : '周五的版本',
      text: isEn
        ? 'The Friday build passed on our side.\nNotes: https://example.com/notes'
        : '周五的版本在我们这边通过了。\n记录在 https://example.com/notes',
      older: 'xl_2', more: 2,
    },
    '/api/mail/friends/read?id=fr_cedar&bot=release&at=xl_2': {
      ...both, id: 'xl_2', mine: true, address: 'release@harbor', at: '2026-12-24T14:20:00Z', state: 'taken',
      subject: '',
      text: isEn ? 'Could you run the Friday build once on your side?' : '周五的版本，能在你们那边跑一遍吗？',
      older: 'xl_1', more: 1,
    },
  };
})();
const api = {
  ...(teamFixtures.api as Record<string, unknown>),
  '/api/config': { ...settingsConfig, language: undefined },
  ...exchangedLetters,
  '/api/mail/friends': { cannot_check: false, friends: [], requests: [], proposals: [], sent: [], blocked: [], ordinary: true },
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

const ROUTE = '/agents';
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
  phoneFrame('book-friends', '通讯录 · 好友、申请与已拉黑', <FriendsBookScene />),
  phoneFrame('requests', '通讯录 · 好友申请（收到与提议）', <FriendsRequestsScene />),
  phoneFrame('friend-card', '通讯录 · 外面好友的名片', <FriendCardScene variant="outside" />),
  { ...phoneFrame('friend-card-menu', '通讯录 · 好友名片的更多操作', <FriendCardScene variant="outside" />), click: ['[data-friend-menu]'] },
  phoneFrame('friend-card-own', '通讯录 · 我的另一台 Avibe 名片', <FriendCardScene variant="own" />),
  phoneFrame('friend-card-stopped', '通讯录 · 钥匙换了的好友名片', <FriendCardScene variant="stopped" />),
  phoneFrame('sent-card', '通讯录 · 发出的好友申请', <SentRequestCardScene />),
  phoneFrame('blocked-card', '通讯录 · 已拉黑的好友', <BlockedCardScene variant="friend" />),
  phoneFrame('blocked-stranger-card', '通讯录 · 已拉黑的申请方', <BlockedCardScene variant="request" />),
  phoneFrame('quiet-letter', '通讯录 · 垃圾箱（其中一封）', <QuietLetterScene />),
  phoneFrame('quiet-letter-no-subject', '通讯录 · 垃圾箱（无标题）', <QuietLetterScene withSubject={false} />),
  phoneFrame('strangers-letter', '通讯录 · 陌生人的来信（其中一封）', <StrangerLetterScene reason="avibe" />),
  phoneFrame('strangers-letter-new-key', '通讯录 · 写过信，但钥匙换了', <StrangerLetterScene reason="new_key" />),
  phoneFrame('outside-letter', '通讯录 · 外面来的一封信', <OutsideLetterScene kind="stranger" />),
  phoneFrame('outside-letter-long', '通讯录 · 外面来的信，有东西没带过来', <OutsideLetterScene kind="long" />, 980),
  phoneFrame('outside-letter-unproven', '通讯录 · 用了熟人的地址，没通过验证', <OutsideLetterScene kind="unproven" />),
  phoneFrame('outside-letter-junk', '通讯录 · 垃圾箱里外面来的信', <OutsideLetterScene kind="junk" />),
  phoneFrame('outside-person', '通讯录 · 外面的人', <OutsidePersonScene />),
  phoneFrame('outside-person-no-proof', '通讯录 · 外面的人，域名不提供证明', <OutsidePersonScene proof="no_rule" />),
  // The dialog looks an address up half a second after the last key.
  { ...phoneFrame('outside-add', '通讯录 · 加一个普通邮箱', <AddOutsideScene />), fixtures: { ...fixtures, letters: true }, wait: 1500 },
  { ...phoneFrame('add-found', '通讯录 · 添加，那台 Avibe 查到了', <AddAvibeScene />), fixtures: lookedUp(false), wait: 1500 },
  { ...phoneFrame('add-former', '通讯录 · 添加，这个名字现在是另一台 Avibe 的', <AddAvibeScene />), fixtures: lookedUp(true), wait: 1500 },
  phoneFrame('edit-friend', '通讯录 · 改名字和备注', <EditFriendScene />),
  phoneFrame('letter-from-friend', '通讯录 · 好友写来的一封信', <ExchangedLetterScene />),
  phoneFrame('letter-to-friend', '通讯录 · 伙伴写给好友的一封信', <ExchangedLetterScene at="xl_2" />),
  phoneFrame('partner-card-readonly', '通讯录 · 伙伴名片（管理者/查看者只读邮箱）', <PartnerReadOnlyAddressesScene />),
  {
    name: 'desktop-friends',
    title: '通讯录 · 桌面双栏（好友与名片）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <FriendsBookScene desktop />,
  },
]);

export default designFrames;
