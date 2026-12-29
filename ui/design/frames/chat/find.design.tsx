// Find within the current conversation (avibe-bot/avibe#4238), rendered by the shipped ChatPage.
// Desktop (1192×900) and phone (390×844), zh and en, light and dark:
// - closed: untouched header, unsent draft preserved in the composer
// - entry: ⋯ session menu open showing "Find in chat" / "在对话中查找" (plus ⌘F hint on desktop)
// - matches: open with query, match counter, active gold highlight + passive soft-gold highlights
// - loading-older: stepping into an older, not-yet-loaded match while the slice loads via ?around_id=
// - no-matches: calm muted "No matches" / "无匹配", nothing alarming
import { frames, type FrameStep } from '../../frame';
import { UNANSWERED } from '../../shell/network';
import { settingsConfig } from '../settings/fixtures';
import { CHAT_ID, agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const SESSION_TITLE = tText('3.2.10 发布前核对', '3.2.10 release check');
const MATCH_QUERY = tText('发布', 'release');
const NO_MATCH_QUERY = tText('归档策略', 'retention policy');
const UNSENT_DRAFT = tText(
  '顺便确认一下 iOS TestFlight 的包也一起走这个流程。',
  'Also double-check that the iOS TestFlight build follows the same checklist.',
);

const m0 = userSays(
  tText(
    '整理一下 3.2.10 发布前要确认的几件事，尤其是桌面端和手机端的兼容。',
    'List what we need to verify before the 3.2.10 release, especially desktop and phone parity.',
  ),
  45,
);
const m1 = agentSays(
  tText(
    '这次发布主要核对四项：\n\n1. **会话内查找**：高亮当前对话里的匹配项，并按需加载更早的历史消息。\n2. **草稿保留**：跳回旧消息查看上下文后，输入框里未发送的内容保持不动。\n3. **桌面端与手机端**：桌面端用 Cmd/Ctrl+F 打开，手机端从会话菜单进入。\n4. **发布前回归**：在本地回归环境走完通知、多实例和 Show Page 检查后再切正式发布包。',
    'Four checks for this release:\n\n1. **Find in chat**: highlight matches across the conversation and load older history on demand.\n2. **Keep drafts**: jumping to earlier messages leaves unsent composer text untouched.\n3. **Desktop and phone**: Cmd/Ctrl+F on desktop, session menu entry on phone.\n4. **Pre-release walkthrough**: verify notifications, multiple instances, and Show Pages before cutting the release build.',
  ),
  42,
);
const m2 = userSays(
  tText(
    '第 1 项和第 2 项没问题。另外这次发布说明里要不要把查找快捷键写进去？',
    'Items 1 and 2 look good. Should the release notes mention the Find shortcut?',
  ),
  18,
);
const m3 = agentSays(
  tText(
    '可以，在发布说明里提一句桌面端支持 Cmd/Ctrl+F、手机端从会话菜单打开就够了，不用展开细节。',
    'Yes — one short line in the release notes for Cmd/Ctrl+F on desktop and the menu entry on phone is plenty.',
  ),
  12,
);

const conversation = [m0, m1, m2, m3];

const basePath = `/api/sessions/${CHAT_ID}`;

function findFixtures(options: {
  findResponse?: { matches: Array<{ message_id: string; count: number }>; total: number } | (() => Response);
  unansweredAround?: boolean;
} = {}) {
  const api: Record<string, unknown> = {
    // Keep the frame's --lang active instead of letting settingsConfig override i18n back to zh.
    '/api/config': { ...settingsConfig, language: undefined },
    [`GET ${basePath}/messages/find`]: options.findResponse ?? { matches: [], total: 0 },
  };
  if (options.unansweredAround) {
    api[`GET ${basePath}/messages`] = UNANSWERED;
  }
  return chatFixtures({
    session: { title: SESSION_TITLE },
    messages: conversation,
    draft: UNSENT_DRAFT,
    api,
  });
}

// 12 total matches across the stored conversation (6 in earlier unloaded history + 6 loaded here).
const matchesServerResponse = {
  matches: [
    { message_id: 'msg_older_1', count: 6 },
    { message_id: m0.id, count: 1 },
    { message_id: m1.id, count: 3 },
    { message_id: m2.id, count: 1 },
    { message_id: m3.id, count: 1 },
  ],
  total: 12,
};

// Older-only match scenario: stepping back from the first loaded match lands on an unloaded message.
const loadingOlderServerResponse = {
  matches: [
    { message_id: 'msg_older_1', count: 6 },
    { message_id: m0.id, count: 1 },
    { message_id: m1.id, count: 3 },
    { message_id: m2.id, count: 1 },
    { message_id: m3.id, count: 1 },
  ],
  total: 12,
};

const openMenuStep = 'role=button[name="{t:workbench.sessionActions}"]';
const openFindSteps: FrameStep[] = [
  openMenuStep,
  'role=button[name="{t:chat.find.menuAction}"]',
];

const barSteps = (
  viewport: 'desktop' | 'phone',
  query: string,
  prevClicks = 0,
): FrameStep[] => [
  ...openFindSteps,
  { fill: `[data-chat-find-bar="${viewport}"] input`, text: query },
  ...Array.from(
    { length: prevClicks },
    () => `[data-chat-find-bar="${viewport}"] button[aria-label="{t:chat.find.previous}"]`,
  ),
];

const findErrorResponse = () => new Response(
  JSON.stringify({ ok: false, error: 'search unavailable' }),
  { status: 400, headers: { 'content-type': 'application/json' } },
);

const designFrames = frames([
  {
    name: 'closed',
    title: '会话内查找 · 关闭态（桌面）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: chatDesktop,
  },
  {
    name: 'entry',
    title: '会话内查找 · 入口（桌面会话菜单 + ⌘F 提示）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    click: [openMenuStep],
    render: chatDesktop,
  },
  {
    name: 'matches',
    title: '会话内查找 · 打开并高亮匹配项（8 / 12，桌面）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures({ findResponse: matchesServerResponse }),
    // Start at newest loaded match (12/12), step up 4 times to land on m1's first match (8/12).
    click: barSteps('desktop', MATCH_QUERY, 4),
    wait: 200,
    render: chatDesktop,
  },
  {
    name: 'loading-older',
    title: '会话内查找 · 跳转至未加载的更早历史（加载中，桌面）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures({ findResponse: loadingOlderServerResponse, unansweredAround: true }),
    // Step up 6 times from 12/12 into unloaded msg_older_1 (6/12) → fetches ?around_id= (UNANSWERED).
    click: barSteps('desktop', MATCH_QUERY, 6),
    wait: 200,
    render: chatDesktop,
  },
  {
    name: 'no-matches',
    title: '会话内查找 · 无匹配（桌面）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    click: barSteps('desktop', NO_MATCH_QUERY),
    wait: 200,
    render: chatDesktop,
  },
  {
    name: 'search-failed',
    title: '会话内查找 · 搜索失败不说「无匹配」（桌面）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures({ findResponse: findErrorResponse }),
    click: barSteps('desktop', NO_MATCH_QUERY),
    wait: 200,
    render: chatDesktop,
  },
  {
    name: 'phone-closed',
    title: '会话内查找 · 关闭态（手机 390）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: chatPhone,
  },
  {
    name: 'phone-entry',
    title: '会话内查找 · 入口（手机会话菜单，390）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    click: [openMenuStep],
    render: chatPhone,
  },
  {
    name: 'phone-matches',
    title: '会话内查找 · 打开并高亮匹配项（8 / 12，手机 390）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures({ findResponse: matchesServerResponse }),
    click: barSteps('phone', MATCH_QUERY, 4),
    wait: 200,
    render: chatPhone,
  },
  {
    name: 'phone-loading-older',
    title: '会话内查找 · 跳转至未加载的更早历史（加载中，手机 390）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures({ findResponse: loadingOlderServerResponse, unansweredAround: true }),
    click: barSteps('phone', MATCH_QUERY, 6),
    wait: 200,
    render: chatPhone,
  },
  {
    name: 'phone-no-matches',
    title: '会话内查找 · 无匹配（手机 390）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: findFixtures(),
    click: barSteps('phone', NO_MATCH_QUERY),
    wait: 200,
    render: chatPhone,
  },
]);

export default designFrames;
