// Bots in the sidebar (docs/plans/bots.md D5): the shipped strip, hover card, and Inbox icon,
// drawn by the shipped sidebar from fixtures. The main Bot's mascot has no well, here as
// anywhere (owner, 2026-11-04); the other Bots follow it in the server's order (D13). With
// every place for a custom Bot taken (D12) the strip has no Add: its room goes to the Bots,
// and the Agents page says why adding waits. Holding an avatar with the mouse speaks to that
// Bot (owner decision, 2026-11-04): the composer's ring, then the card beside the avatar; after
// sending the reader stays where they are, and the toast's View opens the conversation.
import type { ReactNode } from 'react';

import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';

import { frames } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { HeldBot } from '../../shell/HeldBot';
import { csoFixtures } from '../composer/fixtures';
import { demoBots, demoProjects, inboxRow, mainBot, viewer, type WorkbenchFixtures } from '../../shell/fixtures';
import { fullTeam, manyBots, spoken, team as teamBots } from '../../shell/teamFixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';

const sidebar = () => (
  <SidebarColumn>
    <WorkbenchSidebar />
  </SidebarColumn>
);

const team: WorkbenchFixtures = {
  projects: demoProjects,
  bots: demoBots,
  botStatus: { ses_pm: 'running' },
  unreadBySession: { ses_cso: 2, ses_demo_cache: 3 },
  inboxSessions: [inboxRow('ses_cso', null, '首席安全官', 'avault 依赖里发现 2 个高危漏洞', 20, 2)],
  // The hover card reads the Bot's latest message when it opens.
  api: {
    '/api/inbox?limit=1&session=ses_pm': {
      sessions: [inboxRow('ses_pm', null, '产品经理', '需求池按优先级排好了，前三项需要你拍板。', 2)],
    },
  },
};

// A latest message written in Markdown, long enough to fill a window if the card drew it whole.
const longReply = [
  '## 本周进度',
  '',
  '已经完成了以下工作：',
  '',
  '1. **登录流程**重构，合并了 `auth/session.ts` 里的三处重复逻辑',
  '2. 修复了 [#3195](https://github.com/avibe-bot/avibe/pull/3195) 引入的输入框光标问题',
  '3. 补齐了 WebKit 的浏览器检查，慢点击也覆盖了',
  '',
  '```ts',
  'export const excerpt = (text: string) => text.slice(0, 160);',
  '```',
  '',
  '> 下一步：等你确认发布窗口，我再把变更说明发到群里。',
  '',
  '- 风险：CI 偶发超时，已加重试',
  '- 待办：更新中英文文档',
].join('\n');
const longLatest: WorkbenchFixtures = {
  ...team,
  botStatus: {},
  api: {
    '/api/inbox?limit=1&session=ses_pm': {
      sessions: [inboxRow('ses_pm', null, '产品经理', longReply, 2)],
    },
  },
};

// In the security lead's conversation, holding the PM's avatar.
const recording = { phase: 'recording', text: spoken.text, stash: spoken.stash, seconds: 6 } as const;
const held = (hold: Parameters<typeof HeldBot>[0]['hold']) => () => (
  <HeldBot handle="pm" pointer="mouse" hold={hold}>
    <DesktopScreen />
  </HeldBot>
);
/** After a take to the PM: the PM is the Bot the user last wrote to, right after the main Bot (bots.md D13). */
const [mainOfTeam, csoOfTeam, pmOfTeam, researchOfTeam] = teamBots;
const holdFrame = (name: string, title: string, render: () => ReactNode, fixtures = csoFixtures()) => (
  { name, title, width: 1440, height: 900, status: 'shipped' as const, fixtures, route: '/chat/ses_cso', render }
);

const designFrames = frames([
  {
    name: 'desktop-command-held', title: 'Desktop · 按住 ⌘ 显示伙伴编号',
    width: 248, height: 360, status: 'shipped',
    fixtures: {
      ...team, desktopShell: true, desktopPlatform: 'macos',
      api: { ...team.api, '/api/session': { remote: false, instance_kind: 'personal', instance_role: 'owner' } },
    },
    keyHold: 'Meta', wait: 600,
    render: sidebar,
  },
  {
    name: 'new-user',
    title: '伙伴 · 只有歪比',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: { projects: demoProjects, bots: [mainBot] },
    render: sidebar,
  },
  {
    name: 'three',
    title: '伙伴 · 3 个伙伴：未读、运行中',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: team,
    render: sidebar,
  },
  {
    name: 'read-only',
    title: '伙伴 · 只读成员：看到伙伴条、未读与运行中，没有「添加」与管理菜单',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: {
      ...team,
      capabilities: viewer,
      instanceRole: 'viewer',
      api: {
        ...team.api,
        '/api/session': { remote: true, authenticated: true, email: 'reader@acme.dev', instance_role: 'viewer', capabilities: viewer, authorization_state: 'current' },
      },
    },
    render: sidebar,
  },
  {
    name: 'at-limit',
    title: '伙伴 · 每个位置都占满：没有「添加」，上下滑动',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: { ...team, bots: fullTeam },
    render: sidebar,
  },
  {
    name: 'two-rows',
    title: '伙伴 · 6 位伙伴加「添加」：两行，全部露出来',
    width: 248,
    height: 460,
    status: 'shipped',
    fixtures: { ...team, bots: fullTeam.slice(0, 6) },
    render: sidebar,
  },
  {
    name: 'two-rows-full',
    title: '伙伴 · 7 位伙伴加「添加」：两行正好满，开着的伙伴在第二行',
    width: 248,
    height: 460,
    status: 'shipped',
    fixtures: { ...team, bots: fullTeam.slice(0, 7) },
    route: '/chat/ses_designer',
    render: sidebar,
  },
  {
    name: 'scrolls-to-add',
    title: '伙伴 · 8 位伙伴：「添加」一个人在第三行',
    width: 248,
    height: 460,
    status: 'shipped',
    fixtures: { ...team, bots: fullTeam.slice(0, 8) },
    render: sidebar,
  },
  {
    name: 'scrolls',
    title: '伙伴 · 超过两行：上下滑动，下边缘淡出',
    width: 248,
    height: 460,
    status: 'shipped',
    fixtures: { ...team, bots: manyBots },
    render: sidebar,
  },
  {
    name: 'scrolls-open-last',
    title: '伙伴 · 超过两行：开着的伙伴在最后一行，已经滑到看得见的地方',
    width: 248,
    height: 460,
    status: 'shipped',
    // Unread in the first row still shown: its counts stand just under the soft upper edge.
    fixtures: { ...team, bots: manyBots, unreadBySession: { ses_designer: 3, ses_legal: 12 } },
    route: '/chat/ses_growth',
    render: sidebar,
  },
  {
    name: 'main-open',
    title: '伙伴 · 在歪比的对话里：歪比没有底色，选中的细圈画在同样大小的圆周上',
    width: 248,
    height: 360,
    status: 'shipped',
    fixtures: team,
    route: '/chat/ses_main',
    render: sidebar,
  },
  holdFrame('hold-pressing', '按住伙伴说话 · 按下 100ms 后出现圆环，到 350ms 填满（期间移动 >6px = 普通点击）', held({ phase: 'pressing', progress: 0.55 })),
  holdFrame('hold-recording', '按住伙伴说话 · 录音中：卡片在头像右边，松开发送 · 移开头像或 Esc 取消', held(recording)),
  holdFrame('hold-armed', '按住伙伴说话 · 指针移开头像：松开取消', held({ ...recording, phase: 'armed', seconds: 7 })),
  holdFrame('hold-settling', '按住伙伴说话 · 松开：最终文字整理中；行末灰色的叉（或 Esc）立即停下、不发送', held({ phase: 'settling', text: spoken.final, seconds: 8 })),
  holdFrame('hold-cancelled-kept', '按住伙伴说话 · 整理中点了叉或按 Esc，录音里有说话、超过 3 秒：没有发送，录音留在这台设备上，可以在和产品经理的对话里重试', held({ outcome: 'kept' })),
  holdFrame(
    'hold-sent',
    '按住伙伴说话 · 已发给产品经理：留在原页面，它排到歪比后面',
    held({ outcome: 'sent', text: spoken.final }),
    { ...csoFixtures(), bots: [mainOfTeam, pmOfTeam, csoOfTeam, researchOfTeam] },
  ),
  {
    name: 'hover-card',
    title: '伙伴 · 鼠标在一个头像上停满 5 秒：悬停卡片',
    width: 520,
    height: 360,
    status: 'shipped',
    fixtures: team,
    hover: '[data-bot-handle="pm"]',
    hoverWait: 5_500,
    render: () => (
      <div className="h-full w-[248px]">
        {sidebar()}
      </div>
    ),
  },
  {
    name: 'hover-card-long',
    title: '伙伴 · 悬停卡片 · 最近一条是长 Markdown：纯文本摘要，最多两行',
    width: 520,
    height: 360,
    status: 'shipped',
    fixtures: longLatest,
    hover: '[data-bot-handle="pm"]',
    hoverWait: 5_500,
    render: () => (
      <div className="h-full w-[248px]">
        {sidebar()}
      </div>
    ),
  },
]);

export default designFrames;
