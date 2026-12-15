// Proposal: an IM room (a group, a Telegram topic, a bound DM user) bound to a Bot instead of an Agent
// (owner, 12-15 19:56: 「按方案做，默认开」). The only new interface is the choice in Settings: 绑定到 伙伴 | Agent,
// first in the room's settings because it decides what else applies. With a Bot, the Bot's own model, effort
// and working directory apply (shown as 跟随伙伴, nothing to edit) and the room sees only what the Bot writes
// to it, so the message-type chips go. Binding a room to a Bot turns its 仅绑定用户 on, said beside the switch.
// Only the instance owner chooses; others see it locked. Desktop first, then phone; zh. Synthetic data only.
import type { ReactNode } from 'react';

import { TelegramTopicList } from '@/components/steps/TelegramTopicList';

import { frames, type FrameSpec } from '../../frame';
import { BindPanel, botMeta, GroupsPage, UsersPage, type BindBot, type GroupRow } from '../../kit/im-bot-binding';
import { settingsFixtures, settingsPage } from './fixtures';

const orange: BindBot = { handle: 'main', name: '阿橙', role: '你的第一个伙伴', avatar: { kind: 'emoji', emoji: '🍊', hue: 30 } };
const pm: BindBot = { handle: 'pm', name: '产品经理', role: '需求池整理与优先级', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 } };
const cso: BindBot = { handle: 'cso', name: '首席安全官', role: '依赖与权限的安全审计', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 } };
const research: BindBot = { handle: 'research', name: '市场研究员', role: '竞品与市场动态', avatar: { kind: 'emoji', emoji: '🔭', hue: 265 } };
const ledger: BindBot = { handle: 'ledger', name: '记账员', role: '每月账单', avatar: { kind: 'emoji', emoji: '📒', hue: 120 } };
const bots = [orange, pm, cso, research];

/** The sentence at the binding, in three lengths, and the two optional clauses Product decides on. */
export const sentences = {
  s: '群里能发言的人都在和阿橙说话；标为管理员的用户会被当作你。',
  m: '这个群里能发言的人，说的话都进阿橙的同一个对话；标为管理员的用户会被当作你本人。',
  l: '这个群里过了「需要 @提及」和「仅绑定用户」的人，说的话都进阿橙的同一个对话，它在群里说的话人人可见；标为管理员的用户会被当作你本人。',
  a: '对其他人，它会帮忙，但不替他们用你的凭据，也不说你在别处讲过的话。',
  b: '对其他人，它只回答，不替他们动手。',
};

const rest: GroupRow[] = [
  { id: 'C05AIHANDS', name: 'ai-hands', platform: 'discord', enabled: true, meta: 'claude/claude-opus-5-5' },
  { id: 'C01GENERAL', name: 'general', platform: 'slack', enabled: true, meta: '默认 · vibey' },
  { id: '-1002233445566', name: '产品讨论组', platform: 'telegram', enabled: true, meta: botMeta(pm) },
  { id: 'C03DEVBOTS', name: 'dev-bots', platform: 'discord', enabled: false },
];

const groups = (meta: ReactNode, body: ReactNode, phone = false) =>
  settingsPage('platforms/groups', <GroupsPage phone={phone} rows={[{ id: 'C04AIBOTS', name: 'ai-bots', platform: 'slack', enabled: true, meta, body }, ...rest]} />);

const route = '/settings/platforms/groups';
const fixtures = settingsFixtures();
const D = { width: 1440, height: 1000, route, fixtures, status: 'proposed' as const };

const withBot = (sentence: ReactNode) => groups(botMeta(orange), <BindPanel target="bot" bot={orange} requireBind bindTurnedOn sentence={sentence} />);

const conflictKey = 'channelList.routeChangedElsewhere';

const designFrames: FrameSpec[] = frames([
  // 1. Choosing: 伙伴 is picked, no Bot yet: nothing is saved until one is chosen; the list is the user's Bots.
  {
    ...D, name: 'groups-choose', title: '群组 · 选了「伙伴」，还没选是谁：列出你的伙伴（归档的不在里面）',
    render: groups('vibey', <BindPanel target="bot" bot={null} bots={bots} menuOpen requireBind={false} />),
  },
  // 2. Bound: the sentence beside the Bot, three lengths; 仅绑定用户 turned on by the binding.
  { ...D, name: 'groups-bot-s', title: '群组 · 已绑定伙伴 · 提示句：短', render: withBot(sentences.s) },
  { ...D, name: 'groups-bot-m', title: '群组 · 已绑定伙伴 · 提示句：中', render: withBot(sentences.m) },
  { ...D, name: 'groups-bot-l', title: '群组 · 已绑定伙伴 · 提示句：长', render: withBot(sentences.l) },
  { ...D, name: 'groups-bot-m-a', title: '群组 · 提示句：中 + 可选的一句（A：帮忙但不用你的凭据）', render: withBot(`${sentences.m}${sentences.a}`) },
  { ...D, name: 'groups-bot-m-b', title: '群组 · 提示句：中 + 可选的一句（B：只回答）', render: withBot(`${sentences.m}${sentences.b}`) },
  // 3. The Agent side: as today, the choice moved to the top.
  {
    ...D, name: 'groups-agent', title: '群组 · 绑定到 Agent：和今天一样，只是「绑定到」放在最上面',
    render: groups('vibey', <BindPanel target="agent" requireBind={false} />),
  },
  // 4. The Bot was archived after the binding: never shown as an Agent; the room's messages are not delivered.
  {
    ...D, name: 'groups-unavailable', title: '群组 · 绑定的伙伴已归档：说清楚，消息不送达，不悄悄改成 Agent',
    render: groups(botMeta(ledger, true), <BindPanel target="bot" bot={ledger} unavailable requireBind />),
  },
  // 5. A member who is not the owner: the same panel, locked, one reason.
  {
    ...D, name: 'groups-member', title: '群组 · 成员（非所有者）看到的：同样内容，锁住，一句原因',
    render: groups(botMeta(orange), <BindPanel target="bot" bot={orange} readOnly requireBind sentence={sentences.m} />),
  },
  // 6. Saved over a change made elsewhere (409): the shipped toast pattern, the panel reloaded with what is stored.
  {
    ...D, name: 'groups-conflict', title: '群组 · 保存时已在别处被改（409）：提示条，面板显示现在存着的',
    fixtures: settingsFixtures({}, {
      copy: { [conflictKey]: { zh: '这个群的设置已在别处变更，已重新加载，请再选一次。', en: 'This group was changed elsewhere. Reloaded; choose again.' } },
      toasts: [{ key: conflictKey as never, type: 'error' }],
    }),
    render: groups(botMeta(pm), <BindPanel target="bot" bot={pm} requireBind sentence={sentences.m.replace('阿橙', '产品经理')} />),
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
                    sentence={sentences.m.replace('这个群', '这个话题').replace('阿橙', '市场研究员')}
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
          id: 'U04ALEXLIU', name: 'Alex Liu', initials: 'AL', platform: 'slack', admin: true, meta: botMeta(orange),
          body: <BindPanel target="bot" bot={orange} room={false} sentence="Alex Liu 的私聊会进阿橙的同一个对话；他标为管理员，会被当作你本人。" />,
        },
        { id: '58181121', name: 'Marc Lin', initials: 'ML', platform: 'telegram', meta: 'reviewer/claude-opus-5-5 · 高' },
        { id: '319204857761', name: 'Sara Chen', initials: 'SC', platform: 'discord', meta: 'opencode/openai/gpt-5.6-sol' },
      ]} />
    )),
  },
  // 9. Phone: the same panel stacked.
  {
    ...D, width: 390, height: 960, name: 'phone-groups-bot', title: '手机 · 群组 · 已绑定伙伴',
    render: groups(botMeta(orange), <BindPanel phone target="bot" bot={orange} requireBind bindTurnedOn sentence={sentences.m} />, true),
  },
]);

export default designFrames;
