// Settings · IM Bot binding (shipped): bind a group/channel, Telegram topic, or bound DM user to a Bot instead of an Agent.
// Renders the shipped ChannelList and UserList components against fixtures.
import { ChannelList } from '@/components/steps/ChannelList';
import { UserList } from '@/components/steps/UserList';

import { frames, type FrameSpec } from '../../frame';
import { bot, owner, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentCatalog } from '../agents/fixtures';
import {
  bindCodesApi,
  platformChannelsApi,
  scopeSettings,
  scopeSettingsApi,
  settingsFixtures,
  settingsPage,
  usersApi,
} from './fixtures';

const orange = bot('main', '阿橙', "The user's main Bot and first point of contact.", { kind: 'emoji', emoji: '🍊', hue: 30 });
const pm = bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 });
const cso = bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 });
const research = bot('research', '市场研究员', '竞品与市场动态，每周五一份简报，重点看海外三家的定价、功能更新和招聘动向', { kind: 'emoji', emoji: '🔭', hue: 265 });
const bots = [orange, pm, cso, research];

const memberCapabilities = {
  ...owner,
  is_instance_owner: false,
  can_manage_access_members: false,
};

const botChannel = (handle: string, extra: Record<string, unknown> = {}) => ({
  enabled: true,
  show_message_types: ['assistant'],
  custom_cwd: null,
  routing: {
    agent_name: null,
    model: null,
    reasoning_effort: null,
    bot_handle: handle,
  },
  expected_agent_name: null,
  expected_bot_handle: handle,
  bot_available: true,
  require_mention: true,
  require_bind: true,
  ...extra,
});

const groupsApi = (
  slackOverrides: Record<string, unknown> = {},
  extraApi: Record<string, unknown> = {},
): Record<string, unknown> => ({
  ...scopeSettingsApi,
  ...platformChannelsApi,
  '/api/settings?platform=slack': {
    ...scopeSettings.slack,
    channels: {
      ...scopeSettings.slack.channels,
      ...slackOverrides,
    },
  },
  '/api/settings?platform=telegram': {
    ...scopeSettings.telegram,
    channels: {
      '-1002233445566': botChannel('pm'),
    },
  },
  ...extraApi,
});

const groupsFixtures = (
  slackOverrides: Record<string, unknown> = {},
  extra: WorkbenchFixtures = {},
  extraApi: Record<string, unknown> = {},
): WorkbenchFixtures =>
  settingsFixtures(groupsApi(slackOverrides, extraApi), {
    bots,
    ...extra,
  });

const proposedBotSentenceCopy: NonNullable<WorkbenchFixtures['copy']> = {
  'channelList.botSentenceBoundMention': {
    zh: '绑定用户在{{place}}里 @ {{bot}}的话，都进它的同一个对话；标为管理员的用户会被当作你本人。对其他人，它知道说话的不是你，帮到什么程度由它判断。它带着你和它聊过的全部记忆。',
    en: 'Messages from bound users who @mention {{bot}} in {{place}} go into the same conversation you have with it; users marked as admins are treated as you. For everyone else, it knows the speaker is not you and judges how far to help. It carries everything you and it have talked about.',
  },
  'channelList.botSentenceDmMember': {
    zh: '{{user}} 的私聊会进{{bot}}的同一个对话；它知道对方不是你，帮到什么程度由它判断。它带着你和它聊过的全部记忆。',
    en: 'Direct messages from {{user}} go into the same conversation you have with {{bot}}; it knows this is not you and judges how far to help. It carries everything you and it have talked about.',
  },
};

const groupsPage = settingsPage('platforms/groups', <ChannelList isPage />);
const usersPage = settingsPage('platforms/users', <UserList />);
const groupsRoute = '/settings/platforms/groups';
const D = { width: 1440, height: 1000, route: groupsRoute, status: 'shipped' as const };

const designFrames: FrameSpec[] = frames([
  // 1. Choosing: 伙伴 is picked, no Bot yet: nothing is saved until one is chosen; the list is the user's Bots.
  {
    ...D,
    name: 'groups-choose',
    title: '群组 · 选了「伙伴」，还没选是谁：列出你的伙伴（归档的不在里面）',
    fixtures: groupsFixtures(),
    click: ['text=ai-bots', 'role=radio[name="{t:channelList.bindTargetBot}"]'],
    render: groupsPage,
  },
  // 2. Bound: two titled columns (谁来回应 | 谁能和它说话); the binding sentence lives behind ⓘ beside 仅绑定用户.
  {
    ...D,
    name: 'groups-bot-m',
    title: '群组 · 已绑定伙伴（双列）',
    fixtures: groupsFixtures({ C04AIBOTS: botChannel('main', { require_bind: true }) }),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  {
    ...D,
    name: 'groups-bot-info',
    title: '群组 · 已绑定伙伴 · 点开「仅绑定用户」旁的 ⓘ 说明（绿色提示行不被遮挡）',
    fixtures: groupsFixtures(
      { C04AIBOTS: { ...scopeSettings.slack.channels.C04AIBOTS, enabled: false } },
      {},
      {
        'PATCH /api/settings/scope': {
          ok: true,
          settings: botChannel('main', { require_bind: true }),
        },
      },
    ),
    click: [
      'div.rounded-xl:has-text("ai-bots") >> role=switch >> nth=0',
      'role=button[name="{t:channelList.botBindingInfoLabel}"]',
    ],
    render: groupsPage,
  },
  {
    ...D,
    name: 'groups-bot-picker',
    title: '群组 · 伙伴选择器打开：名字一行、说明一行（仅说明截断）',
    fixtures: groupsFixtures({ C04AIBOTS: botChannel('research', { require_bind: true }) }),
    click: ['text=ai-bots', 'button[aria-expanded]:has-text("市场研究员")'],
    render: groupsPage,
  },
  {
    ...D,
    name: 'groups-bot-m-open',
    title: '群组 · 已绑定伙伴 · 关掉「仅绑定用户」：ⓘ 说明跟着变成「任何人」',
    fixtures: groupsFixtures({ C04AIBOTS: botChannel('main', { require_bind: false }) }),
    click: ['text=ai-bots', 'role=button[name="{t:channelList.botBindingInfoLabel}"]'],
    render: groupsPage,
  },
  // 2b. Owner enables a newly discovered group: PATCH sends default_bot_on_enable, server binds main Bot + 仅绑定用户 on.
  {
    ...D,
    name: 'groups-just-enabled',
    title: '群组 · 所有者刚启用一个群：默认绑到主伙伴，「仅绑定用户」同时打开',
    fixtures: groupsFixtures(
      {},
      {},
      {
        'PATCH /api/settings/scope': {
          ok: true,
          settings: botChannel('main', { require_bind: true }),
        },
      },
    ),
    click: ['div.rounded-xl:has-text("release-notes") >> role=switch >> nth=0'],
    render: groupsPage,
  },
  {
    ...D,
    name: 'groups-just-enabled-member',
    title: '群组 · 同一个刚启用的群，成员（非所有者）看到的：整块锁住',
    fixtures: groupsFixtures(
      { C07RELEASE: botChannel('main', { require_bind: true }) },
      { capabilities: memberCapabilities, instanceRole: 'member' },
    ),
    click: ['text=release-notes'],
    render: groupsPage,
  },
  // 3. The Agent side: as today, with 绑定到 placed at the top.
  {
    ...D,
    name: 'groups-agent',
    title: '群组 · 绑定到 Agent：和今天一样，只是「绑定到」放在最上面',
    fixtures: groupsFixtures(),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  // 4. Archived Bot: never shown as an Agent; messages here are not delivered.
  {
    ...D,
    name: 'groups-unavailable',
    title: '群组 · 绑定的伙伴已归档：说清楚，消息不送达，不悄悄改成 Agent',
    fixtures: groupsFixtures({
      C04AIBOTS: botChannel('ledger', { bot_available: false, require_bind: true }),
    }),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  // 5. Member (non-owner): a Bot-bound room is locked whole; an Agent room stays editable with only 伙伴 locked.
  {
    ...D,
    name: 'groups-member',
    title: '群组 · 成员（非所有者）· 已绑伙伴的群：整块锁住，一句原因',
    fixtures: groupsFixtures(
      { C04AIBOTS: botChannel('main', { require_bind: true }) },
      { capabilities: memberCapabilities, instanceRole: 'member' },
    ),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  {
    ...D,
    name: 'groups-member-agent',
    title: '群组 · 成员（非所有者）· 绑 Agent 的群：和今天一样能改，只有「伙伴」锁住',
    fixtures: groupsFixtures(
      {},
      { capabilities: memberCapabilities, instanceRole: 'member' },
    ),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  // 6. 409 conflict: toast shown and panel reloaded with stored Bot.
  {
    ...D,
    name: 'groups-conflict',
    title: '群组 · 保存时已在别处被改（409）：提示条，面板显示现在存着的',
    fixtures: groupsFixtures(
      { C04AIBOTS: botChannel('pm', { require_bind: true }) },
      { toasts: [{ key: 'channelList.routeChangedElsewhere', type: 'error' }] },
    ),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  // 7. Telegram topic bound to a Bot.
  {
    ...D,
    height: 1560,
    name: 'topic-bot',
    title: 'Telegram 话题 · 一个话题绑定到伙伴（话题里同样的选择）',
    fixtures: groupsFixtures(
      {},
      {},
      {
        '/api/telegram/chats': {
          ok: true,
          channels: [
            {
              id: '-1001987654321',
              name: '研发论坛',
              type: 'supergroup',
              supports_topics: true,
              topics: [
                { id: '1', name: 'General' },
                { id: '42', name: '发版' },
                { id: '57', name: '竞品' },
              ],
            },
          ],
        },
        '/api/settings?platform=telegram': {
          channels: {
            '-1001987654321': {
              enabled: true,
              show_message_types: ['assistant'],
              custom_cwd: '',
              routing: { agent_name: 'vibey', model: null, reasoning_effort: null, bot_handle: null },
              expected_agent_name: 'vibey',
              expected_bot_handle: null,
              require_mention: true,
              require_bind: false,
            },
          },
          threads: {
            '-1001987654321': {
              '57': botChannel('research', { require_bind: true, require_mention: true }),
            },
          },
          agent_catalog: agentCatalog,
        },
      },
    ),
    click: ['text=研发论坛', 'role=button[name="{t:channelList.topicExpand}"]'],
    render: groupsPage,
  },
  // 8. Bound DM user (admin): no 仅绑定用户 switch; ⓘ sits on the 伙伴 row with the admin DM sentence.
  {
    ...D,
    name: 'dm-bot',
    title: '私聊 · 一位用户绑定到伙伴（没有「仅绑定用户」开关，ⓘ 在「伙伴」行）',
    route: '/settings/platforms/users?platform=slack&user=U04ALEXLIU',
    fixtures: settingsFixtures(
      {
        ...scopeSettingsApi,
        ...usersApi,
        ...bindCodesApi,
        '/api/users?platform=slack': {
          ok: true,
          users: {
            U04ALEXLIU: {
              ...usersApi['/api/users?platform=slack'].users.U04ALEXLIU,
              ...botChannel('main'),
            },
          },
        },
      },
      { bots },
    ),
    render: usersPage,
  },
  {
    ...D,
    name: 'dm-bot-info',
    title: '私聊 · 已绑定伙伴 · 点开「伙伴」旁的 ⓘ 说明',
    route: '/settings/platforms/users?platform=slack&user=U04ALEXLIU',
    fixtures: settingsFixtures(
      {
        ...scopeSettingsApi,
        ...usersApi,
        ...bindCodesApi,
        '/api/users?platform=slack': {
          ok: true,
          users: {
            U04ALEXLIU: {
              ...usersApi['/api/users?platform=slack'].users.U04ALEXLIU,
              ...botChannel('main'),
            },
          },
        },
      },
      { bots },
    ),
    click: ['role=button[name="{t:channelList.botBindingInfoLabel}"]'],
    render: usersPage,
  },
  // 8b. Newly bound non-admin DM user routed to the main Bot by default.
  {
    ...D,
    name: 'dm-just-bound',
    title: '私聊 · 刚绑定的一位用户（不是管理员）：默认绑到主伙伴',
    route: '/settings/platforms/users?platform=telegram&user=58181121',
    fixtures: settingsFixtures(
      {
        ...scopeSettingsApi,
        ...usersApi,
        ...bindCodesApi,
        '/api/users?platform=telegram': {
          ok: true,
          users: {
            '58181121': {
              ...usersApi['/api/users?platform=telegram'].users['58181121'],
              ...botChannel('main'),
            },
          },
        },
      },
      { bots },
    ),
    render: usersPage,
  },
  // 8d. Proposed botSentence copy (PR #5859 follow-up): group (Bound only, Require @mention) and DM non-admin member with ⓘ open.
  {
    ...D,
    width: 1440,
    height: 1000,
    themes: ['light', 'dark'],
    status: 'proposed',
    name: 'bot-sentence-group',
    title: '群组 · 仅绑定用户 + 需要 @提及 · ⓘ 说明新文案（待确认）',
    fixtures: groupsFixtures(
      { C04AIBOTS: botChannel('main', { require_bind: true, require_mention: true }) },
      { copy: proposedBotSentenceCopy },
    ),
    click: ['text=ai-bots', 'role=button[name="{t:channelList.botBindingInfoLabel}"]'],
    render: groupsPage,
  },
  {
    ...D,
    width: 1440,
    height: 1000,
    themes: ['light', 'dark'],
    status: 'proposed',
    name: 'bot-sentence-dm-member',
    title: '私聊 · 非管理员用户 · ⓘ 说明新文案（待确认）',
    route: '/settings/platforms/users?platform=telegram&user=58181121',
    fixtures: settingsFixtures(
      {
        ...scopeSettingsApi,
        ...usersApi,
        ...bindCodesApi,
        '/api/users?platform=telegram': {
          ok: true,
          users: {
            '58181121': {
              ...usersApi['/api/users?platform=telegram'].users['58181121'],
              ...botChannel('main'),
            },
          },
        },
      },
      { bots, copy: proposedBotSentenceCopy },
    ),
    click: ['role=button[name="{t:channelList.botBindingInfoLabel}"]'],
    render: usersPage,
  },
  // 8c. Bind-code card description (approved 12-16 18:21): shipped UserList reads the main Bot from BotsContext.
  ...([['dm-bind-code', 1440, 1000], ['phone-dm-bind-code', 390, 844]] as const).map(([name, width, height]) => ({
    ...D,
    name,
    width,
    height,
    title: `私聊 · 绑定码卡片：用这个码绑定的人到哪里${width === 390 ? ' · 手机' : ''}`,
    route: '/settings/platforms/users',
    fixtures: settingsFixtures(
      { ...scopeSettingsApi, ...usersApi, ...bindCodesApi },
      { bots },
    ),
    render: usersPage,
  })),
  // 9. Phone: the same two sections stacked (谁来回应 then 谁能和它说话).
  {
    ...D,
    width: 390,
    height: 1100,
    name: 'phone-groups-bot',
    title: '手机 · 群组 · 已绑定伙伴',
    fixtures: groupsFixtures({ C04AIBOTS: botChannel('main', { require_bind: true }) }),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  {
    ...D,
    width: 390,
    height: 1100,
    name: 'phone-groups-bot-info',
    title: '手机 · 群组 · 点开 ⓘ 说明（不遮挡绿色提示行、距视口边 >= 16px）',
    fixtures: groupsFixtures(
      { C04AIBOTS: { ...scopeSettings.slack.channels.C04AIBOTS, enabled: false } },
      {},
      {
        'PATCH /api/settings/scope': {
          ok: true,
          settings: botChannel('main', { require_bind: true }),
        },
      },
    ),
    click: [
      'div.rounded-xl:has-text("ai-bots") >> role=switch >> nth=0',
      'role=button[name="{t:channelList.botBindingInfoLabel}"]',
    ],
    render: groupsPage,
  },
  {
    ...D,
    width: 390,
    height: 1300,
    name: 'phone-groups-agent',
    title: '手机 · 群组 · 绑定到 Agent',
    fixtures: groupsFixtures(),
    click: ['text=ai-bots'],
    render: groupsPage,
  },
  {
    ...D,
    width: 390,
    height: 960,
    name: 'phone-dm-bot',
    title: '手机 · 私聊 · 折叠卡片头保留完整伙伴名',
    route: '/settings/platforms/users',
    fixtures: settingsFixtures(
      {
        ...scopeSettingsApi,
        ...usersApi,
        ...bindCodesApi,
        '/api/users?platform=slack': {
          ok: true,
          users: {
            U04ALEXLIU: {
              ...usersApi['/api/users?platform=slack'].users.U04ALEXLIU,
              ...botChannel('main'),
            },
          },
        },
        '/api/users?platform=telegram': {
          ok: true,
          users: {
            '58181121': {
              ...usersApi['/api/users?platform=telegram'].users['58181121'],
              ...botChannel('pm'),
            },
          },
        },
      },
      { bots },
    ),
    render: usersPage,
  },
]);

export default designFrames;
