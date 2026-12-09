// Agent reply Session & Bot mentions across Web/Desktop, Phone (390 wide), and IM (Slack).
// Demonstrates:
// - a resolved Session with a short title (clickable SessionMentionChip)
// - a resolved Session with a very long title (ellipsis truncation, unchanged line height)
// - a Bot mention beside it (BotMentionChip with avatar)
// - an id that does not resolve (exact plain text, no broken chip)
// - the same reply formatted as a Slack IM message (clickable title links with public URL,
//   and title alone when no public address is configured).
import { Markdown } from '@/components/ui/markdown';
import type { MentionReference } from '@/lib/mentions';

import { frames } from '../../frame';
import { SlackMentionPreview } from '../../kit/im-mention-preview';
import { bot, demoBots } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';
import {
  agentSays,
  chatDesktop,
  chatFixtures,
  chatPhone,
  chatRoute,
  message,
  userSays,
} from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const SHORT_TITLE = tText('登录跳转修复', 'Auth redirect fix');
const ACP_TITLE = 'Any ACP Agent design frames';
const LONG_TITLE = tText(
  'Fix Chat disclosure flash and ActivityGroup collapse 移动端网络切换核对清单',
  'Fix Chat disclosure flash and ActivityGroup collapse reconnect verification checklist',
);
const BOT_NAME = tText('产品伙伴', 'Product Partner');

const mentionBots = [
  ...demoBots,
  bot('product', BOT_NAME, tText('产品方向、体验与研发协调', 'Product direction and delivery coordination'), {
    kind: 'emoji',
    emoji: '🧭',
    hue: 165,
  }),
];

const conversation = [
  userSays(
    tText(
      '把 ACP 设计图、登录跳转修复和弱网重连核对都派出去，顺便抄送产品伙伴。',
      'Dispatch the ACP design frames, auth redirect fix, and reconnect audit, and loop in Product Partner.',
    ),
    12,
  ),
  agentSays(
    tText(
      [
        '### 本轮派发与跟进 #<sesw34zgzgcvp>',
        '',
        'ACP 的设计图已经派给 Gemini（#<sesacpdesign1>），后台 @<agent:vibey> 正在跟进 [发版前检查](#<sesw34zgzgcvp>)，同时抄送 @<bot:product> 复核。这一句故意不放任何芯片，用来直接对照段落上下行距是否因为嵌入芯片而发生跳动。',
        '',
        '- 会话链接：#seslongtitle1',
        '- **重点跟进 #<sesw34zgzgcvp> 与 @<bot:product>（@<agent:vibey>）的回归结果**',
        '- 旧编号 #<sesmissing99> 在当前工作区找不到所以保留原样，反引号包裹的 `#<sesw34zgzgcvp>` 渲染为标签，混合命令 `vibe run #<sesw34zgzgcvp>` 保持代码',
      ].join('\n'),
      [
        '### Dispatch summary #<sesw34zgzgcvp>',
        '',
        'Sent the ACP design frames to Gemini (#<sesacpdesign1>), started @<agent:vibey> on [release check](#<sesw34zgzgcvp>), and looped in @<bot:product> for review. This plain trailing sentence carries no chips so you can compare line spacing directly against the lines above.',
        '',
        '- Session link: #seslongtitle1',
        '- **Priority sign-off for #<sesw34zgzgcvp> with @<bot:product> (@<agent:vibey>)**',
        '- Stale id #<sesmissing99> stays verbatim, backticked `#<sesw34zgzgcvp>` renders as a chip, and mixed code `vibe run #<sesw34zgzgcvp>` stays code',
      ].join('\n'),
    ),
    8,
    {
      content: {
        references: [
          { kind: 'session', session_id: 'sesw34zgzgcvp', title: SHORT_TITLE, openable: true },
          { kind: 'session', session_id: 'sesacpdesign1', title: ACP_TITLE, openable: true },
          { kind: 'session', session_id: 'seslongtitle1', title: LONG_TITLE, openable: true },
          { kind: 'bot', handle: 'product', display_name: BOT_NAME },
          { kind: 'agent', name: 'vibey' },
        ],
      },
    },
  ),
];

const mentionChatFixtures = chatFixtures({
  session: { title: tText('后台任务派发与跟进', 'Background task dispatch') },
  messages: conversation,
  api: { '/api/config': { ...settingsConfig, language: undefined } },
  extra: { bots: mentionBots },
});

const harnessConversation = [
  message(
    'harness',
    'harness',
    tText(
      '请跟进 #<sesw34zgzgcvp>，完成后汇报给 @<bot:product>。',
      'Follow up on #<sesw34zgzgcvp> and report back to @<bot:product>.',
    ),
    15,
    {
      author_name: 'agent_run',
      author_id: 'run_bot1',
      native_message_id: 'agent_run:run_bot1',
      source_session_id: 'ses_product',
      source_session_title: null,
      source_session_agent_name: 'product',
      content: {
        references: [
          { kind: 'session', session_id: 'sesw34zgzgcvp', title: SHORT_TITLE, openable: true },
          { kind: 'bot', handle: 'product', display_name: BOT_NAME },
        ],
      },
    },
  ),
  message(
    'harness',
    'harness',
    tText(
      '[The dispatched Turn ended without writing back; its last reply is below.]\n已完成复核，长链路清单见 #seslongtitle1，已抄送 @<bot:product>；旧编号 #<sesmissing99> 保留原样。\n\n[Reply truncated; use `vibe data query` to read #<sesw34zgzgcvp>\'s transcript in full.]',
      '[The dispatched Turn ended without writing back; its last reply is below.]\nAudit complete — see #seslongtitle1, copied @<bot:product>, and stale #<sesmissing99> stays verbatim.\n\n[Reply truncated; use `vibe data query` to read #<sesw34zgzgcvp>\'s transcript in full.]',
    ),
    6,
    {
      author_name: 'agent_run',
      author_id: 'run_cb2',
      native_message_id: 'agent_run:run_cb2',
      source_session_id: 'sesw34zgzgcvp',
      source_session_title: SHORT_TITLE,
      source_session_agent_name: 'claude',
      content: {
        references: [
          { kind: 'session', session_id: 'sesw34zgzgcvp', title: SHORT_TITLE, openable: true },
          { kind: 'session', session_id: 'seslongtitle1', title: LONG_TITLE, openable: true },
          { kind: 'bot', handle: 'product', display_name: BOT_NAME },
        ],
      },
    },
  ),
];

const harnessChatFixtures = chatFixtures({
  session: { title: tText('后台任务派发与跟进', 'Background task dispatch') },
  messages: harnessConversation,
  api: { '/api/config': { ...settingsConfig, language: undefined } },
  extra: { bots: mentionBots },
});

const hoverChipRefs: MentionReference[] = [
  { kind: 'bot', handle: 'main', display_name: '歪比' },
  { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
  { kind: 'bot', handle: 'gone', display_name: '前任助理' },
  { kind: 'session', session_id: 'sesw34zgzgcvp', title: '登录跳转修复', openable: true },
  { kind: 'agent', name: 'vibey', openable: true },
];

const hoverComparisonFixtures = workbenchFixtures(
  { '/api/config': { ...settingsConfig, language: 'zh' } },
  { bots: mentionBots },
);

const chipHoverComparison = () => (
  <div className="flex h-full items-center justify-center bg-bg p-6">
    <div className="w-full rounded-2xl border border-edge bg-surface px-4 py-3 text-[14px] leading-relaxed text-foreground shadow-elevation-0">
      <Markdown
        content={[
          '默认状态：@<bot:main>、#<sesw34zgzgcvp>、@<agent:vibey> 与已删除的 @<bot:gone>。',
          '',
          '悬停状态：请 @<bot:product> 复核 #<sesw34zgzgcvp> 的改动。',
        ].join('\n')}
        references={hoverChipRefs}
        agentMentions
        className="vr-markdown--inherit-size"
      />
    </div>
  </div>
);

const imFixtures = workbenchFixtures({
  '/api/config': { ...settingsConfig, language: undefined },
});

const designFrames = frames([
  {
    name: 'desktop',
    title: '会话 · Agent 回复里的 Session 与 Bot 引用 · 桌面',
    width: 1192,
    height: 760,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: mentionChatFixtures,
    render: chatDesktop,
  },
  {
    name: 'phone',
    title: '会话 · Agent 回复里的 Session 与 Bot 引用 · 手机 390',
    width: 390,
    height: 860,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: mentionChatFixtures,
    render: chatPhone,
  },
  {
    name: 'harness-phone',
    title: '会话 · Harness 气泡里的 Session 与 Bot 引用 · 手机 390',
    width: 390,
    height: 760,
    status: 'shipped',
    themes: ['light'],
    route: chatRoute(),
    fixtures: harnessChatFixtures,
    click: ['role=button[name=/The dispatched Turn/]'],
    render: chatPhone,
  },
  {
    name: 'chip-hover',
    title: '会话 · Bot 与 Session 提及芯片悬停对照',
    width: 580,
    height: 132,
    status: 'shipped',
    fixtures: hoverComparisonFixtures,
    hover: 'a[data-bot-mention="product"]',
    render: chipHoverComparison,
  },
  {
    name: 'im-slack',
    title: 'IM · Slack 上的同一条 Agent 回复',
    width: 560,
    height: 460,
    status: 'proposed',
    themes: ['light'],
    fixtures: imFixtures,
    render: () => (
      <SlackMentionPreview
        isEn={isEn}
        shortTitle={SHORT_TITLE}
        longTitle={LONG_TITLE}
        botName={BOT_NAME}
      />
    ),
  },
]);

export default designFrames;
