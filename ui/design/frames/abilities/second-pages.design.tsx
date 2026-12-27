// 智能 and 通讯录, and the pages behind them (运行中, Agent 模板, 定时和等待), as the window and the phone
// show them (ui/design: abilities/second-pages/*). Shipped pages on the design cast, in the shape of a busy
// install, for laying a change over today's pages: the same frames are rendered before and after.
import type { ReactNode } from 'react';

import { AgentsPage } from '@/components/workbench/AgentsPage';

import { frames, type FrameSpec } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, demoBots, researchBot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { agentsApi } from '../agents/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { ContactsDeskScene, ContactsPhoneScene } from './secondPagesScenes';
import { WaitsListFrame } from './waitsFixtures';

const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };
const shellBots = [
  bot('main', '', '你的第一联系人：和你商量，替你分派和跟进', { kind: 'mascot' }),
  bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
  bot('cso', '首席安全官', '依赖与权限的安全审计', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
  bot('release', '发布负责人', '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
];
const book: WorkbenchFixtures = workbenchFixtures(
  { ...(teamFixtures.api as Record<string, unknown>), ...anyLanguage },
  { ...teamFixtures, bots: shellBots, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);
const agents: WorkbenchFixtures = workbenchFixtures({ ...agentsApi(), ...anyLanguage });
const waits = workbenchFixtures(anyLanguage, { bots: [...demoBots, researchBot] });

const CONTACTS = '/contacts';
const window_ = (name: string, title: string, width: number, height: number, route: string, fixtures: WorkbenchFixtures, page: ReactNode): FrameSpec => ({
  name,
  title,
  width,
  height,
  status: 'shipped',
  route,
  fixtures,
  render: () => <DesktopScreen page={page} />,
});
const phone = (name: string, title: string, height: number, route: string, path: string, fixtures: WorkbenchFixtures, page: ReactNode): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'shipped',
  route,
  fixtures,
  render: phoneShell(path, page),
});

const designFrames = frames([
  // 通讯录, the main partner's card open.
  { name: 'contacts-1440', title: '通讯录 · 1440 的窗口，打开一位伙伴', width: 1440, height: 900, status: 'shipped', route: CONTACTS, fixtures: book, render: () => <ContactsDeskScene /> },
  { name: 'contacts-1200', title: '通讯录 · 1200 的窗口，打开一位伙伴', width: 1200, height: 800, status: 'shipped', route: CONTACTS, fixtures: book, render: () => <ContactsDeskScene /> },
  // The same page in the content column alone, the width at which 智能 has its own frame (abilities/intelligence/desktop).
  { name: 'contacts-column', title: '通讯录 · 内容区（和「智能」的桌面帧同宽）', width: 1192, height: 760, status: 'shipped', route: CONTACTS, fixtures: book, render: consolePage(<ContactsDeskScene screen={false} />) },
  phone('contacts-phone', '通讯录 · 手机，列表', 844, CONTACTS, CONTACTS, book, <ContactsPhoneScene />),
  phone('contacts-phone-card', '通讯录 · 手机，伙伴的名片', 980, CONTACTS, CONTACTS, book, <ContactsPhoneScene card />),
  // The pages behind 智能.
  window_('running-1440', '运行中 · 1440 的窗口', 1440, 900, '/agents?tab=running', agents, <AgentsPage />),
  window_('templates-1440', 'Agent 模板 · 1440 的窗口', 1440, 900, '/agents?tab=definitions', agents, <AgentsPage />),
  phone('running-phone', '运行中 · 手机', 844, '/agents?tab=running', '/agents', agents, <AgentsPage />),
  phone('templates-phone', 'Agent 模板 · 手机', 844, '/agents?tab=definitions', '/agents', agents, <AgentsPage />),
  // The page behind 通讯录.
  window_('waits-1440', '定时和等待 · 1440 的窗口', 1440, 900, '/harness', waits, <WaitsListFrame group="waiting" mode="waiting" counts={{ waiting: 164, problem: 3, paused: 411, finished: 18551 }} />),
  phone('waits-phone', '定时和等待 · 手机', 844, '/harness', '/harness', waits, <WaitsListFrame group="waiting" mode="waiting" counts={{ waiting: 164, problem: 3, paused: 411, finished: 18551 }} />),
  // Opened from a partner's card: the way back names that partner and leads to its card.
  window_('waits-from-card-1440', '定时和等待 · 从伙伴的名片点进来', 1440, 900, '/harness', waits, <WaitsListFrame group="waiting" mode="waiting" from="歪比" counts={{ waiting: 6, problem: 0, paused: 1, finished: 212 }} />),
  phone('waits-from-card-phone', '定时和等待 · 手机，从伙伴的名片点进来', 844, '/harness', '/harness', waits, <WaitsListFrame group="waiting" mode="waiting" from="歪比" counts={{ waiting: 6, problem: 0, paused: 1, finished: 212 }} />),
]);

export default designFrames;
