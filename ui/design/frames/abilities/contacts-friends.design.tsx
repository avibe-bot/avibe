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
  FriendCardScene,
  FriendsBookScene,
  FriendsRequestsScene,
  PartnerReadOnlyAddressesScene,
  QuietBoxScene,
  QuietLetterScene,
  SentRequestCardScene,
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
};
const fixtures: WorkbenchFixtures = workbenchFixtures(api, {
  ...teamFixtures,
  bots: shellBots,
  botStatus: {},
  unreadBySession: {},
  inboxSessions: [],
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
  phoneFrame('friend-card-own', '通讯录 · 我的另一台 Avibe 名片', <FriendCardScene variant="own" />),
  phoneFrame('friend-card-stopped', '通讯录 · 钥匙换了的好友名片', <FriendCardScene variant="stopped" />),
  phoneFrame('sent-card', '通讯录 · 发出的好友申请', <SentRequestCardScene />),
  phoneFrame('blocked-card', '通讯录 · 已拉黑的好友', <BlockedCardScene variant="friend" />),
  phoneFrame('blocked-stranger-card', '通讯录 · 已拉黑的申请方', <BlockedCardScene variant="request" />),
  phoneFrame('quiet-box', '通讯录 · 不提醒的信', <QuietBoxScene />),
  phoneFrame('quiet-letter', '通讯录 · 不提醒的信（其中一封）', <QuietLetterScene />),
  phoneFrame('quiet-letter-no-subject', '通讯录 · 不提醒的信（无标题）', <QuietLetterScene withSubject={false} />),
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
