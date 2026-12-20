// Shipped 找你 reply chip in the chat composer (docs/plans/2026-12-20-live-board.md section 4.10).
// Renders the real shipped ChatPage, Composer, and ReplyChip with fixtures only (zero kit imports).
// Light theme only: dark theme for the 现场 surface is not designed yet.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';
import {
  SESSION_DRAFT_REPLY_STORAGE_PREFIX,
  type ArmedReplyAsk,
  type EnvelopeRow,
} from '@/lib/board';
import { SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX } from '@/lib/sessionDraftAttachmentsCache';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, botConversationApi, mainBot, message, type WorkbenchFixtures } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { withChatProviders } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';

const REV = '1'.repeat(64);
const minsAgo = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const pmZh = bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 });
const csoZh = bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 });
const botsZh = [mainBot, pmZh, csoZh];

const pmEn = bot('pm', 'Product Manager', 'Backlog and priorities', { kind: 'emoji', emoji: '🧭', hue: 42 });
const csoEn = bot('cso', 'Security Lead', 'Weekly dependency and permission audits', { kind: 'emoji', emoji: '🛡️', hue: 200 });
const botsEn = [mainBot, pmEn, csoEn];

const id = pmZh.session_id;
const SUBJECT_ZH = '2.4 的更新公告写哪几项';
const SUBJECT_EN = 'What the 2.4 announcement lists';
const LONG_ZH = '2.4 的更新公告写哪几项：七项候选里有两项只影响企业版，一项要等商店审核过了才能说，先定这一版对外写的范围';

const transcriptZh = [
  message(id, 'm1', 'user', '2.4 的更新公告什么时候发？', 26 * 60),
  message(
    id,
    'm2',
    'agent',
    '周一随 2.4 一起发。候选有七项：\n\n1. 导出页重做\n2. 搜索更快\n3. 设备同步\n4. 页面历史打包\n5. 提示文案\n6. 反馈入口移到帮助菜单\n7. 更新后的重启提示在各端统一\n\n公告里写哪几项，你定。不急，周五前告诉我就行。',
    25 * 60,
  ),
];

const transcriptEn = [
  message(id, 'm1', 'user', 'When does the 2.4 announcement go out?', 26 * 60),
  message(
    id,
    'm2',
    'agent',
    'Monday with 2.4. Seven candidates:\n\n1. Export page rework\n2. Faster search\n3. Device sync\n4. Show Page history bundle\n5. Copy polish\n6. Feedback entry moved to Help\n7. Unified restart notice\n\nTell me which ones to include before Friday.',
    25 * 60,
  ),
];

const baseApi = {
  ...agentsApi,
  ...vaultApi({ grants: [], requests: [] }),
  '/api/devices/requests/pending': { requests: [], current_device_id: null },
  '/api/config': { ...settingsConfig, language: undefined },
  '/api/session': { remote: true, authenticated: true, email: 'owner@example.com', session_whiteboard: true },
};

function makeFixtures(opts: {
  subject: string;
  lang?: 'zh' | 'en';
  draft?: string;
  withFile?: boolean;
  closed?: boolean;
}): WorkbenchFixtures {
  const { subject, lang = 'zh', draft = '', withFile = false, closed = false } = opts;
  const botTarget = lang === 'en' ? pmEn : pmZh;
  const bots = lang === 'en' ? botsEn : botsZh;
  const transcript = lang === 'en' ? transcriptEn : transcriptZh;
  const conversation = botConversationApi(botTarget, bots, transcript);
  const bootstrapPath = `/api/sessions/${id}/bootstrap`;

  const row: EnvelopeRow = {
    message_id: 'm2',
    session_id: id,
    session_title: null,
    lane_bot_handle: 'pm',
    bot_handle: 'pm',
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject,
    expects: 'reply',
    when: 'whenever',
    created_at: minsAgo(25 * 60),
    answered_at: null,
    buttons: [],
    chosen: null,
    revision: REV,
  };

  const armedReply: ArmedReplyAsk = {
    sessionId: id,
    messageId: 'm2',
    subject,
    revision: REV,
  };

  const storage: Record<string, string> = {
    [`${SESSION_DRAFT_REPLY_STORAGE_PREFIX}${encodeURIComponent(id)}`]: JSON.stringify({
      version: 1,
      generation: 1,
      reply: armedReply,
    }),
  };

  if (withFile) {
    storage[`${SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX}${encodeURIComponent(id)}`] = JSON.stringify({
      version: 1,
      generation: 1,
      attachments: [
        {
          token: 'tok_items',
          name: lang === 'en' ? '2.4-candidates.md' : '2.4-公告候选.md',
          mime: 'text/markdown',
          size: 3_200,
          kind: 'file',
          url: '/api/media/tok_items',
        },
      ],
    });
  }

  return vaultFixtures(
    {
      ...baseApi,
      ...conversation,
      [bootstrapPath]: {
        ...(conversation[bootstrapPath] as Record<string, unknown>),
        draft: { text: draft, updated_at: null },
      },
      [`/api/sessions/${id}/browser-handovers`]: { handovers: [] },
      '/api/inbox/envelopes': { enabled: true, rows: closed ? [] : [row], truncated: false },
    },
    {
      bots,
      botStatus: { [id]: 'running' },
      inboxSessions: teamInbox,
      unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 },
      sessionWhiteboard: true,
      storage,
    },
  );
}

const chat = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);

const renderDesktop = () => <DesktopScreen page={chat} />;
const renderPhone = () => <PhoneConversation />;

const base = { themes: ['light'] as ('light' | 'dark')[], route: `/chat/${id}`, status: 'shipped' as const };
const D = { ...base, width: 1440, height: 900 };
const P = { ...base, width: 390, height: 844 };

const designFrames: FrameSpec[] = frames([
  {
    ...D,
    name: 'desktop',
    title: '找你回复芯片 · 桌面 · 输入框上方显示回复标记',
    fixtures: makeFixtures({ subject: SUBJECT_ZH }),
    render: renderDesktop,
  },
  {
    ...D,
    name: 'desktop-typed',
    title: '找你回复芯片 · 桌面 · 已输入文字',
    fixtures: makeFixtures({ subject: SUBJECT_ZH, draft: '写前四项，第五项并进第二项；六、七不写。' }),
    render: renderDesktop,
  },
  {
    ...D,
    name: 'desktop-long',
    title: '找你回复芯片 · 桌面 · 超长标题单行省略',
    fixtures: makeFixtures({ subject: LONG_ZH }),
    render: renderDesktop,
  },
  {
    ...D,
    name: 'desktop-files',
    title: '找你回复芯片 · 桌面 · 带暂存附件：排在附件行最前且等高，文字与附件一并绑定发出',
    fixtures: makeFixtures({ subject: SUBJECT_ZH, draft: '写前四项，第五项并进第二项；六、七不写。', withFile: true }),
    render: renderDesktop,
  },
  {
    ...P,
    name: 'phone',
    title: '找你回复芯片 · 手机',
    fixtures: makeFixtures({ subject: SUBJECT_ZH }),
    render: renderPhone,
  },
  {
    ...P,
    name: 'phone-long',
    title: '找你回复芯片 · 手机 · 超长标题单行省略',
    fixtures: makeFixtures({ subject: LONG_ZH }),
    render: renderPhone,
  },
  {
    ...P,
    name: 'phone-files',
    title: '找你回复芯片 · 手机 · 带暂存附件',
    fixtures: makeFixtures({ subject: SUBJECT_ZH, draft: '写前四项，第五项并进第二项；六、七不写。', withFile: true }),
    render: renderPhone,
  },
  {
    ...D,
    name: 'desktop-en',
    title: '找你回复芯片 · 桌面 · 英文版式',
    fixtures: makeFixtures({ subject: SUBJECT_EN, lang: 'en' }),
    render: renderDesktop,
  },
  {
    ...P,
    name: 'phone-en',
    title: '找你回复芯片 · 手机 · 英文版式',
    fixtures: makeFixtures({ subject: SUBJECT_EN, lang: 'en' }),
    render: renderPhone,
  },
  {
    ...D,
    name: 'desktop-files-en',
    title: '找你回复芯片 · 桌面 · 英文带附件',
    fixtures: makeFixtures({ subject: SUBJECT_EN, lang: 'en', draft: 'Include the first four.', withFile: true }),
    render: renderDesktop,
  },
  {
    ...D,
    name: 'desktop-closed',
    title: '找你回复芯片 · 桌面 · 期间这件事已结束：原地替换为灰字提示、无 ×，停留 5 秒或发出后离开',
    fixtures: makeFixtures({ subject: SUBJECT_ZH, draft: '写前四项，第五项并进第二项；六、七不写。', closed: true }),
    render: renderDesktop,
  },
  {
    ...P,
    name: 'phone-closed',
    title: '找你回复芯片 · 手机 · 期间这件事已结束：原地替换为灰字提示、无 ×',
    fixtures: makeFixtures({ subject: SUBJECT_ZH, draft: '写前四项。', closed: true }),
    render: renderPhone,
  },
  {
    ...D,
    name: 'desktop-closed-en',
    title: '找你回复芯片 · 桌面 · 英文 · 期间这件事已结束',
    fixtures: makeFixtures({ subject: SUBJECT_EN, lang: 'en', draft: 'Include the first four.', closed: true }),
    render: renderDesktop,
  },
]);

export default designFrames;
