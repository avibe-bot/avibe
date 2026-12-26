// Shipped phone topic-list row layout (ui/design: topics/row-layouts/*, variant B).
// Line 1: title alone, with badges, pin and unread count at its end.
// Line 2: short first-sentence summary on the left, relative time on the right (always shown,
// also beside unread counts and when there is no answer yet). No visible ⋯ on the row.
// Drawn by the shipped `ProjectsPage` in `AppShell` on `TopicListContext` + `TopicUnreadContext`
// fixtures using the made-up design cast and server-summarized sentences.
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { TopicsPlacePage } from '@/components/workbench/topics/TopicsPlacePage';
import type { Bot } from '@/lib/bots';
import type { TopicRowData, TopicSentence } from '@/lib/topicList/types';

import { frames, type FrameSpec } from '../../frame';
import { demoBots, demoProjects, inboxRow, session, type TopicListFixture, type WorkbenchFixtures } from '../../shell/fixtures';
import { at } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const asked = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search);
const isEn = asked.get('lang') === 'en';

const [mainBot, cso, pm] = demoBots;
const HOUR = 60;
const DAY = 24 * HOUR;

interface Seed {
  row: TopicRowData;
  unread: number;
  minutes: number;
}

function topic(
  id: string,
  who: Bot | 'vibey' | 'codex' | 'claude',
  place: string | null,
  minutes: number,
  title: string,
  said: string | { kind: 'image'; text: string } | null,
  { unread = 0, pinned = false }: { unread?: number; pinned?: boolean } = {},
): Seed {
  const iso = at(minutes);
  const partner = typeof who === 'string' ? null : who;
  const backend = typeof who === 'string' ? who : null;
  const sentence: TopicSentence | null =
    said === null
      ? null
      : typeof said === 'string'
        ? { text: said, message_id: `msg_${id}`, at: iso }
        : { kind: said.kind, text: said.text, message_id: `msg_${id}`, at: iso };
  return {
    unread,
    minutes,
    row: {
      ...session(id, place ?? '', title, {
        scope_id: place ? `avibe::project::${place}` : `avibe::topic::${id}`,
        project_id: place,
        agent_id: backend ? `agent_${backend}` : null,
        agent_name: backend,
        agent_backend: backend,
        agent_variant: backend,
        model: null,
        reasoning_effort: null,
        visibility: partner ? 'topic' : 'foreground',
        agent_status: 'idle',
        native_session_id: backend ? `native_${id}` : null,
        updated_at: iso,
        last_active_at: iso,
        pinned,
      }),
      partner: partner?.handle ?? null,
      sentence,
      sorted_at: iso,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    },
  };
}

function buildFixtures(en: boolean, forceLanguage?: 'en'): WorkbenchFixtures {
  const pick = <T,>(zh: T, enVal: T): T => (en ? enVal : zh);

  // Twelve made-up topics covering every row case: pinned + unread, unread 1, long title,
  // 99+ (128), shortened URL, standalone picture (`kind: 'image'`), read rows across ages,
  // no answer yet (`sentence: null`), and partner topics beside ordinary Sessions.
  const root: Seed[] = [
    topic(
      'ses_row_release',
      mainBot,
      null,
      2 * HOUR,
      pick('周五的发布检查', 'Friday’s release check'),
      pick('清单过了一遍，只差桌面端的签名', 'Went through the list…'),
      { unread: 2, pinned: true },
    ),
    topic(
      'ses_row_pricing',
      pm,
      null,
      0,
      pick('定价页：先出三版', 'Pricing page: three versions first'),
      pick('好，记下了', 'Noted'),
      { unread: 1 },
    ),
    topic(
      'ses_row_refunds',
      cso,
      null,
      4,
      pick('把上个季度每个渠道的退款原因按周汇总成一张表，周五前给财务看', 'Sum up last quarter’s refund reasons by channel and week in one table for finance by Friday'),
      pick('按周汇总好了，一共十三周…', 'Summed up by week…'),
    ),
    topic(
      'ses_row_deps',
      cso,
      null,
      52,
      pick('依赖升级周报', 'Weekly dependency report'),
      pick('两个高危已经修掉…', 'Two high-severity issues…'),
      { unread: 128 },
    ),
    topic(
      'ses_row_weekly',
      'vibey',
      null,
      3 * HOUR,
      pick('周报草稿', 'Memo'),
      'docs.example.com/…',
    ),
    topic(
      'ses_row_onboarding',
      pm,
      null,
      DAY + 2 * HOUR,
      pick('新手引导太长', 'Onboarding is too long'),
      { kind: 'image', text: pick('新手引导第二步', 'Onboarding, step two') },
    ),
    topic(
      'ses_row_backups',
      mainBot,
      null,
      3 * DAY,
      pick('备份放哪', 'Where backups go'),
      pick('先放本机和一块外置盘', 'On this Mac and one external…'),
    ),
    topic(
      'ses_row_logs',
      'codex',
      null,
      21 * DAY,
      pick('谁能读生产日志', 'Who can read production logs'),
      pick('现在是四个人，我建议收到两个', 'Four people today; I suggest two'),
    ),
  ];

  const inProject: Seed[] = [
    topic(
      'ses_row_pictures',
      'vibey',
      'proj_avibe',
      1,
      pick('给发布说明配图', 'Pictures for the release notes'),
      null,
    ),
    topic(
      'ses_row_pr',
      'codex',
      'proj_avibe',
      40,
      pick('PR #3073 交付', 'Deliver PR #3073'),
      pick('CI 全绿，评审还差一轮', 'CI is green; one review round…'),
      { unread: 2 },
    ),
    topic(
      'ses_row_inbox',
      'claude',
      'proj_avibe',
      5 * HOUR,
      pick('收件箱分类设计', 'Inbox sections'),
      pick('伙伴排第一组，其余按项目分…', 'Partners first, the rest…'),
    ),
    topic(
      'ses_row_voice',
      'vibey',
      'proj_avibe',
      2 * DAY,
      pick('语音输入的延迟', 'Voice input latency'),
      pick('首字延迟从 900 毫秒降到 380', 'First-word delay is down…'),
    ),
  ];

  const all = [...root, ...inProject];
  const topicList: TopicListFixture = {
    root: root.map((each) => each.row),
    rootTotal: root.length,
    byProject: Object.fromEntries(
      demoProjects.map((project) => [project.id, project.id === 'proj_avibe' ? inProject.map((each) => each.row) : []]),
    ),
    totalByProject: { proj_avibe: inProject.length, proj_chainbot: 6, proj_relay: 14, proj_work: 23, proj_article: 3, proj_askill: 2 },
    open: ['proj_avibe'],
  };
  const unreadSeeds = all.filter((each) => each.unread > 0);
  const shell: WorkbenchFixtures = {
    projects: demoProjects,
    bots: demoBots,
    botStatus: {},
    topicList,
    unreadBySession: Object.fromEntries(unreadSeeds.map((each) => [each.row.id, each.unread])),
    inboxSessions: unreadSeeds.map((each) =>
      inboxRow(each.row.id, each.row.project_id ? 'avibe' : null, each.row.title ?? '', each.row.sentence?.text ?? '', each.minutes, each.unread),
    ),
  };
  return workbenchFixtures({ '/api/config': { ...settingsConfig, language: forceLanguage } }, shell);
}

const workbenchTab = phoneShell('/projects', <ProjectsPage />);
const placeScreen = phoneShell('/topics/:place', <TopicsPlacePage />);

const baseFrame = (name: string, title: string, height: number, fixtures: WorkbenchFixtures): FrameSpec => ({
  name,
  title,
  width: 390,
  height,
  status: 'shipped',
  route: '/projects',
  fixtures,
  render: workbenchTab,
});

const designFrames = frames([
  baseFrame('phone', '手机 · 话题行：标题独占一行，第二行短摘要与时间，去掉 ⋯', 844, buildFixtures(isEn)),
  baseFrame('phone-full', '手机 · 话题行（12 个话题全览）：含置顶未读、99+、长标题、链接、暂无回答', 1180, buildFixtures(isEn)),
  baseFrame('phone-en', 'Phone · topic rows in English: unread, pinned, 99+, no answer yet, long title', 1180, buildFixtures(true, 'en')),
  {
    name: 'phone-place',
    title: '手机 · 全部根话题页：含图片摘要、置顶未读、99+、长标题、短链接',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/topics/root',
    fixtures: buildFixtures(isEn),
    render: placeScreen,
  },
  {
    name: 'phone-place-en',
    title: 'Phone · root topics place page in English (with Image: summary)',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/topics/root',
    fixtures: buildFixtures(true, 'en'),
    render: placeScreen,
  },
]);

export default designFrames;
