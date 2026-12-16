// Approved by the owner 2026-12-16 (「IM 选 A」; shown 11:11; 「不要「推荐」标」): an IM room (a group, a Telegram topic, a bound DM user) bound to a Bot instead of an Agent
// (owner, 12-15 19:56: 「按方案做，默认开」). The only new interface is the choice in Settings: 绑定到 伙伴 | Agent,
// first in the room's settings because it decides what else applies. With a Bot, the Bot's own model, effort
// and working directory apply (shown as 跟随伙伴, nothing to edit) and the room sees only what the Bot writes
// to it, so the message-type chips go. Binding a room to a Bot turns its 仅绑定用户 on, said beside the switch.
// Only the instance owner chooses; others see it locked. Desktop first, then phone; zh. Synthetic data only.
import type { ReactNode } from 'react';

import { TelegramTopicList } from '@/components/steps/TelegramTopicList';

import { UserList } from '@/components/steps/UserList';

import { frames, type FrameSpec } from '../../frame';
import { BindPanel, BotMeta, GroupsPage, UsersPage, type BindBot, type GroupRow } from '../../kit/im-bot-binding';
import { dmSentence } from '../../kit/im-bot-binding-copy';
import { bindCodesApi, scopeSettingsApi, settingsFixtures, settingsPage, usersApi } from './fixtures';

const orange: BindBot = { handle: 'main', name: '阿橙', role: '你的第一个伙伴', avatar: { kind: 'emoji', emoji: '🍊', hue: 30 } };
const pm: BindBot = { handle: 'pm', name: '产品经理', role: '需求池整理与优先级', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 } };
const cso: BindBot = { handle: 'cso', name: '首席安全官', role: '依赖与权限的安全审计', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 } };
const research: BindBot = { handle: 'research', name: '市场研究员', role: '竞品与市场动态', avatar: { kind: 'emoji', emoji: '🔭', hue: 265 } };
const ledger: BindBot = { handle: 'ledger', name: '记账员', role: '每月账单', avatar: { kind: 'emoji', emoji: '📒', hue: 120 } };
const bots = [orange, pm, cso, research];

const rest: GroupRow[] = [
  { id: 'C05AIHANDS', name: 'ai-hands', platform: 'discord', enabled: true, meta: 'claude/claude-opus-5-5' },
  { id: 'C01GENERAL', name: 'general', platform: 'slack', enabled: true, meta: '默认 · vibey' },
  { id: '-1002233445566', name: '产品讨论组', platform: 'telegram', enabled: true, meta: <BotMeta bot={pm} /> },
  { id: 'C03DEVBOTS', name: 'dev-bots', platform: 'discord', enabled: false },
];

const groups = (meta: ReactNode, body: ReactNode, phone = false) =>
  settingsPage('platforms/groups', <GroupsPage phone={phone} rows={[{ id: 'C04AIBOTS', name: 'ai-bots', platform: 'slack', enabled: true, meta, body }, ...rest]} />);

/** release-notes, just switched on by the owner, open below its switch. */
const justEnabled = (body: ReactNode) =>
  settingsPage('platforms/groups', <GroupsPage rows={[
    { id: 'C07RELEASE', name: 'release-notes', platform: 'slack', enabled: true, meta: <BotMeta bot={orange} />, body },
    ...rest.slice(0, 3),
    { id: 'C04AIBOTS', name: 'ai-bots', platform: 'slack', enabled: true, meta: 'vibey' },
  ]} />);

/** The bind-code card's description: the shipped first half, then the fact in one of three lengths. */
const bindCodeLead = '生成一个一次性绑定码，让用户从 Slack/Discord/Telegram 等平台私信机器人发送该码。';
const bindCodeLines = {
  s: '用这个码绑定的人，私聊会进阿橙的对话。',
  m: '用这个码绑定的人，私聊会进阿橙的同一个对话，可以在下方改。',
  l: '谁拿到这个码都能用它绑定；绑定的人，私聊会进阿橙的同一个对话，可以在下方改。',
};

const route = '/settings/platforms/groups';
const fixtures = settingsFixtures();
const D = { width: 1440, height: 1000, route, fixtures, status: 'approved' as const };

const withBot = (length: 's' | 'm', requireBind = true) =>
  groups(<BotMeta bot={orange} />, <BindPanel target="bot" bot={orange} requireBind={requireBind} bindTurnedOn={requireBind} length={length} />);

const conflictKey = 'channelList.routeChangedElsewhere';

const designFrames: FrameSpec[] = frames([
  // 1. Choosing: 伙伴 is picked, no Bot yet: nothing is saved until one is chosen; the list is the user's Bots.
  {
    ...D, name: 'groups-choose', title: '群组 · 选了「伙伴」，还没选是谁：列出你的伙伴（归档的不在里面）',
    render: groups('vibey', <BindPanel target="bot" bot={null} bots={bots} menuOpen requireBind={false} />),
  },
  // 2. Bound: the sentence beside the Bot follows the room's 仅绑定用户 and 需要 @提及, then clause A; 仅绑定用户 turned on by the binding.
  { ...D, name: 'groups-bot-s', title: '群组 · 已绑定伙伴 · 提示句：短', render: withBot('s') },
  { ...D, name: 'groups-bot-m', title: '群组 · 已绑定伙伴 · 提示句：中', render: withBot('m') },
  { ...D, name: 'groups-bot-m-open', title: '群组 · 已绑定伙伴 · 关掉「仅绑定用户」：提示句跟着变', render: withBot('m', false) },
  // 2b. The owner's default (12-16 12:00, 「新群默认绑伙伴」): a group the owner enables in Web settings is bound to
  //     the main Bot, with 仅绑定用户 on in the same write. Nothing marks it as a default: the choice says it.
  //     A group enabled any other way keeps today's default Agent; groups already enabled are untouched.
  {
    ...D, name: 'groups-just-enabled', title: '群组 · 所有者刚启用一个群：默认绑到主伙伴，「仅绑定用户」同时打开',
    render: justEnabled(<BindPanel target="bot" bot={orange} requireBind bindTurnedOn length="m" />),
  },
  {
    ...D, name: 'groups-just-enabled-member', title: '群组 · 同一个刚启用的群，成员（非所有者）看到的：整块锁住',
    render: justEnabled(<BindPanel target="bot" bot={orange} member requireBind length="m" />),
  },
  // 3. The Agent side: as today, the choice moved to the top.
  {
    ...D, name: 'groups-agent', title: '群组 · 绑定到 Agent：和今天一样，只是「绑定到」放在最上面',
    render: groups('vibey', <BindPanel target="agent" requireBind={false} />),
  },
  // 4. The Bot was archived after the binding: never shown as an Agent; the room's messages are not delivered.
  {
    ...D, name: 'groups-unavailable', title: '群组 · 绑定的伙伴已归档：说清楚，消息不送达，不悄悄改成 Agent',
    render: groups(<BotMeta bot={ledger} unavailable />, <BindPanel target="bot" bot={ledger} unavailable requireBind />),
  },
  // 5. A member who is not the owner: a room bound to a Bot is locked whole (even back to an Agent); an Agent
  //    room stays as editable as today, with only the 伙伴 side locked.
  {
    ...D, name: 'groups-member', title: '群组 · 成员（非所有者）· 已绑伙伴的群：整块锁住，一句原因',
    render: groups(<BotMeta bot={orange} />, <BindPanel target="bot" bot={orange} member requireBind length="m" />),
  },
  {
    ...D, name: 'groups-member-agent', title: '群组 · 成员（非所有者）· 绑 Agent 的群：和今天一样能改，只有「伙伴」锁住',
    render: groups('vibey', <BindPanel target="agent" member requireBind={false} />),
  },
  // 6. Saved over a change made elsewhere (409): the shipped toast pattern, the panel reloaded with what is stored.
  {
    ...D, name: 'groups-conflict', title: '群组 · 保存时已在别处被改（409）：提示条，面板显示现在存着的',
    fixtures: settingsFixtures({}, {
      copy: { [conflictKey]: { zh: '这个群的设置已在别处变更，已重新加载，请再选一次。', en: 'This group was changed elsewhere. Reloaded; choose again.' } },
      toasts: [{ key: conflictKey as never, type: 'error' }],
    }),
    render: groups(<BotMeta bot={pm} />, <BindPanel target="bot" bot={pm} requireBind length="m" />),
  },
  // 7. A Telegram topic: the same choice in the topic's editor.
  {
    ...D, height: 1180, name: 'topic-bot', title: 'Telegram 话题 · 一个话题绑定到伙伴（话题里同样的选择）',
    render: settingsPage('platforms/groups', (
      <GroupsPage rows={[
        {
          id: '-1001987654321', name: '研发论坛', platform: 'telegram', enabled: true, meta: 'vibey',
          body: (
            <>
              <BindPanel target="agent" requireBind={false} />
              <TelegramTopicList
                topics={[{ id: '1', name: 'General' }, { id: '42', name: '发版' }, { id: '57', name: '竞品' }]}
                configs={{ '57': { enabled: true } }}
                expandedTopicId="57"
                onToggleExpanded={() => {}}
                onCustomize={() => {}}
                onReset={() => {}}
                onSetEnabled={() => {}}
                renderEditor={() => (
                  <BindPanel target="bot" bot={research} requireBind bindTurnedOn
                    length="m" place="这个话题"
                    className="border-t border-cyan/20 bg-background/35 px-5 py-4" />
                )}
              />
            </>
          ),
        },
        ...rest.slice(0, 2),
      ]} />
    )),
  },
  // 8. A bound DM user: no 仅绑定用户 (a DM needs a binding anyway); the sentence names the person.
  {
    ...D, name: 'dm-bot', title: '私聊 · 一位用户绑定到伙伴（没有「仅绑定用户」开关）',
    route: '/settings/platforms/users',
    render: settingsPage('platforms/users', (
      <UsersPage rows={[
        {
          id: 'U04ALEXLIU', name: 'Alex Liu', initials: 'AL', platform: 'slack', admin: true, meta: <BotMeta bot={orange} />,
          body: <BindPanel target="bot" bot={orange} room={false} sentence={dmSentence('Alex Liu', '阿橙', true)} />,
        },
        { id: '58181121', name: 'Marc Lin', initials: 'ML', platform: 'telegram', meta: 'reviewer/claude-opus-5-5 · 高' },
        { id: '319204857761', name: 'Sara Chen', initials: 'SC', platform: 'discord', meta: 'opencode/openai/gpt-5.6-sol' },
      ]} />
    )),
  },
  // 8b. A DM user who is not an admin, just bound (owner, 12-16 12:09, 「照原样：所有新绑定的」): routed to the
  //     main Bot by default; the sentence says what the Bot does for this one person (clause A, for one).
  {
    ...D, name: 'dm-just-bound', title: '私聊 · 刚绑定的一位用户（不是管理员）：默认绑到主伙伴',
    route: '/settings/platforms/users',
    render: settingsPage('platforms/users', (
      <UsersPage rows={[
        {
          id: '58181121', name: 'Marc Lin', initials: 'ML', platform: 'telegram', meta: <BotMeta bot={orange} />,
          body: <BindPanel target="bot" bot={orange} room={false} sentence={dmSentence('Marc Lin', '阿橙', false)} />,
        },
        { id: 'U04ALEXLIU', name: 'Alex Liu', initials: 'AL', platform: 'slack', admin: true, meta: 'vibey' },
        { id: '319204857761', name: 'Sara Chen', initials: 'SC', platform: 'discord', meta: 'opencode/openai/gpt-5.6-sol' },
      ]} />
    )),
  },
  // 8c. Where the owner creates a bind code (owner, 12-16 12:09): the shipped card says, as a fact, where a person
  //     bound with the code is heard, in three lengths for him. The shipped description's 「即可按照下方路由规则绑定到此
  //     Avibe 实例」 gives way to it; nothing else on the card changes. PROPOSED until he picks a length.
  ...(Object.entries(bindCodeLines) as ['s' | 'm' | 'l', string][]).map(([length, line]) => ({
    ...D, status: 'proposed' as const, name: `dm-bind-code-${length}`,
    title: `私聊 · 绑定码卡片上的一句（${{ s: '短', m: '中', l: '长' }[length]}）`,
    route: '/settings/platforms/users',
    fixtures: settingsFixtures({ ...scopeSettingsApi, ...usersApi, ...bindCodesApi }, {
      copy: { 'bindCode.inviteDescription': { zh: `${bindCodeLead}${line}`, en: 'Generate a one-time code. They DM your bot the code from Slack/Discord/Telegram/etc.' } },
    }),
    render: settingsPage('platforms/users', <UserList />),
  })),
  // 9. Phone: the same panel stacked.
  {
    ...D, width: 390, height: 960, name: 'phone-groups-bot', title: '手机 · 群组 · 已绑定伙伴',
    render: groups(<BotMeta bot={orange} />, <BindPanel phone target="bot" bot={orange} requireBind bindTurnedOn length="m" />, true),
  },
]);

export default designFrames;
