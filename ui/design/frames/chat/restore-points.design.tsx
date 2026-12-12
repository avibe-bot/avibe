// Proposed design frames for Information cocoon Part 4 (存档点).
// All fixtures are clean synthetic demo data (no personal names, hosts, keys, or real prompts).
import { frames, type FrameSpec } from '../../frame';
import {
  DesktopRestorePointsWorkspace,
  PhoneConversationView,
  RestorePointConfirmSheet,
  RestorePointsPage,
  type ConversationMessageItem,
  type RestorePointItem,
} from '../../kit/cocoon-context';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, session } from '../../shell/fixtures';
import { settingsFixtures } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const baseFixtures = settingsFixtures();
const desktopWorkbenchFixtures = workbenchFixtures(
  {},
  {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [
        session('ses_c0m8p2r4x1k', 'proj_avibe', '竞品调研'),
        ...(demoSessions.proj_avibe ?? []),
      ],
    },
  },
);
const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const SESSION_POINTS: readonly RestorePointItem[] = [
  {
    id: 'pt_01',
    name: '改写前 · 今天 01:52',
    time: '今天 01:52',
    tokensLabel: '约 5.2 万 token',
    kind: 'auto',
    isCurrent: true,
  },
  {
    id: 'pt_02',
    name: '手动 · 昨天 23:10',
    time: '昨天 23:10',
    tokensLabel: '约 4.1 万 token',
    kind: 'manual',
  },
  {
    id: 'pt_03',
    name: '回到「调研初稿」前 · 昨天 21:40',
    time: '昨天 21:40',
    tokensLabel: '约 4.8 万 token',
    kind: 'auto',
  },
  {
    id: 'pt_04',
    name: '首轮搜索后',
    time: '昨天 19:05',
    tokensLabel: '约 1.9 万 token',
    kind: 'manual',
  },
];

const BOT_POINTS: readonly RestorePointItem[] = [
  {
    id: 'bpt_01',
    name: '季度复盘前',
    time: '今天 01:15',
    tokensLabel: '约 6.4 万 token',
    kind: 'manual',
    isCurrent: true,
  },
  {
    id: 'bpt_02',
    name: '改写前 · 昨天 20:30',
    time: '昨天 20:30',
    tokensLabel: '约 5.7 万 token',
    kind: 'auto',
  },
  {
    id: 'bpt_03',
    name: '回到「路线图定稿」前 · 周四 18:20',
    time: '周四 18:20',
    tokensLabel: '约 4.3 万 token',
    kind: 'auto',
  },
];

const AFTER_RETURN_MESSAGES: readonly ConversationMessageItem[] = [
  {
    id: 'ar_1',
    role: 'user',
    text: '先把三家文档平台的免费版额度和试用期整理成清单。',
  },
  {
    id: 'ar_2',
    role: 'assistant',
    text: '整理好了：\n1. CloudDoc：免费版每天 100 次请求，试用期 7 天。\n2. NoteGrid：免费版每天 250 次请求，试用期 14 天。\n3. SheetFlow：免费版每天 500 次请求，无试用期。',
  },
  {
    id: 'ar_3',
    role: 'user',
    text: '好，这一版先作为基准，接下来我们再看并发限制。',
  },
  {
    id: 'ar_4',
    role: 'assistant',
    text: '收到，已经以这份清单作为基准，随时可以继续查三家的并发限制。',
  },
];

const ACTIVE_CONVERSATION_MESSAGES: readonly ConversationMessageItem[] = [
  ...AFTER_RETURN_MESSAGES,
  {
    id: 'ar_5',
    role: 'user',
    text: '把三家的并发限制和突发限流策略也补进表里。',
  },
  {
    id: 'ar_6',
    role: 'assistant',
    text: '补好了：CloudDoc 免费版并发 2 QPS，NoteGrid 5 QPS，SheetFlow 3 QPS。超出后均返回 429 并带 Retry-After 头。',
  },
];

const AFTER_RETURN_POINTS: readonly RestorePointItem[] = [
  {
    id: 'pt_new',
    name: '回到前 · 今天 02:31',
    time: '今天 02:31',
    tokensLabel: '约 5.2 万 token',
    kind: 'auto',
  },
  {
    id: 'pt_02',
    name: '手动 · 昨天 23:10',
    time: '昨天 23:10',
    tokensLabel: '约 4.1 万 token',
    kind: 'manual',
    isCurrent: true,
  },
  {
    id: 'pt_03',
    name: '回到「调研初稿」前 · 昨天 21:40',
    time: '昨天 21:40',
    tokensLabel: '约 4.8 万 token',
    kind: 'auto',
  },
  {
    id: 'pt_04',
    name: '首轮搜索后',
    time: '昨天 19:05',
    tokensLabel: '约 1.9 万 token',
    kind: 'manual',
  },
];

const BOT_CONVERSATION_MESSAGES: readonly ConversationMessageItem[] = [
  {
    id: 'bm_1',
    role: 'user',
    text: '帮我梳理下个季度的优先级，把信息茧房和存档点的里程碑排进去。',
  },
  {
    id: 'bm_2',
    role: 'assistant',
    text: '已经按重要程度排好三阶段：先上线简单模式和改写对照，再开放上下文编辑器，最后同步开放存档点给普通会话和伙伴会话。',
  },
];

const pointsBackground = (
  <RestorePointsPage sessionTitle="竞品调研" points={SESSION_POINTS} />
);

const designFrames: FrameSpec[] = frames([
  {
    name: 'phone-points-list',
    title: '手机 · 存档点列表（当前标记 + 手动/自动）',
    ...phone(1060),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k/restore-points',
    fixtures: baseFixtures,
    render: () => <RestorePointsPage sessionTitle="竞品调研" points={SESSION_POINTS} />,
  },
  {
    name: 'phone-point-confirm',
    title: '手机 · 回到存档点确认（默认勾选自动保存当前存档）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k/restore-points',
    fixtures: baseFixtures,
    render: () => (
      <RestorePointConfirmSheet
        background={pointsBackground}
        targetName="手动 · 昨天 23:10"
        lostMessageCount={14}
        costLine="下一轮要重新读约 4.1 万 token，约多花 $0.12。"
        mode="ticked"
      />
    ),
  },
  {
    name: 'phone-point-confirm-unticked',
    title: '手机 · 回到存档点确认（取消勾选自动保存：警告色 + 危险按钮）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k/restore-points',
    fixtures: baseFixtures,
    render: () => (
      <RestorePointConfirmSheet
        background={pointsBackground}
        targetName="手动 · 昨天 23:10"
        lostMessageCount={14}
        costLine="下一轮要重新读约 4.1 万 token，约多花 $0.12。"
        mode="unticked"
      />
    ),
  },
  {
    name: 'phone-point-confirm-present',
    title: '手机 · 回到存档点确认（当前状态已经保存过，无勾选框）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k/restore-points',
    fixtures: baseFixtures,
    render: () => (
      <RestorePointConfirmSheet
        background={pointsBackground}
        targetName="手动 · 昨天 23:10"
        lostMessageCount={14}
        costLine="下一轮要重新读约 4.1 万 token，约多花 $0.12。"
        mode="present_saved"
      />
    ),
  },
  {
    name: 'phone-point-busy',
    title: '手机 · 存档点列表（会话运行中，禁用回到这里）',
    ...phone(1120),
    status: 'proposed',
    route: '/chat/ses_q4n7v2m9k3p/restore-points',
    fixtures: baseFixtures,
    render: () => (
      <RestorePointsPage
        sessionTitle="定价对比整理"
        runningBanner
        points={SESSION_POINTS}
      />
    ),
  },
  {
    name: 'phone-after-return',
    title: '手机 · 回到存档点后的会话页（无残留分割线 + 底部轻提示）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <PhoneConversationView
        sessionTitle="竞品调研"
        messages={AFTER_RETURN_MESSAGES}
        toastMessage="已回到「手动 · 昨天 23:10」。刚才的状态存成了「回到前 · 今天 02:31」。"
      />
    ),
  },
  {
    name: 'phone-bot-points',
    title: '手机 · 伙伴固定会话的存档点列表',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_bot_product/restore-points',
    fixtures: baseFixtures,
    render: () => (
      <RestorePointsPage
        sessionTitle="产品伙伴"
        isBot
        points={BOT_POINTS}
      />
    ),
  },

  // ----- Desktop frames (1440×900) -----
  {
    name: 'desktop-points-panel',
    title: '桌面 · 会话页 + 右侧「存档点」面板（主视图）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="竞品调研"
            messages={ACTIVE_CONVERSATION_MESSAGES}
            points={SESSION_POINTS}
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-point-confirm',
    title: '桌面 · 回到存档点确认弹窗（默认勾选自动保存当前存档）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="竞品调研"
            messages={ACTIVE_CONVERSATION_MESSAGES}
            points={SESSION_POINTS}
            confirmModal={{
              targetName: '手动 · 昨天 23:10',
              lostMessageCount: 14,
              costLine: '下一轮要重新读约 4.1 万 token，约多花 $0.12。',
              mode: 'ticked',
            }}
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-point-confirm-unticked',
    title: '桌面 · 回到存档点确认弹窗（取消勾选：警告色 + 危险主按钮）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="竞品调研"
            messages={ACTIVE_CONVERSATION_MESSAGES}
            points={SESSION_POINTS}
            confirmModal={{
              targetName: '手动 · 昨天 23:10',
              lostMessageCount: 14,
              costLine: '下一轮要重新读约 4.1 万 token，约多花 $0.12。',
              mode: 'unticked',
            }}
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-point-confirm-present',
    title: '桌面 · 回到存档点确认弹窗（当前状态已保存过，无勾选框）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="竞品调研"
            messages={ACTIVE_CONVERSATION_MESSAGES}
            points={SESSION_POINTS}
            confirmModal={{
              targetName: '手动 · 昨天 23:10',
              lostMessageCount: 14,
              costLine: '下一轮要重新读约 4.1 万 token，约多花 $0.12。',
              mode: 'present_saved',
            }}
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-point-busy',
    title: '桌面 · 存档点面板（会话运行中，禁用回到这里）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_q4n7v2m9k3p',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="定价对比整理"
            runningBanner
            messages={ACTIVE_CONVERSATION_MESSAGES}
            points={SESSION_POINTS}
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-after-return',
    title: '桌面 · 回到存档点后（无残留消息/分割线 + 面板新增「回到前」+ 轻提示）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="竞品调研"
            messages={AFTER_RETURN_MESSAGES}
            points={AFTER_RETURN_POINTS}
            toastMessage="已回到「手动 · 昨天 23:10」。刚才的状态存成了「回到前 · 今天 02:31」。"
          />
        )}
      />
    ),
  },
  {
    name: 'desktop-bot-points',
    title: '桌面 · 伙伴固定会话 + 右侧「存档点」面板',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/ses_bot_product',
    fixtures: desktopWorkbenchFixtures,
    render: () => (
      <DesktopScreen
        page={(
          <DesktopRestorePointsWorkspace
            sessionTitle="产品伙伴"
            isBot
            messages={BOT_CONVERSATION_MESSAGES}
            points={BOT_POINTS}
          />
        )}
      />
    ),
  },
]);

export default designFrames;
