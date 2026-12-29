// 「我的实例」: the partners on his other Avibes stand in 通讯录 between this Avibe's and the friends. An Avibe that
// appears in his account and that nothing lets in by itself is asked about once, where friend requests stand; its
// partner's card has one way out, 「不是我的」, which is about the whole Avibe; and the card that follows says what
// happened, what it may mean, and how to take it back. Rendered from the shipped Contacts components.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { NotMineScene, OwnBookScene, OwnCardScene } from './ownAvibesScenes';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const shellBots = [
  bot('main', '', isEn ? "The user's main Bot and first point of contact." : '你的第一联系人：商量、分派、跟进', { kind: 'mascot' }),
  bot('release', isEn ? 'Release lead' : '发布负责人', isEn ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
  bot('pm', isEn ? 'Product manager' : '产品经理', isEn ? 'Backlog and priorities' : '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
];
const fixtures: WorkbenchFixtures = workbenchFixtures(
  { ...(teamFixtures.api as Record<string, unknown>), '/api/config': { ...settingsConfig, language: undefined } },
  { ...teamFixtures, bots: shellBots, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);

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
  phoneFrame('book', '通讯录 · 本机伙伴、我的实例、联系人', <OwnBookScene />, 980),
  phoneFrame('question', '我的实例 · 问一次：是我的，不是我的', <OwnBookScene question="plain" />, 1100),
  phoneFrame('question-said', '我的实例 · 在另一台上说过不是', <OwnBookScene question="said" />, 1100),
  phoneFrame('question-new-key', '我的实例 · 以前是他的，换了钥匙回来', <OwnBookScene question="new-key" />, 1100),
  phoneFrame('question-friend', '我的实例 · 自己加的联系人，也在他的账号里', <OwnBookScene question="friend" />, 1100),
  phoneFrame('question-kept', '我的实例 · 对自己加的联系人说了「不是我的」：它还在通讯录里', <OwnBookScene question="kept" />, 1100),
  phoneFrame('card', '我的实例 · 那台上一位伙伴的名片', <OwnCardScene />),
  phoneFrame('card-new-key', '我的实例 · 那台换了钥匙，再问一次', <OwnCardScene stopped />),
  phoneFrame('not-mine', '我的实例 · 说过「不是我的」之后', <NotMineScene />),
]);

export default designFrames;
