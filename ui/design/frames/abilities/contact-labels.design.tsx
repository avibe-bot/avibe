// SCRATCH (labels on contacts), a proposal for the owner's look on 2026-12-31: never merged as it is.
// His words of 2026-12-24: he wants to group those in 通讯录 by labels of his own. The smallest form: a label
// is given on a card, it shows on that one's row, and one label narrows the list. Nothing else: no page to
// manage labels (one that nobody carries is gone), no colours, no rule that follows a label.
//   list            the labels above the people, and on the rows of those who carry one
//   narrowed        one label pressed: those who carry it, partners and people alike, in their kinds
//   card            under the name: its labels, and the way to give one
//   card-none       somebody without a label
//   sheet           every label he has, this one's lit; a tap gives or takes at once; a new word below
//   desktop*        the same beside the list
// Rendered from the shipped 通讯录 components with the public design cast.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { LabelsBookScene } from './contactsFriendsFixtures';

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
};
const fixtures: WorkbenchFixtures = workbenchFixtures(api, { ...teamFixtures, bots: shellBots, botStatus: {}, unreadBySession: {}, inboxSessions: [] });

const ROUTE = '/contacts';
const phone = (name: string, title: string, node: ReactNode, height = 844): FrameSpec => ({
  name, title, width: 390, height, status: 'proposed', route: ROUTE, fixtures, render: phoneShell(ROUTE, node),
});
const desktop = (name: string, title: string, node: ReactNode): FrameSpec => ({
  name, title, width: 1440, height: 900, status: 'proposed', route: ROUTE, fixtures, render: () => node,
});

const designFrames = frames([
  phone('list', '通讯录 · 标签：人上面一排，带标签的那几行后面也写着', <LabelsBookScene />, 1160),
  phone('narrowed', '通讯录 · 点了一个标签：只剩带它的，伙伴和人都在', <LabelsBookScene by="release" />),
  phone('card', '名片 · 名字下面：它的标签，后面是加标签的地方', <LabelsBookScene open="friend" />),
  phone('card-none', '名片 · 还没有标签的一位', <LabelsBookScene open="partner" />),
  phone('sheet', '标签 · 所有标签都在，这一位的亮着；点一下就给或者拿掉，下面打一个新的', <LabelsBookScene open="friend" sheet />),
  desktop('desktop', '通讯录 · 桌面：名单上面一排标签，右边名片上是它的', <LabelsBookScene desktop open="friend" />),
  desktop('desktop-narrowed', '通讯录 · 桌面：点了「客户」', <LabelsBookScene desktop by="customers" open="friend" />),
  desktop('desktop-sheet', '通讯录 · 桌面：给这一位标签', <LabelsBookScene desktop open="friend" sheet />),
]);

export default designFrames;
