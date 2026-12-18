// Settings · Direct messages: the bind code, then every user bound on each platform with their route.
import { UserList } from '@/components/steps/UserList';

import { frames } from '../../frame';
import { bot, owner, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentCatalog, modelMenusApi } from '../agents/fixtures';
import {
  bindCodesApi,
  scopeSettingsApi,
  settingsConfig,
  settingsFixtures,
  settingsPage,
  usersApi,
} from './fixtures';

const page = settingsPage('platforms/users', <UserList />);
const fixtures = settingsFixtures({ ...scopeSettingsApi, ...usersApi, ...bindCodesApi });

const allImConfig = {
  ...settingsConfig,
  platforms: {
    ...settingsConfig.platforms,
    enabled: ['slack', 'discord', 'telegram', 'lark', 'wechat'],
  },
  lark: { app_id: 'cli_demo', has_app_secret: true, require_mention: false, require_bind: false },
  wechat: { has_bot_token: true },
};

const dmBots = [
  bot('main', '奶酪包', "The user's main Bot and first point of contact.", { kind: 'mascot' }),
];

const memberCapabilities = {
  ...owner,
  is_instance_owner: false,
  can_manage_access_members: false,
};

const dmUser = (displayName: string, extra: Record<string, unknown> = {}) => ({
  display_name: displayName,
  display_name_custom: false,
  is_admin: false,
  bound_at: '2026-12-10T08:00:00.000Z',
  enabled: true,
  show_message_types: ['assistant'],
  custom_cwd: '',
  routing: { agent_name: null, model: null, reasoning_effort: null, bot_handle: 'main' },
  expected_agent_name: null,
  expected_bot_handle: 'main',
  bot_available: true,
  ...extra,
});

const allImScopeApi: Record<string, unknown> = {
  '/api/config': allImConfig,
  ...scopeSettingsApi,
  '/api/settings?platform=lark': { channels: {}, agent_catalog: agentCatalog },
  '/api/settings?platform=wechat': { channels: {}, agent_catalog: agentCatalog },
  ...bindCodesApi,
};

const mixedUsersApi: Record<string, unknown> = {
  '/api/users?platform=slack': {
    ok: true,
    users: {
      U0E0FM3QT: dmUser('Alex Liu', { is_admin: true, bound_at: '2026-12-01T08:00:00.000Z' }),
    },
  },
  '/api/users?platform=wechat': {
    ok: true,
    users: {
      'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': dmUser('', { bound_at: '2026-12-05T08:00:00.000Z' }),
    },
  },
  '/api/users?platform=discord': {
    ok: true,
    users: {
      '749794605024936027': dmUser('749794605024936027', {
        bound_at: '2026-12-06T08:00:00.000Z',
        routing: { agent_name: 'opencode', model: null, reasoning_effort: null, bot_handle: null },
        expected_agent_name: 'opencode',
        expected_bot_handle: null,
        bot_available: undefined,
      }),
    },
  },
  '/api/users?platform=lark': {
    ok: true,
    users: {
      ou_158856a9bc12: dmUser('产品小陈', {
        display_name_custom: true,
        bound_at: '2026-12-07T08:00:00.000Z',
      }),
    },
  },
  '/api/users?platform=telegram': { ok: true, users: {} },
};

const mixedFixtures = (
  userOverrides: Record<string, unknown> = {},
  extra: WorkbenchFixtures = {},
): WorkbenchFixtures =>
  settingsFixtures(
    { ...allImScopeApi, ...mixedUsersApi, ...userOverrides },
    { bots: dmBots, ...extra },
  );

const twoUnnamedUsersApi: Record<string, unknown> = {
  '/api/users?platform=slack': {
    ok: true,
    users: {
      U0E0FM3QT: dmUser('Alex Liu', { is_admin: true, bound_at: '2026-12-01T08:00:00.000Z' }),
    },
  },
  '/api/users?platform=wechat': {
    ok: true,
    users: {
      'o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat': dmUser('', { bound_at: '2026-12-05T08:00:00.000Z' }),
      'o9cq800xK2mN7qLpR4sTuVwXyZ12@im.wechat': dmUser('WeChat User', { bound_at: '2026-12-09T08:00:00.000Z' }),
    },
  },
  '/api/users?platform=discord': { ok: true, users: {} },
  '/api/users?platform=lark': { ok: true, users: {} },
  '/api/users?platform=telegram': { ok: true, users: {} },
};

const designFrames = frames([
  {
    name: 'default',
    title: '设置 · 私聊 · 已绑定用户',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/platforms/users',
    fixtures,
    render: page,
  },
  {
    name: 'mixed-names',
    title: '设置 · 私聊 · 实名、备注与未命名私聊混排',
    width: 1440,
    height: 960,
    status: 'shipped',
    route: '/settings/platforms/users',
    fixtures: mixedFixtures(),
    render: page,
  },
  {
    name: 'two-unnamed',
    title: '设置 · 私聊 · 同平台两位未命名用户序号区分',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/platforms/users',
    fixtures: settingsFixtures({ ...allImScopeApi, ...twoUnnamedUsersApi }, { bots: dmBots }),
    render: page,
  },
  {
    name: 'expanded',
    title: '设置 · 私聊 · 展开用户（平台名称备注框）',
    width: 1440,
    height: 1120,
    status: 'shipped',
    // The deep link a chat uses to open one user's row.
    route: '/settings/platforms/users?platform=slack&user=U04ALEXLIU',
    fixtures,
    render: page,
  },
  {
    name: 'expanded-unnamed',
    title: '设置 · 私聊 · 展开未命名微信私聊（空备注框）',
    width: 1440,
    height: 1120,
    status: 'shipped',
    route: '/settings/platforms/users?platform=wechat&user=o9cq800wPaRTvvjcyu2rceLrVCpg%40im.wechat',
    fixtures: mixedFixtures(),
    render: page,
  },
  {
    name: 'expanded-custom',
    title: '设置 · 私聊 · 展开已自定义备注名',
    width: 1440,
    height: 1120,
    status: 'shipped',
    route: '/settings/platforms/users?platform=lark&user=ou_158856a9bc12',
    fixtures: mixedFixtures(),
    render: page,
  },
  {
    name: 'expanded-locked',
    title: '设置 · 私聊 · 非所有者只读锁定',
    width: 1440,
    height: 1020,
    status: 'shipped',
    route: '/settings/platforms/users?platform=lark&user=ou_158856a9bc12',
    fixtures: mixedFixtures({}, { capabilities: memberCapabilities, instanceRole: 'member' }),
    render: page,
  },
  {
    name: 'empty',
    title: '设置 · 私聊 · 还没有用户',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/platforms/users',
    fixtures: settingsFixtures({
      ...scopeSettingsApi,
      '/api/users': { ok: true, users: {} },
      '/api/bind-codes': { ok: true, bind_codes: [] },
    }),
    render: page,
  },
  {
    name: 'route-picker',
    title: '设置 · 私聊 · Agent 路由选择器（三栏级联）',
    width: 1440,
    height: 1120,
    status: 'shipped',
    // Marc's route runs the reviewer Agent on Claude Code, so all three columns have choices.
    route: '/settings/platforms/users?platform=telegram&user=58181121',
    fixtures: { ...fixtures, api: { ...fixtures.api, ...modelMenusApi } },
    click: ['button[aria-haspopup="dialog"]:has-text("reviewer")'],
    render: page,
  },
  {
    name: 'phone',
    title: '设置 · 私聊 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/settings/platforms/users',
    fixtures,
    render: page,
  },
  {
    name: 'phone-expanded',
    title: '设置 · 私聊 · 手机展开备注名',
    width: 390,
    height: 960,
    status: 'shipped',
    route: '/settings/platforms/users?platform=wechat&user=o9cq800wPaRTvvjcyu2rceLrVCpg%40im.wechat',
    fixtures: mixedFixtures(),
    render: page,
  },
]);

export default designFrames;
