// Find within the current conversation (avibe-bot/avibe#4238).
// Browser-style Find scoped to the open conversation, on desktop (1192×900) and phone (390×844),
// rendered on the real shipped ChatPage in zh and en, light and dark:
// - closed: untouched header, unsent draft preserved in the composer
// - entry: where Find opens from the existing ⋯ session menu (plus Cmd/Ctrl+F on desktop)
// - matches: open with query, "3 / 12", active gold highlight + passive soft-gold highlights
// - loading-older: jumping to a match in older, not-yet-loaded history being brought in
// - no-matches: calm muted "No matches" / "无匹配", nothing alarming
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames } from '../../frame';
import { ChatFindStage, type ChatFindStageProps } from '../../kit/chat-find';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { agentSays, chatFixtures, chatRoute, userSays, withChatProviders } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const SESSION_TITLE = tText('3.2.10 发布前核对', '3.2.10 release check');
const MATCH_QUERY = tText('发布', 'release');
const NO_MATCH_QUERY = tText('归档策略', 'retention policy');
const UNSENT_DRAFT = tText(
  '顺便确认一下 iOS TestFlight 的包也一起走这个流程。',
  'Also double-check that the iOS TestFlight build follows the same checklist.',
);

const conversation = [
  userSays(
    tText(
      '整理一下 3.2.10 发布前要确认的几件事，尤其是桌面端和手机端的兼容。',
      'List what we need to verify before the 3.2.10 release, especially desktop and phone parity.',
    ),
    45,
  ),
  agentSays(
    tText(
      '这次发布主要核对四项：\n\n1. **会话内查找**：高亮当前对话里的匹配项，并按需加载更早的历史消息。\n2. **草稿保留**：跳回旧消息查看上下文后，输入框里未发送的内容保持不动。\n3. **桌面端与手机端**：桌面端用 Cmd/Ctrl+F 打开，手机端从会话菜单进入。\n4. **发布前回归**：在本地回归环境走完通知、多实例和 Show Page 检查后再切正式发布包。',
      'Four checks for this release:\n\n1. **Find in chat**: highlight matches across the conversation and load older history on demand.\n2. **Keep drafts**: jumping to earlier messages leaves unsent composer text untouched.\n3. **Desktop and phone**: Cmd/Ctrl+F on desktop, session menu entry on phone.\n4. **Pre-release walkthrough**: verify notifications, multiple instances, and Show Pages before cutting the release build.',
    ),
    42,
  ),
  userSays(
    tText(
      '第 1 项和第 2 项没问题。另外这次发布说明里要不要把查找快捷键写进去？',
      'Items 1 and 2 look good. Should the release notes mention the Find shortcut?',
    ),
    18,
  ),
  agentSays(
    tText(
      '可以，在发布说明里提一句桌面端支持 Cmd/Ctrl+F、手机端从会话菜单打开就够了，不用展开细节。',
      'Yes — one short line in the release notes for Cmd/Ctrl+F on desktop and the menu entry on phone is plenty.',
    ),
    12,
  ),
];

function findFixtures() {
  return chatFixtures({
    session: { title: SESSION_TITLE },
    messages: conversation,
    draft: UNSENT_DRAFT,
    // Keep the frame's --lang active instead of letting settingsConfig override i18n back to zh.
    api: { '/api/config': { ...settingsConfig, language: undefined } },
  });
}

const chatPageNode = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);

const desktopStage = (props: Omit<ChatFindStageProps, 'viewport' | 'children'>) => () => (
  <ChatFindStage viewport="desktop" {...props}>
    {consolePage(chatPageNode)()}
  </ChatFindStage>
);

const phoneStage = (props: Omit<ChatFindStageProps, 'viewport' | 'children'>) => () => (
  <ChatFindStage viewport="phone" {...props}>
    {phoneShell('/chat/:sessionId', <ChatPage />)()}
  </ChatFindStage>
);

const designFrames = frames([
  {
    name: 'closed',
    title: '会话内查找 · 关闭态（桌面）',
    width: 1192,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: desktopStage({ mode: 'closed' }),
  },
  {
    name: 'entry',
    title: '会话内查找 · 入口（桌面会话菜单 + ⌘F 提示）',
    width: 1192,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: desktopStage({ mode: 'entry' }),
  },
  {
    name: 'matches',
    title: '会话内查找 · 打开并高亮匹配项（3 / 12，桌面）',
    width: 1192,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: desktopStage({
      mode: 'open',
      query: MATCH_QUERY,
      status: { kind: 'matches', current: 3, total: 12 },
      activeOccurrence: 1,
    }),
  },
  {
    name: 'loading-older',
    title: '会话内查找 · 跳转至未加载的更早历史（加载中，桌面）',
    width: 1192,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: desktopStage({
      mode: 'open',
      query: MATCH_QUERY,
      status: { kind: 'loading', current: 1, total: 12 },
      activeOccurrence: null,
      scrollTop: true,
    }),
  },
  {
    name: 'no-matches',
    title: '会话内查找 · 无匹配（桌面）',
    width: 1192,
    height: 900,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: desktopStage({
      mode: 'open',
      query: NO_MATCH_QUERY,
      status: { kind: 'none' },
    }),
  },
  {
    name: 'phone-closed',
    title: '会话内查找 · 关闭态（手机 390）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: phoneStage({ mode: 'closed' }),
  },
  {
    name: 'phone-entry',
    title: '会话内查找 · 入口（手机会话菜单，390）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: phoneStage({ mode: 'entry' }),
  },
  {
    name: 'phone-matches',
    title: '会话内查找 · 打开并高亮匹配项（3 / 12，手机 390）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: phoneStage({
      mode: 'open',
      query: MATCH_QUERY,
      status: { kind: 'matches', current: 3, total: 12 },
      activeOccurrence: 1,
    }),
  },
  {
    name: 'phone-loading-older',
    title: '会话内查找 · 跳转至未加载的更早历史（加载中，手机 390）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: phoneStage({
      mode: 'open',
      query: MATCH_QUERY,
      status: { kind: 'loading', current: 1, total: 12 },
      activeOccurrence: null,
      scrollTop: true,
    }),
  },
  {
    name: 'phone-no-matches',
    title: '会话内查找 · 无匹配（手机 390）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: chatRoute(),
    fixtures: findFixtures(),
    render: phoneStage({
      mode: 'open',
      query: NO_MATCH_QUERY,
      status: { kind: 'none' },
    }),
  },
]);

export default designFrames;
