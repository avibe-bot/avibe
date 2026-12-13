// Design frames for Vibey Restore Points (存档点, Part 4).
// Every frame renders the real shipped ChatPage, RestorePointsPanel, RestorePointReturnConfirm,
// and RestorePointReturnToast with synthetic demo fixtures (zero kit copies).
// Active manage-only frames carry status `shipped`; dormant return-confirm and post-return
// frames (gated behind `return_available: true` in fixtures until B3 flips return on) carry `proposed`.
import type { RestorePointEntry } from '@/components/workbench/restorePointsApi';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, session } from '../../shell/fixtures';
import {
  agentSays,
  chatDesktop,
  chatFixtures,
  chatPhone,
  runningTurn,
  userSays,
} from './fixtures';

const pmBot = demoBots[2];
const SES_MAIN = 'sesc0m8p2r4x1k';
const SES_BUSY = 'sesq4n7v2m9k3p';
const at = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();

const sidebarExtra = {
  projects: demoProjects,
  bots: demoBots,
  expandedProjects: ['proj_avibe'],
  sessionsByProject: {
    ...demoSessions,
    proj_avibe: [
      session(SES_MAIN, 'proj_avibe', '竞品调研'),
      session(SES_BUSY, 'proj_avibe', '定价对比整理', { agent_status: 'running' }),
      ...(demoSessions.proj_avibe ?? []),
    ],
  },
};

const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const SESSION_POINTS: RestorePointEntry[] = [
  {
    id: 'pt_01',
    label: null,
    created_at: at(18),
    kind: 'auto_before_edit',
    version_id: 'ver_01',
    tokens: 52_000,
    bytes: 420_000,
    current: true,
  },
  {
    id: 'pt_02',
    label: null,
    created_at: at(24 * 60 + 50),
    kind: 'manual',
    version_id: 'ver_02',
    tokens: 41_000,
    bytes: 330_000,
    current: false,
  },
  {
    id: 'pt_03',
    label: null,
    label_params: {
      target: {
        kind: 'manual',
        label: '调研初稿',
        created_at: at(24 * 60 + 200),
      },
    },
    created_at: at(24 * 60 + 140),
    kind: 'auto_before_return',
    version_id: 'ver_03',
    tokens: 48_000,
    bytes: 380_000,
    current: false,
  },
  {
    id: 'pt_04',
    label: '首轮搜索后',
    created_at: at(24 * 60 + 295),
    kind: 'manual',
    version_id: 'ver_04',
    tokens: 19_000,
    bytes: 160_000,
    current: false,
  },
];

const AFTER_RETURN_POINTS: RestorePointEntry[] = [
  {
    id: 'pt_new',
    label: null,
    label_params: {
      target: {
        kind: 'manual',
        label: null,
        created_at: at(24 * 60 + 50),
      },
    },
    created_at: at(1),
    kind: 'auto_before_return',
    version_id: 'ver_01',
    tokens: 52_000,
    bytes: 420_000,
    current: false,
  },
  {
    ...SESSION_POINTS[1],
    current: true,
  },
  SESSION_POINTS[2],
  SESSION_POINTS[3],
];

const BOT_POINTS: RestorePointEntry[] = [
  {
    id: 'bpt_01',
    label: '季度复盘前',
    created_at: at(45),
    kind: 'manual',
    version_id: 'bver_01',
    tokens: 64_000,
    bytes: 510_000,
    current: true,
  },
  {
    id: 'bpt_02',
    label: null,
    created_at: at(24 * 60 + 110),
    kind: 'auto_before_edit',
    version_id: 'bver_02',
    tokens: 57_000,
    bytes: 460_000,
    current: false,
  },
  {
    id: 'bpt_03',
    label: null,
    label_params: {
      target: {
        kind: 'manual',
        label: '路线图定稿',
        created_at: at(4 * 24 * 60),
      },
    },
    created_at: at(3 * 24 * 60 + 100),
    kind: 'auto_before_return',
    version_id: 'bver_03',
    tokens: 43_000,
    bytes: 340_000,
    current: false,
  },
];

const AFTER_RETURN_MESSAGES = [
  userSays('先把三家文档平台的免费版额度和试用期整理成清单。', 42),
  agentSays(
    '整理好了：\n\n1. **CloudDoc**：免费版每天 100 次请求，试用期 7 天。\n2. **NoteGrid**：免费版每天 250 次请求，试用期 14 天。\n3. **SheetFlow**：免费版每天 500 次请求，无试用期。',
    40,
  ),
  userSays('好，这一版先作为基准，接下来我们再看并发限制。', 24),
  agentSays('收到，已经以这份清单作为基准，随时可以继续查三家的并发限制。', 22),
];

const ACTIVE_CONVERSATION_MESSAGES = [
  ...AFTER_RETURN_MESSAGES,
  userSays('把三家的并发限制和突发限流策略也补进表里。', 12),
  agentSays(
    '补好了：CloudDoc 免费版并发 `2 QPS`，NoteGrid `5 QPS`，SheetFlow `3 QPS`。超出后均返回 `429` 并带 `Retry-After` 头。',
    10,
  ),
];

const BOT_CONVERSATION_MESSAGES = [
  userSays('帮我梳理下个季度的优先级，把信息茧房和存档点的里程碑排进去。', 18),
  agentSays(
    '已经按重要程度排好三阶段：先上线**简单模式和改写对照**，再开放**上下文编辑器**，最后同步开放**存档点**给普通会话和伙伴会话。',
    16,
  ),
];

function makeRestoreFixtures(opts: {
  sessionId: string;
  title: string;
  messages: typeof ACTIVE_CONVERSATION_MESSAGES;
  points: RestorePointEntry[];
  returnAvailable: boolean;
  isBot?: boolean;
  running?: boolean;
  previewPresentSaved?: boolean;
  afterReturnMessages?: typeof AFTER_RETURN_MESSAGES;
}) {
  const base = chatFixtures({
    session: {
      id: opts.sessionId,
      title: opts.title,
      ...(opts.isBot ? { project_id: null, scope_id: null } : {}),
      ...(opts.running ? { agent_status: 'running' } : {}),
    },
    messages: opts.messages,
    ...(opts.running ? { turnState: runningTurn } : {}),
    extra: sidebarExtra,
  });
  const bootKey = `/api/sessions/${opts.sessionId}/bootstrap`;
  const pointsPath = `/api/sessions/${opts.sessionId}/restore-points`;
  const existingBoot = (base.api?.[bootKey] ?? {}) as Record<string, unknown>;

  return {
    ...base,
    api: {
      ...base.api,
      [bootKey]: {
        ...existingBoot,
        restore_points: {
          enabled: true,
          return_available: opts.returnAvailable,
        },
      },
      [pointsPath]: {
        ok: true,
        points: opts.points,
        present_is_point: opts.points.some((p) => p.current),
        busy_reason: opts.running ? 'busy' : null,
        return_available: opts.returnAvailable,
      },
      [`${pointsPath}/preview-return`]: {
        ok: true,
        present_is_point: Boolean(opts.previewPresentSaved),
        busy_reason: opts.running ? 'busy' : null,
        messages_removed: 14,
        tokens: 41_000,
        cost_usd: 0.12,
      },
      [`${pointsPath}/return`]: {
        ok: true,
        point_id: 'pt_02',
        saved_point_id: 'pt_new',
        context_seq: 12,
        points: AFTER_RETURN_POINTS,
        present_is_point: true,
        busy_reason: null,
      },
      ...(opts.afterReturnMessages
        ? {
            [`/api/sessions/${opts.sessionId}/messages`]: {
              messages: opts.afterReturnMessages,
              next_after_id: null,
              next_before_id: null,
            },
          }
        : {}),
    },
  };
}

const activeManageOnlyFixtures = makeRestoreFixtures({
  sessionId: SES_MAIN,
  title: '竞品调研',
  messages: ACTIVE_CONVERSATION_MESSAGES,
  points: SESSION_POINTS,
  returnAvailable: false,
});

const activeReturnFixtures = makeRestoreFixtures({
  sessionId: SES_MAIN,
  title: '竞品调研',
  messages: ACTIVE_CONVERSATION_MESSAGES,
  points: SESSION_POINTS,
  returnAvailable: true,
  afterReturnMessages: AFTER_RETURN_MESSAGES,
});

const activeReturnPresentFixtures = makeRestoreFixtures({
  sessionId: SES_MAIN,
  title: '竞品调研',
  messages: ACTIVE_CONVERSATION_MESSAGES,
  points: SESSION_POINTS,
  returnAvailable: true,
  previewPresentSaved: true,
});

const busyFixtures = makeRestoreFixtures({
  sessionId: SES_BUSY,
  title: '定价对比整理',
  messages: ACTIVE_CONVERSATION_MESSAGES,
  points: SESSION_POINTS,
  returnAvailable: false,
  running: true,
});

const botFixtures = makeRestoreFixtures({
  sessionId: pmBot.session_id,
  title: pmBot.display_name,
  messages: BOT_CONVERSATION_MESSAGES,
  points: BOT_POINTS,
  returnAvailable: false,
  isBot: true,
});

const openConfirmClick = ['[data-testid="restore-point-return-pt_02"]'];
const untickConfirmClick = [
  '[data-testid="restore-point-return-pt_02"]',
  '[data-testid="restore-point-autosave-toggle"]',
];
const submitReturnClick = [
  '[data-testid="restore-point-return-pt_02"]',
  '[data-testid="restore-point-confirm-return"]',
];

const designFrames: FrameSpec[] = frames([
  // ----- Desktop frames (1440×900) -----
  {
    name: 'desktop-points-panel',
    title: '桌面 · 会话页 + 右侧「存档点」面板（管理视图，返回功能未开放）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeManageOnlyFixtures,
    render: chatDesktop,
  },
  {
    name: 'desktop-point-confirm',
    title: '桌面 · 回到存档点确认弹窗（默认勾选自动保存当前存档）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: openConfirmClick,
    render: chatDesktop,
  },
  {
    name: 'desktop-point-confirm-unticked',
    title: '桌面 · 回到存档点确认弹窗（取消勾选：警告色 + 危险主按钮）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: untickConfirmClick,
    render: chatDesktop,
  },
  {
    name: 'desktop-point-confirm-present',
    title: '桌面 · 回到存档点确认弹窗（当前状态已保存过，无勾选框）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnPresentFixtures,
    click: openConfirmClick,
    render: chatDesktop,
  },
  {
    name: 'desktop-point-busy',
    title: '桌面 · 存档点面板（会话运行中）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/chat/${SES_BUSY}?panel=restore-points`,
    fixtures: busyFixtures,
    render: chatDesktop,
  },
  {
    name: 'desktop-after-return',
    title: '桌面 · 回到存档点后（无残留消息/分割线 + 面板新增自动存档 + 轻提示）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: submitReturnClick,
    render: chatDesktop,
  },
  {
    name: 'desktop-bot-points',
    title: '桌面 · 伙伴固定会话 + 右侧「存档点」面板',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/chat/${pmBot.session_id}?panel=restore-points`,
    fixtures: botFixtures,
    render: chatDesktop,
  },

  // ----- Phone frames (iPhone 17 Pro) -----
  {
    name: 'phone-points-list',
    title: '手机 · 存档点列表（当前标记 + 手动/自动）',
    ...phone(1060),
    status: 'shipped',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeManageOnlyFixtures,
    render: chatPhone,
  },
  {
    name: 'phone-point-confirm',
    title: '手机 · 回到存档点确认（默认勾选自动保存当前存档）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: openConfirmClick,
    render: chatPhone,
  },
  {
    name: 'phone-point-confirm-unticked',
    title: '手机 · 回到存档点确认（取消勾选自动保存：警告色 + 危险按钮）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: untickConfirmClick,
    render: chatPhone,
  },
  {
    name: 'phone-point-confirm-present',
    title: '手机 · 回到存档点确认（当前状态已经保存过，无勾选框）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnPresentFixtures,
    click: openConfirmClick,
    render: chatPhone,
  },
  {
    name: 'phone-point-busy',
    title: '手机 · 存档点列表（会话运行中）',
    ...phone(1120),
    status: 'shipped',
    route: `/chat/${SES_BUSY}?panel=restore-points`,
    fixtures: busyFixtures,
    render: chatPhone,
  },
  {
    name: 'phone-after-return',
    title: '手机 · 回到存档点后的会话页（无残留分割线 + 底部轻提示）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: `/chat/${SES_MAIN}?panel=restore-points`,
    fixtures: activeReturnFixtures,
    click: submitReturnClick,
    render: chatPhone,
  },
  {
    name: 'phone-bot-points',
    title: '手机 · 伙伴固定会话的存档点列表',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: `/chat/${pmBot.session_id}?panel=restore-points`,
    fixtures: botFixtures,
    render: chatPhone,
  },
]);

export default designFrames;
