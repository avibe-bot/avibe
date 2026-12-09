// Item 2: Apps / Library entry for a read-only Viewer vs a Member (desktop and phone, Chinese).
// A Viewer cannot edit the Dock or use Files/Terminal/Editor, yet can browse and open Show Pages;
// the Apps entry and Library stay reachable read-only while Members retain the full Apps + ShowPage surface.
import { LibraryApp } from '@/apps/LibraryApp';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { Workbench } from '@/components/Workbench';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

import { frames } from '../../frame';
import { showPages, showPagesApi } from '../show-pages/fixtures';
import { phoneShell } from '../workbench/fixtures';
import { appsFixtures, pinnedDock, win, windowLayout } from './fixtures';

const VIEWER_CAPS: InstanceCapabilities = {
  ...DENIED_INSTANCE_CAPABILITIES,
  can_read_instance: true,
  can_use_show_pages: true,
};

const MEMBER_CAPS: InstanceCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES,
  is_instance_owner: false,
  can_manage_access_members: false,
  can_use_model_hub_reset_cards: false,
};

const readOnlyShowPages = showPages.map((page) => ({
  ...page,
  can_manage: false,
  can_publish_public: false,
}));

const home = phoneShell('/', <Workbench />);
const viewerHome = phoneShell('/projects', <ProjectsPage />);
const libraryPhone = phoneShell('/apps/library', <LibraryApp />);
const openMobileApps = ['role=button[name="{t:nav.apps}"]'];

const desktopLibraryWindow = windowLayout([
  win(1, 'library', { x: 280, y: 56, width: 1080, height: 740 }),
]);

const memberDesktopLibraryWindow = windowLayout([
  win(1, 'library', { x: 280, y: 56, width: 1080, height: 740 }, { params: { initialTab: 'showpages' } }),
]);

const viewerSessionApi = {
  '/api/session': {
    remote: true,
    authenticated: true,
    email: 'viewer@example.test',
    instance_kind: 'organization',
    instance_role: 'viewer',
    capabilities: VIEWER_CAPS,
    authorization_state: 'current',
  },
  ...showPagesApi(readOnlyShowPages),
};

const memberSessionApi = {
  '/api/session': {
    remote: true,
    authenticated: true,
    email: 'member@example.test',
    instance_kind: 'organization',
    instance_role: 'member',
    capabilities: MEMBER_CAPS,
    authorization_state: 'current',
  },
  '/api/dock': { ok: true, dock: pinnedDock() },
  '/api/home/preferences': {
    ok: true,
    preferences: { setup_later_on: null, setup_not_needed: [], tip_hidden_on: null, tips_enabled: true },
  },
  ...showPagesApi(showPages),
};

const designFrames = frames([
  {
    name: 'viewer-desktop',
    title: '查看者 · 桌面 · 应用入口与只读应用库（ShowPage）',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/projects',
    fixtures: appsFixtures(viewerSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'viewer',
      capabilities: VIEWER_CAPS,
      bots: [],
      storage: desktopLibraryWindow,
    }),
    wait: 800,
    render: viewerHome,
  },
  {
    name: 'member-desktop',
    title: '管理者 · 桌面 · 应用入口与完整应用库（ShowPage）',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/',
    fixtures: appsFixtures(memberSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'member',
      capabilities: MEMBER_CAPS,
      bots: [],
      storage: memberDesktopLibraryWindow,
    }),
    wait: 800,
    render: home,
  },
  {
    name: 'viewer-phone-drawer',
    title: '查看者 · 手机 · 底部「应用」抽屉（只读应用库入口）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/projects',
    fixtures: appsFixtures(viewerSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'viewer',
      capabilities: VIEWER_CAPS,
      bots: [],
    }),
    click: openMobileApps,
    wait: 400,
    render: viewerHome,
  },
  {
    name: 'viewer-phone',
    title: '查看者 · 手机 · 只读应用库（ShowPage）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/apps/library',
    fixtures: appsFixtures(viewerSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'viewer',
      capabilities: VIEWER_CAPS,
      bots: [],
    }),
    wait: 800,
    render: libraryPhone,
  },
  {
    name: 'member-phone-drawer',
    title: '管理者 · 手机 · 底部「应用」抽屉（同步应用栏）',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/',
    fixtures: appsFixtures(memberSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'member',
      capabilities: MEMBER_CAPS,
      bots: [],
    }),
    click: openMobileApps,
    wait: 400,
    render: home,
  },
  {
    name: 'member-phone',
    title: '管理者 · 手机 · 完整应用库',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light'],
    route: '/apps/library',
    fixtures: appsFixtures(memberSessionApi, {
      instanceKind: 'organization',
      instanceRole: 'member',
      capabilities: MEMBER_CAPS,
      bots: [],
    }),
    wait: 800,
    render: libraryPhone,
  },
]);

export default designFrames;
