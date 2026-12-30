// Archive and Bring back (找回): reversible archive confirmation dialog, quiet
// "Archived · N" footer row on phone and desktop sidebar, /archived page, and
// the archived chat bottom bar. Drawn strictly from shipped components and fixtures.
import { ArchiveSessionDialog } from '@/components/workbench/ArchiveSessionDialog';
import { ArchivedChatBar } from '@/components/workbench/ArchivedChatBar';
import { ArchivedChatsPage } from '@/components/workbench/ArchivedChatsPage';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import type { ArchivedChatRow } from '@/context/ApiContext';

import { frames } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { agentSays, at, CHAT_ID, chatFixtures, chatPhone, chatRoute, userSays } from '../chat/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const noopAsync = async () => undefined;
const noop = () => undefined;

const archivedRows: ArchivedChatRow[] = [
  {
    id: 'toparch0001',
    title: '下周发布节奏与移动端交互验收清单',
    project_id: 'proj_avibe',
    project_name: 'Avibe',
    archived_at: at(45),
    restorable: true,
    code: null,
    partner: 'pm',
  },
  {
    id: 'toparch0002',
    title: '依赖升级与远程权限边界复核',
    project_id: 'proj_infra',
    project_name: 'Cloud Tunnel',
    archived_at: at(60 * 3),
    restorable: true,
    code: null,
    partner: 'cso',
  },
  {
    id: 'sesarch0001',
    title: '推送延迟排查',
    project_id: 'proj_infra',
    project_name: 'Cloud Tunnel',
    archived_at: at(60 * 5),
    restorable: true,
    code: null,
    partner: null,
  },
  {
    id: 'toparch0003',
    title: '桌面端夜间模式背景渐变卡顿复现记录',
    project_id: null,
    project_name: null,
    archived_at: at(60 * 10),
    restorable: true,
    code: null,
    partner: 'main',
  },
  {
    id: 'toparch0004',
    title: '旧伙伴的周报',
    project_id: null,
    project_name: null,
    archived_at: at(60 * 18),
    restorable: true,
    code: null,
    partner: 'retired_bot',
    partner_name: '调研伙伴',
  },
  {
    id: 'sesarch0003',
    title: '发布前清点',
    project_id: null,
    project_name: null,
    archived_at: at(60 * 26),
    restorable: true,
    code: null,
    partner: null,
  },
  {
    id: 'sesarch0004',
    title: '旧版本迁移方案',
    project_id: 'proj_legacy',
    project_name: 'Legacy Sync',
    archived_at: at(60 * 24 * 4),
    restorable: false,
    code: 'project_archived',
    partner: null,
  },
];

const archivedPageFixtures = workbenchFixtures(
  {
    '/api/archived-chats?limit=0': { total: 90, rows: [], next: null },
    '/api/archived-chats?limit=30': { total: 90, rows: archivedRows, next: null },
  },
  { topicList: true },
);

const listWithArchivedFixtures = workbenchFixtures(
  {
    '/api/archived-chats?limit=0': { total: 90, rows: [], next: null },
  },
  { topicList: true },
);

const designFrames = frames([
  {
    name: 'confirm-all',
    title: 'Archive confirm — Tasks, Watches, Show Page, running work & queue',
    status: 'shipped',
    width: 460,
    height: 360,
    fixtures: workbenchFixtures(
      {
        [`/api/sessions/${CHAT_ID}/archive-preview`]: {
          tasks: 2,
          watches: 1,
          runs: 1,
          queued: 2,
          show_page_online: true,
        },
      },
    ),
    render: () => (
      <div className="relative h-full w-full bg-background">
        <ArchiveSessionDialog
          sessionId={CHAT_ID}
          sessionTitle="移动端交互设计"
          open
          onOpenChange={noop}
          onConfirm={noopAsync}
        />
      </div>
    ),
  },
  {
    name: 'confirm-plain',
    title: 'Archive confirm — no bound Tasks, Watches, Show Page or running work',
    status: 'shipped',
    width: 460,
    height: 260,
    fixtures: workbenchFixtures(
      {
        [`/api/sessions/${CHAT_ID}/archive-preview`]: {
          tasks: 0,
          watches: 0,
          runs: 0,
          queued: 0,
          show_page_online: false,
        },
      },
    ),
    render: () => (
      <div className="relative h-full w-full bg-background">
        <ArchiveSessionDialog
          sessionId={CHAT_ID}
          sessionTitle="移动端交互设计"
          open
          onOpenChange={noop}
          onConfirm={noopAsync}
        />
      </div>
    ),
  },
  {
    name: 'phone-entry',
    title: 'Phone list — quiet Archived · N row at the end',
    status: 'shipped',
    width: 390,
    height: 740,
    route: '/projects',
    fixtures: listWithArchivedFixtures,
    render: phoneShell('/projects', <ProjectsPage />),
  },
  {
    name: 'sidebar-entry',
    title: 'Desktop sidebar — quiet Archived · N row at the end',
    status: 'shipped',
    width: 280,
    height: 680,
    route: '/projects',
    fixtures: listWithArchivedFixtures,
    render: () => (
      <SidebarColumn>
        <WorkbenchSidebar />
      </SidebarColumn>
    ),
  },
  {
    name: 'archived-page-phone',
    title: 'Archived page (/archived) — phone',
    status: 'shipped',
    width: 390,
    height: 740,
    route: '/archived',
    fixtures: archivedPageFixtures,
    render: phoneShell('/archived', <ArchivedChatsPage />),
  },
  {
    name: 'archived-page-desktop',
    title: 'Archived page (/archived) — desktop (1440)',
    status: 'shipped',
    width: 1440,
    height: 820,
    route: '/archived',
    fixtures: archivedPageFixtures,
    render: () => <DesktopScreen page={<ArchivedChatsPage />} />,
  },
  {
    name: 'archived-page-narrow',
    title: 'Archived page (/archived) — narrow desktop / tablet (834)',
    status: 'shipped',
    width: 834,
    height: 740,
    route: '/archived',
    fixtures: archivedPageFixtures,
    render: () => <DesktopScreen page={<ArchivedChatsPage />} />,
  },
  {
    name: 'chat-bar-restorable',
    title: 'Archived chat on phone — Archived label + Bring back button',
    status: 'shipped',
    width: 390,
    height: 740,
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { status: 'archived' },
      messages: [
        userSays('把导航栏的圆角收窄一点。', 90),
        agentSays('已经调到 12px，并同步到移动端和侧边栏。', 88),
      ],
    }),
    render: chatPhone,
  },
  {
    name: 'chat-bar-project-archived',
    title: 'Archived chat bar — owning Project also archived',
    status: 'shipped',
    width: 480,
    height: 150,
    fixtures: workbenchFixtures(),
    render: () => (
      <div className="flex h-full flex-col justify-end bg-background">
        <ArchivedChatBar
          canRestore
          projectArchived
          projectName="Legacy Sync"
          onRestore={noop}
        />
      </div>
    ),
  },
  {
    name: 'chat-bar-not-restorable',
    title: 'Archived chat bar — non-restorable (chat-app or partner main chat)',
    status: 'shipped',
    width: 480,
    height: 110,
    fixtures: workbenchFixtures(),
    render: () => (
      <div className="flex h-full flex-col justify-end bg-background">
        <ArchivedChatBar canRestore={false} onRestore={noop} />
      </div>
    ),
  },
]);

export default designFrames;
