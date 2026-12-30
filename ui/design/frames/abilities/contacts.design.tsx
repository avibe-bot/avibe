// 通讯录 (Contacts), first slice: partner list and partner card, rendered with the shipped
// `ContactsPageView`, `PartnerCardView`, and `CapabilityTabs` components using the public
// design cast only.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { BookScene, DesktopContactsScene, PartnerCardScene } from './contactsFixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const shellBots = [
  bot('main', '', isEn ? "The user's main Bot and first point of contact." : '你的第一联系人：商量、分派、跟进', { kind: 'mascot' }),
  bot('release', isEn ? 'Release lead' : '发布负责人', isEn ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
  bot('cso', isEn ? 'Security lead' : '首席安全官', isEn ? 'Security audits' : '依赖与权限的安全审计', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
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
  phoneFrame('book', '通讯录 · 列表与出问题的定时', <BookScene mode="book" />),
  phoneFrame('book-first-day', '通讯录 · 第一天（无异常、无等待）', <BookScene mode="first-day" />),
  phoneFrame('book-rows', '通讯录 · 伙伴行的几种状态', <BookScene mode="rows" />),
  phoneFrame('partner-card', '通讯录 · 伙伴的名片（手上的事，一件一行）', <PartnerCardScene />),
  { ...phoneFrame('partner-card-matter-open', '通讯录 · 点开一件，看全那一句', <PartnerCardScene />), click: ['[data-partner-matter]:nth-child(3) button'] },
  { ...phoneFrame('partner-card-all-matters', '通讯录 · 按了「全部 7 件」', <PartnerCardScene />), click: ['[data-partner-matters-all]'] },
  phoneFrame('partner-card-waits', '通讯录 · 它在等什么：等你、等别的伙伴、定时和等待', <PartnerCardScene waiting />, 1100),
  { ...phoneFrame('partner-card-waits-open', '通讯录 · 点开它等你的那件', <PartnerCardScene waiting />, 1100), click: ['[data-partner-next] button'] },
  phoneFrame('partner-card-failed', '通讯录 · 上一轮出错的名片', <PartnerCardScene failed />),
  phoneFrame('partner-card-topics-error', '通讯录 · 伙伴的话题暂时读不到', <PartnerCardScene topicsError />),
  {
    name: 'desktop',
    title: '通讯录 · 桌面双栏（已打开一位）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <DesktopContactsScene opened />,
  },
  {
    name: 'desktop-empty',
    title: '通讯录 · 桌面双栏（未打开，右侧留空）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: ROUTE,
    fixtures,
    render: () => <DesktopContactsScene opened={false} />,
  },
]);

export default designFrames;
