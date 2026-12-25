// Legacy Projects list (topic-list switch OFF) with the "Not in a Project"
// (`不在项目里的会话`) group rendered behind the last Project on both desktop
// sidebar and phone, built from shipped components.
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import { UNSCOPED_SESSIONS_KEY } from '@/context/WorkbenchProjectsContext';

import { frames } from '../../frame';
import { demoProjects, demoSessions, mainBot, session } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { phoneProjects, phoneSessions } from '../mobile/fixtures';
import { phoneShell, workbenchFixtures } from './fixtures';

const standaloneRow = (
  id: string,
  title: string,
  extra?: Partial<ReturnType<typeof session>>,
) => ({
  ...session(id, '', title, extra),
  project_id: null,
  scope_id: null,
});

const unscopedSessions = [
  standaloneRow('ses_unscoped_pin', '周末短途攻略整理', {
    pinned: true,
    unread: 2,
    last_active_at: '2026-12-25T09:10:00Z',
  }),
  standaloneRow('ses_unscoped_run', '核对账单和报销清单', {
    agent_status: 'running',
    last_active_at: '2026-12-25T08:45:00Z',
  }),
  standaloneRow('ses_unscoped_idle', '整理读书摘录', {
    last_active_at: '2026-12-24T18:20:00Z',
  }),
];

const sidebar = () => (
  <SidebarColumn>
    <WorkbenchSidebar />
  </SidebarColumn>
);

const phone = phoneShell('/projects', <ProjectsPage />);

const designFrames = frames([
  {
    name: 'sidebar-expanded',
    title: '侧边栏 · 不在项目里的会话 · 展开（置顶、未读、运行中、加载更多）',
    width: 248,
    height: 760,
    status: 'shipped',
    fixtures: {
      projects: demoProjects,
      bots: [mainBot],
      sessionsByProject: {
        ...demoSessions,
        [UNSCOPED_SESSIONS_KEY]: unscopedSessions,
      },
      expandedProjects: ['proj_avibe', UNSCOPED_SESSIONS_KEY],
      moreSessions: [UNSCOPED_SESSIONS_KEY],
      unreadBySession: { ses_unscoped_pin: 2 },
    },
    render: sidebar,
  },
  {
    name: 'sidebar-folded',
    title: '侧边栏 · 不在项目里的会话 · 收起',
    width: 248,
    height: 640,
    status: 'shipped',
    fixtures: {
      projects: demoProjects,
      bots: [mainBot],
      sessionsByProject: {
        ...demoSessions,
        [UNSCOPED_SESSIONS_KEY]: unscopedSessions,
      },
      expandedProjects: ['proj_avibe'],
      unreadBySession: { ses_unscoped_pin: 2 },
    },
    render: sidebar,
  },
  {
    name: 'phone-expanded',
    title: '手机 · 项目页 · 不在项目里的会话 · 展开',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/projects',
    fixtures: workbenchFixtures(
      {},
      {
        projects: phoneProjects,
        sessionsByProject: {
          ...phoneSessions,
          [UNSCOPED_SESSIONS_KEY]: unscopedSessions,
        },
        expandedProjects: ['proj_avibe', UNSCOPED_SESSIONS_KEY],
        moreSessions: [UNSCOPED_SESSIONS_KEY],
        unreadBySession: { ses_demo_cache: 1, ses_unscoped_pin: 2 },
      },
    ),
    render: phone,
  },
  {
    name: 'phone-folded',
    title: '手机 · 项目页 · 不在项目里的会话 · 收起',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/projects',
    fixtures: workbenchFixtures(
      {},
      {
        projects: phoneProjects,
        sessionsByProject: {
          ...phoneSessions,
          [UNSCOPED_SESSIONS_KEY]: unscopedSessions,
        },
        expandedProjects: ['proj_avibe'],
        moreSessions: [UNSCOPED_SESSIONS_KEY],
        unreadBySession: { ses_demo_cache: 1, ses_unscoped_pin: 2 },
      },
    ),
    render: phone,
  },
]);

export default designFrames;
