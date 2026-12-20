// 现场, a typed reply to an ask. A row without buttons opens its message, and the reader answers there, in
// the conversation, with the context in front of them. The composer then carries one small removable piece
// above its box, where staged files sit and drawn as they are: 「回复」 and the ask's subject. Sending binds
// the reply to that message, so its row moves to 你回过 (`list-after`); removing the piece makes the message
// an ordinary one. It appears only for a conversation opened from a row: nothing is guessed, and a message
// typed without it closes nothing.
// A bound reply carries no files. While the sign is armed and a file is staged, Send is unavailable and the
// chip row ends in the reason (`desktop-files`); either × clears it.
// All proposals: the owner has not seen this set.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames, type FrameSpec } from '../../frame';
import { asks, listed, replied } from '../../kit/board/asks';
import { botList, bots } from '../../kit/board/cases';
import type { Lang } from '../../kit/board/copy';
import { Glance } from '../../kit/board/glance';
import { ReplyNoFiles, ReplySign } from '../../kit/board/reply';
import { lanes } from '../../kit/board/sessions';
import { AsksList, AsksPopover } from '../../kit/board/stack';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { botConversationApi, message } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { withChatProviders } from '../chat/fixtures';
import { vaultFixtures } from '../vault/fixtures';

import { api, desktopInbox, DRAFT, DRAFT_P } from './fixtures';

const id = bots.pm.session_id;
const subject = (lang: Lang = 'zh') => asks(lang).find((ask) => ask.id === 'notes')!.subject;
// A subject as long as an Agent may write one: the piece keeps one line and ends in an ellipsis.
const LONG = '2.4 的更新公告写哪几项：七项候选里有两项只影响企业版，一项要等商店审核过了才能说，先定这一版对外写的范围';
// The conversation as it opens from the row: the last thing in view is the message that asks.
const transcript = [
  message(id, 'm1', 'user', '2.4 的更新公告什么时候发？', 26 * 60),
  message(
    id,
    'm2',
    'agent',
    '周一随 2.4 一起发。候选有七项：\n\n1. 导出页重做\n2. 搜索更快\n3. 设备同步\n4. 页面历史打包\n5. 提示文案\n6. 反馈入口移到帮助菜单\n7. 更新后的重启提示在各端统一\n\n公告里写哪几项，你定。不急，周五前告诉我就行。',
    25 * 60,
  ),
];
const conversation = botConversationApi(bots.pm, botList, transcript);
const bootstrap = `/api/sessions/${id}/bootstrap`;
/** The conversation with `draft` in its composer, as the composer reloads it. */
const opened = (draft = '', staged: unknown[] = []) =>
  vaultFixtures(
    { ...api, ...conversation, [bootstrap]: { ...(conversation[bootstrap] as Record<string, unknown>), draft: { text: draft, updated_at: null } }, [`/api/sessions/${id}/browser-handovers`]: { handovers: [] } },
    { bots: botList, botStatus: { [id]: 'running' }, storage: { [`avibe.session-draft-attachments.v1.${id}`]: JSON.stringify({ version: 1, generation: 1, attachments: staged }) } },
  );
const sheet = { token: 'tok_items', name: '2.4-公告候选.md', mime: 'text/markdown', size: 3_200, kind: 'file', url: '/api/media/tok_items' };
const fixtures = opened();

const chat = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);
const above = (node: React.ReactNode): Patch => ({
  key: 'reply',
  find: (root) => root.querySelector('[data-composer-root]'),
  place: 'prepend',
  className: 'flex min-w-0',
  node,
});
const desktop = (text: string, lang: Lang = 'zh') => () => (
  <PatchedScreen patches={[above(<ReplySign subject={text} lang={lang} />)]}>
    <DesktopScreen page={chat} />
  </PatchedScreen>
);
// With a staged file the sign joins the shipped chip row, first, and the reason ends that row.
const row = (root: HTMLElement) => root.querySelector('[data-composer-root] > .flex.flex-wrap');
const withFile = () => (
  <PatchedScreen
    patches={[
      { key: 'sign', find: row, place: 'prepend', className: 'flex min-w-0', node: <ReplySign subject={subject()} /> },
      { key: 'why', find: row, place: 'append', className: 'flex', node: <ReplyNoFiles /> },
    ]}
  >
    <DesktopScreen page={chat} />
  </PatchedScreen>
);
const phone = (text: string, lang: Lang = 'zh') => () => (
  <PatchedScreen patches={[above(<ReplySign subject={text} lang={lang} />)]}>
    <PhoneConversation />
  </PatchedScreen>
);

// After sending: the row is in 你回过, with the fact and no words of his (they are in the conversation).
const after = replied(asks(), 'notes', undefined, '刚刚');

const C = { ...DRAFT, route: `/chat/${id}`, fixtures };
const CP = { ...DRAFT_P, route: `/chat/${id}`, fixtures };

const designFrames: FrameSpec[] = frames([
  { ...C, name: 'desktop', title: '回一件没有按钮的事 · 桌面：从清单点开，对话停在那条消息上；输入框上方一小块写着这句话回的是哪一件，可以点 × 去掉', render: desktop(subject()) },
  { ...C, name: 'desktop-typed', title: '回一件没有按钮的事 · 桌面 · 打了字：发出去，这句话就记在那一件上', render: desktop(subject()), fixtures: opened('写前四项，第五项并进第二项；六、七不写。') },
  { ...C, name: 'desktop-files', title: '回一件没有按钮的事 · 桌面 · 还放着一个附件：发不出去，那一排末尾写着为什么；去掉哪一个都行（这一帧里发送键仍是亮的：帧改不了已上线的输入框，做出来时它不可用）', render: withFile, fixtures: opened('写前四项，第五项并进第二项；六、七不写。', [sheet]) },
  { ...C, name: 'desktop-long', title: '回一件没有按钮的事 · 桌面 · 很长的一句：只占一行，末尾省略', render: desktop(LONG) },
  { ...CP, name: 'phone', title: '回一件没有按钮的事 · 手机', render: phone(subject()) },
  { ...CP, name: 'phone-long', title: '回一件没有按钮的事 · 手机 · 很长的一句', render: phone(LONG) },
  { ...C, name: 'desktop-en', title: '回一件没有按钮的事 · 桌面 · 英文（只为看版式）', render: desktop(subject('en'), 'en') },
  {
    ...DRAFT,
    height: 1120,
    name: 'list-after',
    title: '回一件没有按钮的事 · 发出之后 · 清单：那一行到了「你回过」，写着你什么时候回的',
    render: desktopInbox(<Glance lanes={lanes('zh', after)} asks={after} />, <AsksPopover className="absolute right-46 top-88 z-40"><AsksList asks={listed(after, 'pm')} of={{ bot: 'pm', name: lanes()[0].name }} /></AsksPopover>),
  },
]);

export default designFrames;
