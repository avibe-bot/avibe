// Topic row swipe (ui/design: topics/swipe/*), one button on each side, drawn by the shipped `ProjectsPage`
// (phone) and `WorkbenchSidebar` (iPad sidebar):
// - Pulled right, a partner topic (`visibility: 'topic'`) uncovers mint CircleCheck + 「结束」 / "End".
// - Pulled right, an ordinary chat (`visibility: 'foreground'`) uncovers pink Archive + 「归档」 / "Archive".
// - Pulled left, either uncovers the Inbox's quiet grey: Mail + 「标为未读」 / "Mark unread", or CheckCheck +
//   「已读」 / "Read" while something is unread.
// - Resting phone frame beside them confirms zero layout shift on title, time, and marks.
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import {
  SIDEBAR_TOPIC_ROW_SWIPE_WIDTH,
  TOPIC_ROW_SWIPE_WIDTH,
} from '@/components/workbench/topics/TopicSwipeAction';
import type { Bot } from '@/lib/bots';
import type { TopicPlace, TopicRowData } from '@/lib/topicList/types';

import { frames, type FrameSpec } from '../../frame';
import {
  demoBots,
  demoProjects,
  inboxRow,
  session,
  type TopicListFixture,
  type WorkbenchFixtures,
} from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { at } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

const [mainBot, cso, pm] = demoBots;
const HOUR = 60;

interface TopicSeed {
  row: TopicRowData;
  home: TopicPlace;
  minutes: number;
  sentenceText: string;
}

const partnerTopic = (
  id: string,
  bot: Bot,
  minutes: number,
  title: string,
  sentenceText: string,
  pinned = false,
): TopicSeed => {
  const iso = at(minutes);
  return {
    home: null,
    minutes,
    sentenceText,
    row: {
      ...session(id, '', title, {
        scope_id: `avibe::topic::${id}`,
        project_id: null,
        agent_id: null,
        agent_name: null,
        agent_backend: null,
        agent_variant: null,
        model: null,
        reasoning_effort: null,
        visibility: 'topic',
        agent_status: 'idle',
        native_session_id: null,
        updated_at: iso,
        last_active_at: iso,
        pinned,
      }),
      partner: bot.handle,
      sentence: { text: sentenceText, message_id: `msg_${id}`, at: iso },
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
};

const chatTopic = (
  id: string,
  home: string,
  backend: string,
  minutes: number,
  title: string,
  sentenceText: string,
): TopicSeed => {
  const iso = at(minutes);
  return {
    home,
    minutes,
    sentenceText,
    row: {
      ...session(id, home, title, {
        agent_id: `agent_${backend}`,
        agent_name: backend,
        agent_backend: backend,
        agent_variant: backend,
        visibility: 'foreground',
        agent_status: 'idle',
        native_session_id: `native_${id}`,
        updated_at: iso,
        last_active_at: iso,
      }),
      partner: null,
      sentence: { text: sentenceText, message_id: `msg_${id}`, at: iso },
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
};

const PARTNER_ID = 'ses_swipe_partner';
const CHAT_ID = 'ses_swipe_chat';
const READ_ID = 'ses_swipe_pricing';

const rootTopics: TopicSeed[] = [
  partnerTopic(
    PARTNER_ID,
    mainBot,
    2 * HOUR,
    pick('周五的发布检查', 'Friday’s release check'),
    pick('清单过了一遍，只差桌面端的签名', 'Went through the list, only desktop signing left'),
    true,
  ),
  partnerTopic(
    READ_ID,
    pm,
    18,
    pick('定价页：先出三版', 'Pricing page: three versions first'),
    pick('三版的重点我都记下了', 'Noted the focus of all three versions'),
  ),
  partnerTopic(
    'ses_swipe_deps',
    cso,
    52,
    pick('依赖升级周报', 'Weekly dependency report'),
    pick('两个高危已经修掉', 'Two high-severity issues fixed'),
  ),
];

const projectChats: TopicSeed[] = [
  chatTopic(
    CHAT_ID,
    'proj_avibe',
    'vibey',
    12,
    pick('话题行左右滑动', 'Topic row swipe gesture'),
    pick('左滑标为未读，右滑结束或归档，松手停住', 'Left marks unread, right ends or archives, and it stays open'),
  ),
  chatTopic(
    'ses_swipe_tests',
    'proj_avibe',
    'codex',
    45,
    pick('补完手机端触摸测试', 'Finish phone touch tests'),
    pick('Chromium 真触摸和 WebKit 都覆盖了', 'Both Chromium touch and WebKit covered'),
  ),
];

function swipeFixtures(): WorkbenchFixtures {
  const byProject: Record<string, TopicRowData[]> = {};
  const totalByProject: Record<string, number> = {};
  for (const project of demoProjects) {
    const rows = projectChats.filter((seed) => seed.home === project.id).map((seed) => seed.row);
    byProject[project.id] = rows;
    totalByProject[project.id] = rows.length;
  }
  const topicList: TopicListFixture = {
    root: rootTopics.map((seed) => seed.row),
    rootTotal: rootTopics.length,
    byProject,
    totalByProject,
    open: ['proj_avibe'],
    unreadPlaces: {},
  };
  const unreadBySession: Record<string, number> = {
    [PARTNER_ID]: 2,
    [CHAT_ID]: 1,
  };
  const allSeeds = [...rootTopics, ...projectChats];
  return workbenchFixtures(
    { '/api/config': { ...settingsConfig, language: undefined } },
    {
      projects: demoProjects,
      bots: demoBots,
      botStatus: {},
      topicList,
      unreadBySession,
      inboxSessions: allSeeds
        .filter((seed) => (unreadBySession[seed.row.id] ?? 0) > 0)
        .map((seed) =>
          inboxRow(
            seed.row.id,
            demoProjects.find((project) => project.id === seed.home)?.display_name ?? null,
            seed.row.title ?? '',
            seed.sentenceText,
            seed.minutes,
            unreadBySession[seed.row.id],
          ),
        ),
    },
  );
}

/** Pose one shipped row open, `offset` px to the right or (negative) to the left, matching the exact transforms
 *  `useCardSwipe` writes. */
const openRowStyle = (id: string, offset: number) => `
  [data-flip-id="${id}"] [data-swipe-slider] { transform: translateX(${offset}px); }
  [data-flip-id="${id}"] [data-swipe-side="${offset > 0 ? 'start' : 'end'}"] { transform: translateX(calc(${offset}px ${offset > 0 ? '-' : '+'} 100%)); }
`;

const phonePage = phoneShell('/projects', <ProjectsPage />);

const phoneFrame = (
  name: string,
  title: string,
  posedId: string | null,
  offset = TOPIC_ROW_SWIPE_WIDTH,
): FrameSpec => ({
  name,
  title,
  width: 390,
  height: 760,
  status: 'shipped',
  route: '/projects',
  fixtures: swipeFixtures(),
  render: () => (
    <>
      {phonePage()}
      {posedId ? <style>{openRowStyle(posedId, offset)}</style> : null}
    </>
  ),
});

const sidebarFrame = (
  name: string,
  title: string,
  posedId: string,
  offset = SIDEBAR_TOPIC_ROW_SWIPE_WIDTH,
): FrameSpec => ({
  name,
  title,
  width: 248,
  height: 620,
  status: 'shipped',
  route: '/projects',
  fixtures: swipeFixtures(),
  render: () => (
    <>
      <SidebarColumn>
        <WorkbenchSidebar />
      </SidebarColumn>
      <style>{openRowStyle(posedId, offset)}</style>
    </>
  ),
});

const designFrames = frames([
  phoneFrame('phone-rest', '话题列表 · 静止状态 · 手机', null),
  phoneFrame('phone-end', '话题列表 · 伙伴话题右滑露出「结束」 · 手机', PARTNER_ID),
  phoneFrame('phone-archive', '话题列表 · 普通对话右滑露出「归档」 · 手机', CHAT_ID),
  phoneFrame('phone-unread', '话题列表 · 已读的话题左滑露出「标为未读」 · 手机', READ_ID, -TOPIC_ROW_SWIPE_WIDTH),
  phoneFrame('phone-read', '话题列表 · 未读的话题左滑露出「已读」 · 手机', PARTNER_ID, -TOPIC_ROW_SWIPE_WIDTH),
  sidebarFrame('sidebar-end', '侧边栏 · 伙伴话题右滑露出「结束」 · iPad', PARTNER_ID),
  sidebarFrame('sidebar-archive', '侧边栏 · 普通对话右滑露出「归档」 · iPad', CHAT_ID),
  sidebarFrame('sidebar-unread', '侧边栏 · 已读的话题左滑露出「标为未读」 · iPad', READ_ID, -SIDEBAR_TOPIC_ROW_SWIPE_WIDTH),
]);

export default designFrames;
