// A topic with a partner who has been taken out of the partners. What was said there stays readable; nobody
// answers any more. The input gives way to one line, in the bar an archived topic has, so that nothing invites
// writing what cannot be sent. Every sentence is made up.
import type { TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { demoBots, demoProjects, session, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, at, chatFixtures, chatPhone, chatRoute, userSays, withChatProviders } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const TOPIC_ID = 'topg0n3p4rtn3r';
/** The handle of a partner the list of partners does not hold any more. */
const GONE = 'research';
const TITLE = pick('竞品周报的格式', 'The format of the weekly competitor report');
const asked = pick('周报以后按产品分，不按公司分。', 'From now on the weekly report goes by product, not by company.');
const answered = pick('好，下周五开始按产品分：每个产品一段，变化写在最前面。', 'Good, by product from next Friday: one paragraph a product, what changed comes first.');

const row: TopicRowData = {
  ...session(TOPIC_ID, '', TITLE, {
    scope_id: `avibe::topic::${TOPIC_ID}`, project_id: null, agent_id: null, agent_name: null, agent_backend: null, agent_variant: null,
    model: null, reasoning_effort: null, visibility: 'topic', agent_status: 'idle', native_session_id: null, updated_at: at(3 * 24 * 60), last_active_at: at(3 * 24 * 60),
  }),
  partner: GONE,
  sentence: { text: answered, message_id: 'msg_gone', at: at(3 * 24 * 60) },
  sorted_at: at(3 * 24 * 60),
  capabilities: { can_chat: true, can_move: true, can_edit: true },
};

const fixtures: WorkbenchFixtures = chatFixtures({
  session: { id: TOPIC_ID, title: TITLE, visibility: 'topic', partner: GONE, project_id: null, agent_name: null, agent_backend: null, model: null },
  messages: [userSays(asked, 3 * 24 * 60 + 2), agentSays(answered, 3 * 24 * 60, { metadata: { author_backend: 'vibey' } })],
  api: { ...agentsApi, '/api/config': { ...settingsConfig, language: undefined }, [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] } },
  extra: {
    projects: demoProjects,
    bots: demoBots,
    botStatus: {},
    topicList: { root: [row], rootTotal: 1, byProject: {}, totalByProject: {}, open: [] },
    unreadBySession: {},
    inboxSessions: [],
  },
});

const shot = (name: string, title: string, size: { width: number; height: number }, render: FrameSpec['render']): FrameSpec => ({
  name, title, ...size, status: 'proposed', route: chatRoute(TOPIC_ID), fixtures, render,
});

const designFrames = frames([
  shot('phone', '手机 · 伙伴已经不在的话题：输入框的位置是一行字', { width: 390, height: 844 }, chatPhone),
  shot('desktop', '桌面 · 同一个话题', { width: 1440, height: 900 }, () => withChatProviders(<DesktopScreen />)),
]);

export default designFrames;
