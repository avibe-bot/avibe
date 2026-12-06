// Configured-assistant send refusal on phone width (390px, zh):
// Renders the shipped ChatPage + Composer in phoneShell, submits a real draft via
// the Send button against an HTTP 409 `_coded_error_response`, and captures:
//   1. The Product-approved ZH refusal sentence inside the visible `role="alert"`
//      banner with `break-words`.
//   2. Withdrawal of the rejected optimistic message (never appears accepted).
//   3. Preservation of the user's editable draft inside the real Composer.
// Static fixture render only (not a live backend integration proof).
import { frames } from '../../frame';
import { agentSays, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const REFUSAL_SESSION_ID = 'sesrefusal01';
const REFUSAL_DRAFT = '把刚才的发布检查清单再核对一遍';
const REFUSAL_MESSAGE = 'KimiCode 已停用，这个会话没法继续。可以新开一个会话，换一个助手。';

const history = [
  userSays('先帮我整理一下今天要发布的改动范围。', 22),
  agentSays('已经整理好 3 项必测路径，等确认后可以继续执行下一步。', 20),
];

const refusalResponse = new Response(
  JSON.stringify({
    ok: false,
    code: 'assistant_disabled',
    message: REFUSAL_MESSAGE,
    error: { code: 'assistant_disabled', message: REFUSAL_MESSAGE },
  }),
  { status: 409, headers: { 'content-type': 'application/json' } },
);

const designFrames = frames([
  {
    name: 'phone',
    title: '发送拒绝 · 已停用助手（中文手机宽 · 保留草稿）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: chatRoute(REFUSAL_SESSION_ID),
    fixtures: chatFixtures({
      session: {
        id: REFUSAL_SESSION_ID,
        title: '发布前核对',
        native_session_id: null,
      },
      messages: history,
      draft: REFUSAL_DRAFT,
      api: {
        [`POST /api/sessions/${REFUSAL_SESSION_ID}/messages`]: refusalResponse,
        [`GET /api/sessions/${REFUSAL_SESSION_ID}/draft`]: { text: REFUSAL_DRAFT, updated_at: '2026-04-17T08:55:00.000Z' },
        [`PUT /api/sessions/${REFUSAL_SESSION_ID}/draft`]: {
          ok: true,
          draft: { text: REFUSAL_DRAFT, updated_at: '2026-04-17T08:56:00.000Z' },
        },
      },
    }),
    click: ['role=button[name="{t:chat.compose.send}"]'],
    render: chatPhone,
  },
]);

export default designFrames;
