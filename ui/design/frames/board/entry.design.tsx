// 现场, the way in from a conversation: in a Bot's conversation, a small pill above the composer says how
// many asks of this Bot and of the Sessions it dispatched still want a reply from the reader. The warm dot
// leads it when one of them has its author stopped. It is absent when nothing waits. It opens the same
// 「找你」 list (board/list): a popover above the pill on a desktop, a bottom sheet on a phone; the list links
// to 现场.
// All proposals: the owner has not seen this set.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';

import { frames, type FrameSpec } from '../../frame';
import { asks, listed, open } from '../../kit/board/asks';
import { botList, bots } from '../../kit/board/cases';
import { lanes } from '../../kit/board/sessions';
import { AsksEntry, AsksList, AsksPopover, AsksSheet } from '../../kit/board/stack';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { botConversationApi, message } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { withChatProviders } from '../chat/fixtures';
import { vaultFixtures } from '../vault/fixtures';

import { api, DRAFT, DRAFT_P } from './fixtures';

const id = bots.pm.session_id;
const transcript = [
  message(id, 'm1', 'user', '2.5 这周能定版吗？', 9),
  message(
    id,
    'm2',
    'agent',
    '能。主干比 2.4 多 7 个提交，周四定版，周五出安装包。\n\n两件你不用动手的事：\n\n- **搜索改造**在重建索引，还要 20 分钟；建完我跑一遍对比，再告诉你快了多少。\n- **新手引导**的三步已经接上，空状态的文案在补。\n\n要你定的我都放在下面那张清单里了，最要紧的是安装包签名那一条：它停着等你。',
    4,
  ),
];
const fixtures = vaultFixtures({ ...api, ...botConversationApi(bots.pm, botList, transcript), [`/api/sessions/${id}/browser-handovers`]: { handovers: [] } }, { bots: botList, botStatus: { [id]: 'running' }, unreadBySession: { ses_main: 1 } });

const mine = listed(asks(), 'pm');
const TOTAL = open(mine).length;
const of = { bot: 'pm' as const, name: lanes()[0].name };
const list = (phone: boolean) => <AsksList asks={mine} of={of} toBoard phone={phone} />;

const chat = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);
const above = (node: React.ReactNode): Patch => ({
  key: 'entry',
  find: (root) => root.querySelector('[data-composer-root]'),
  place: 'prepend',
  className: 'relative flex flex-col',
  node,
});

const desktop = (opened: boolean) => () => (
  <PatchedScreen
    patches={[
      above(
        <>
          {opened && <AsksPopover className="absolute bottom-full left-0 z-30 mb-2">{list(false)}</AsksPopover>}
          <AsksEntry n={TOTAL} hold open={opened} />
        </>,
      ),
    ]}
  >
    <DesktopScreen page={chat} />
  </PatchedScreen>
);
const phone = (opened: boolean) => () => (
  <PatchedScreen patches={[above(<AsksEntry n={TOTAL} hold />)]}>
    <PhoneConversation overlay={opened ? <AsksSheet>{list(true)}</AsksSheet> : undefined} />
  </PatchedScreen>
);

const C = { ...DRAFT, route: `/chat/${id}`, fixtures };
const CP = { ...DRAFT_P, route: `/chat/${id}`, fixtures };

const designFrames: FrameSpec[] = frames([
  { ...CP, name: 'phone', title: '对话入口 · 手机 · 输入框上方一枚小入口；没有事找你时它不在', render: phone(false) },
  { ...CP, name: 'phone-open', title: '对话入口 · 手机 · 点开：底部弹层，这位伙伴和它派出的会话找你的事', render: phone(true) },
  { ...C, name: 'desktop', title: '对话入口 · 桌面 · 同一枚入口', render: desktop(false) },
  { ...C, name: 'desktop-open', title: '对话入口 · 桌面 · 点开：入口上方的浮层', render: desktop(true) },
]);

export default designFrames;
