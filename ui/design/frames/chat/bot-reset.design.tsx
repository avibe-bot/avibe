// Reset conversation for a Bot's permanent Session (desktop & phone 390px, zh & en, light):
// (1) the ··· menu item, (2) the confirmation dialog, (3) the quiet divider in place,
// (4) the safety-refusal failure notice carrying the Reset conversation button.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { botConversationApi, message as botMessage } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { ok } from '../models/fixtures';
import { consolePage } from '../workbench/fixtures';
import { at, withChatProviders } from './fixtures';

const [main] = team;

const desktopConversation = consolePage(
  withChatProviders(
    <Routes>
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Routes>,
  ),
);

const dividerTranscript = [
  ...mainTranscript,
  {
    ...botMessage('ses_main', 'm_reset', 'agent', '', 3),
    author: 'system' as const,
    source: 'system' as const,
    type: 'notify',
    metadata: { event: 'conversation_reset' },
  },
  botMessage('ses_main', 'm4', 'user', '我们继续整理这周的发布清单吧。', 2),
  botMessage('ses_main', 'm5', 'agent', '好的，我已经从记忆里找回周一发布的事项：欢迎流程上线和新的试用登录安全审查，现在按优先级接着往下排。', 1),
];

const refusalTurnId = 'turn_safety_refusal';
const refusalTranscript = [
  ...mainTranscript,
  botMessage('ses_main', 'm_ask', 'user', '帮我把这段用户反馈原文直接转成工单摘要。', 2),
  {
    ...botMessage('ses_main', 'm_refusal', 'agent', '模型拒绝回答这个问题，这一轮没有完成。', 1),
    author: 'agent' as const,
    source: 'agent' as const,
    type: 'notify',
    metadata: {
      event: 'backend_failure',
      backend: 'vibey',
      failure_id: `turn:${refusalTurnId}`,
      turn_id: refusalTurnId,
    },
  },
];

const refusalProvenanceApi = {
  [`/api/models/turns/${refusalTurnId}/provenance`]: ok({
    provenance: {
      contract_version: 23,
      turn_id: refusalTurnId,
      ts: at(1),
      agent: 'vibey',
      requested_model_id: 'claude-sonnet-5-5',
      outcome: 'failed_terminal',
      failed_attempts: [],
      served: null,
      canceled_attempt: null,
      terminal_error: {
        source_id: 'src_relayclaude',
        configured_model_id: 'claude-sonnet-5-5',
        channel: 'hub',
        reason: 'backend_error',
        stream_started: null,
        error_kind: 'safety',
      },
      model_supply_state: null,
      blockers: [],
    },
  }),
  '/api/models/sources': ok({
    sources: [{ id: 'src_relayclaude', display_name: 'Claude Relay' }],
  }),
};

const baseFixtures = {
  ...teamFixtures,
  api: { ...agentsApi, ...botConversationApi(main, team, mainTranscript) },
};

const dividerFixtures = {
  ...teamFixtures,
  api: { ...agentsApi, ...botConversationApi(main, team, dividerTranscript) },
};

const refusalFixtures = {
  ...teamFixtures,
  api: { ...agentsApi, ...botConversationApi(main, team, refusalTranscript), ...refusalProvenanceApi },
};

const openMenu = ['role=button[name="{t:workbench.sessionActions}"]'];
const openConfirm = [...openMenu, 'role=button[name="{t:bots.conversation.reset}"]'];

const designFrames = frames([
  {
    name: 'menu-desktop',
    title: '伙伴重置对话 · 菜单项（桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: baseFixtures,
    click: openMenu,
    render: desktopConversation,
  },
  {
    name: 'menu-phone',
    title: '伙伴重置对话 · 菜单项（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: baseFixtures,
    click: openMenu,
    render: () => <PhoneConversation />,
  },
  {
    name: 'confirm-desktop',
    title: '伙伴重置对话 · 确认弹窗（桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: baseFixtures,
    click: openConfirm,
    render: desktopConversation,
  },
  {
    name: 'confirm-phone',
    title: '伙伴重置对话 · 确认弹窗（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: baseFixtures,
    click: openConfirm,
    render: () => <PhoneConversation />,
  },
  {
    name: 'divider-desktop',
    title: '伙伴重置对话 · 分隔线（桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: dividerFixtures,
    render: desktopConversation,
  },
  {
    name: 'divider-phone',
    title: '伙伴重置对话 · 分隔线（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: dividerFixtures,
    render: () => <PhoneConversation />,
  },
  {
    name: 'refusal-error-desktop',
    title: '伙伴重置对话 · 安全护栏拦截错误与按钮（桌面）',
    width: 1192,
    height: 760,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: refusalFixtures,
    wait: 150,
    render: desktopConversation,
  },
  {
    name: 'refusal-error-phone',
    title: '伙伴重置对话 · 安全护栏拦截错误与按钮（手机 390px）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: refusalFixtures,
    wait: 150,
    render: () => <PhoneConversation />,
  },
]);

export default designFrames;
