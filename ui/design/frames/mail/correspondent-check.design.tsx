// "Is this still the same correspondent?" (proposal). A Bot here exchanges letters with a Bot on another
// Avibe; one day that Avibe has a new mail key, or its address leads to another Avibe. Avibe cannot tell a
// new computer from a new owner or an impostor, so the letters wait until the person answers; no Bot may.
// It is asked where he already approves things for a Bot, in the shape of a Vault request: a card at the end
// of that Bot's chat and a row among the Inbox's pending requests (kit/mail-correspondent-check). Every other
// row is the shipped page's own. Phone 390 and desktop 1192; the same frames read in English with `--lang en`.
//   open      the question, with 2 letters waiting (one each way)
//   yes       answered yes: the card stays as the record
//   no        answered no: nobody outside is told, the letters are kept, and the card carries the way back
//   moved     the other cause, one sentence differs: the address now leads to another Avibe
//   inbox     the same question as a pending request in the Inbox, with the Bot it belongs to
//   variants  one letter, none, and the two records when no letter waited
// The Inbox's own count of pending requests is the shipped component's and does not count the proposed row.
import type { ReactNode } from 'react';
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';
import type { VaultRequest, WorkbenchMessage } from '@/context/ApiContext';
import { VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS } from '@/lib/vaultPendingRequests';

import { frames, type FrameSpec } from '../../frame';
import { type CheckCopy, type CheckState, MailCorrespondentCheck } from '../../kit/mail-correspondent-check';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, botConversationApi, inboxRow, mainBot, message } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, teamFixtures } from '../../shell/teamFixtures';
import { withChatProviders } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { accessRequest, vaultApi, vaultFixtures } from '../vault/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The case: this Avibe's release Bot writes with the QA Bot of another Avibe about a release -----

// The Bot writes to one Bot over there; the question is about that Avibe (a sealed letter does not say
// which of its Bots wrote), so the card names the Avibe's address, without a Bot.
const PEER = 'qa@harbor.avibe.email';
const ADDRESS = 'harbor.avibe.email';
const release = bot('release', pick('发布负责人', 'Release lead'), pick('版本发布与验收', 'Releases and sign-off'), { kind: 'emoji', emoji: '🚀', hue: 262 });
const bots = [mainBot, release];
const ID = release.session_id;

const says = (id: string, author: 'user' | 'agent', zh: string, en: string, minutesAgo: number) => message(ID, id, author, pick(zh, en), minutesAgo);
const held = pick(
  `给 ${PEER} 的第二封信还没发出去，要你先确认还是不是原来的对方，信等着你的回答。`,
  `My second letter to ${PEER} has not been sent. You are asked first whether it is still the same correspondent; the letter waits for your answer.`,
);
const transcript: WorkbenchMessage[] = [
  says('m1', 'user', '候选版的 Windows 安装包，让 harbor 那边的 QA 再验一遍，过了就发。', "Have the QA on harbor check the candidate's Windows installer once more. Ship when it passes.", 20 * 60),
  says('m2', 'agent', `已经写信给 ${PEER}，附了安装包的校验值。回信到了我告诉你。`, `I wrote to ${PEER} with the installer's checksums. I'll tell you when the answer is in.`, 20 * 60 - 1),
  says('m3', 'agent', held, held, 12),
];

// ----- The words (Product's; the kit reads them from here) -----

type Cause = 'key' | 'moved';
const cannotTell = pick(
  '对方换了电脑、换了主人，或者有人冒充，都会这样，Avibe 分不出来。',
  "A new computer, a new owner or an impostor would all look like this; Avibe can't tell which.",
);
const copyOf = (cause: Cause, letters: number): CheckCopy => ({
  title: pick('还是原来的对方吗？', 'Is this still the same correspondent?'),
  body: (address: ReactNode) =>
    cause === 'key'
      ? pick(<>{address} 的邮件钥匙换了。{cannotTell}</>, <>The mail key of {address} has changed. {cannotTell}</>)
      : pick(<>{address} 现在指向另一台 Avibe。{cannotTell}</>, <>{address} now leads to another Avibe. {cannotTell}</>),
  waiting: letters ? pick(`${letters} 封信在等你。`, letters === 1 ? '1 letter is waiting.' : `${letters} letters are waiting.`) : undefined,
  yes: pick('是，继续收发', 'Yes, keep writing'),
  no: pick('不是，拦下', 'No, block'),
  kept: letters
    ? pick(`已确认，${letters} 封信已放行。`, letters === 1 ? 'Confirmed. 1 letter was released.' : `Confirmed. ${letters} letters were released.`)
    : pick('已确认。', 'Confirmed.'),
  blocked: letters
    ? pick(
        `已拦下，对方不会收到通知。${letters} 封信先留着，14 天后删除。`,
        `Blocked. They won't be told. ${letters === 1 ? '1 letter is' : `${letters} letters are`} kept for 14 days.`,
      )
    : pick('已拦下，对方不会收到通知。', "Blocked. They won't be told."),
  allowAgain: pick('改回继续收发', 'Allow again'),
});

const card = (state: CheckState, cause: Cause = 'key', letters = 2) => (
  <MailCorrespondentCheck state={state} address={ADDRESS} copy={copyOf(cause, letters)} />
);

// ----- In the Bot's chat: the card follows the transcript's last row, where a Vault request card stands -----

const chatFixtures = (() => {
  const api = botConversationApi(release, bots, transcript);
  return { ...teamFixtures, bots, api: { ...agentsApi, ...api } };
})();
const atEnd = (node: ReactNode): Patch[] => [
  { key: 'check', find: (root) => root.querySelector('[data-message-id="m3"]'), place: 'after', className: 'flex w-full pt-2', node },
];
const chat = withChatProviders(
  <Routes>
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes>,
);
const onDesktop = (patches: Patch[]) => consolePage(<PatchedScreen patches={patches}>{chat}</PatchedScreen>);
const onPhone = (patches: Patch[]) => () => (
  <PatchedScreen patches={patches}>
    <PhoneConversation />
  </PatchedScreen>
);

const scenes: { name: string; title: string; node: ReactNode }[] = [
  { name: 'open', title: '还是原来的对方吗 · 邮件钥匙换了，2 封信在等', node: card('open') },
  { name: 'yes', title: '还是原来的对方吗 · 答了是', node: card('kept') },
  { name: 'no', title: '还是原来的对方吗 · 答了不是', node: card('blocked') },
  { name: 'moved', title: '还是原来的对方吗 · 地址指向了另一台 Avibe', node: card('open', 'moved') },
];
const inChat = scenes.flatMap((scene): FrameSpec[] => {
  const shared = { status: 'proposed' as const, route: `/chat/${ID}`, fixtures: chatFixtures };
  return [
    { ...shared, name: `${scene.name}-phone`, title: `${scene.title} · 手机`, width: 390, height: 844, render: onPhone(atEnd(scene.node)) },
    { ...shared, name: `${scene.name}-desktop`, title: `${scene.title} · 桌面`, width: 1192, height: 760, render: onDesktop(atEnd(scene.node)) },
  ];
});

// ----- In the Inbox: a row of the pending requests, after the Vault request that waits there -----

const signing: VaultRequest = {
  ...accessRequest,
  id: 'vrq_signing',
  secret_name: 'WINDOWS_SIGNING_KEY',
  card: {
    ...(accessRequest.card as Record<string, unknown>),
    secret_name: 'WINDOWS_SIGNING_KEY',
    protection: 'protected',
    command: null,
    egress: 'timestamp.digicert.com',
    source_selector: { env: ['WINDOWS_SIGNING_KEY'] },
  },
  session: { id: 'ses_signing', title: pick('给安装包签名', 'Sign the installer'), label: null, platform: 'avibe', scope_kind: 'project', is_workbench: true },
};
const inboxRows = [
  inboxRow(ID, null, release.display_name, held, 12, 1),
  inboxRow('ses_signing', 'avibe', pick('给安装包签名', 'Sign the installer'), pick('安装包已经打好，签名要用 WINDOWS_SIGNING_KEY，等你批准后继续。', 'The installer is built. Signing needs WINDOWS_SIGNING_KEY; I continue once you approve.'), 31, 1),
  inboxRow('ses_notes', 'avibe-docs', pick('更新说明', 'Release notes'), pick('更新说明的中英文都写好了，等版本号定下来就发。', 'The release notes are written in both languages and go out once the version is set.'), 95),
];
const inboxFixtures = vaultFixtures(
  {
    ...vaultApi({ grants: [], requests: [signing] }),
    // No saved language, so the phone shell keeps the frame's (zh or en) rather than adopting zh.
    '/api/config': { ...settingsConfig, language: undefined },
  },
  {
    bots,
    inboxSessions: inboxRows,
    unreadBySession: { [ID]: 1, ses_signing: 1 },
    storage: { [VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox]: JSON.stringify({ state: 'open' }) },
  },
);
const inInbox: Patch[] = [
  {
    key: 'check',
    // The list of pending requests: the Vault request's row is in it.
    find: (root) => root.querySelector('div[class*="rounded-xl"][class*="border-gold/40"]')?.parentElement ?? null,
    place: 'append',
    node: (
      <MailCorrespondentCheck
        state="open"
        surface="inbox"
        address={ADDRESS}
        copy={copyOf('key', 2)}
        bot={{ sessionId: ID, name: release.display_name }}
      />
    ),
  },
];
const inboxPage = <InboxPage onOpenSearch={() => {}} />;
const inboxPhone = phoneShell('/inbox', inboxPage);
const inbox: FrameSpec[] = [
  {
    name: 'inbox-phone',
    title: '还是原来的对方吗 · 收件箱 · 手机',
    width: 390,
    height: 844,
    status: 'proposed',
    route: '/inbox',
    fixtures: inboxFixtures,
    render: () => <PatchedScreen patches={inInbox}>{inboxPhone()}</PatchedScreen>,
  },
  {
    name: 'inbox-desktop',
    title: '还是原来的对方吗 · 收件箱 · 桌面',
    width: 1440,
    height: 760,
    status: 'proposed',
    route: '/inbox',
    fixtures: inboxFixtures,
    render: () => (
      <PatchedScreen patches={inInbox}>
        <DesktopScreen page={inboxPage} />
      </PatchedScreen>
    ),
  },
];

// ----- The other counts -----

const column = () => (
  <div className="mx-auto flex w-full max-w-3xl flex-col gap-3 p-6">
    {card('open', 'key', 1)}
    {card('open', 'key', 0)}
    {card('kept', 'key', 0)}
    {card('blocked', 'key', 0)}
  </div>
);
const variants: FrameSpec[] = [
  { name: 'variants', title: '还是原来的对方吗 · 1 封信、没有信在等', width: 808, height: 560, status: 'proposed', fixtures: chatFixtures, render: column },
  { name: 'variants-phone', title: '还是原来的对方吗 · 1 封信、没有信在等 · 手机', width: 390, height: 780, status: 'proposed', fixtures: chatFixtures, render: column },
];

const designFrames = frames([...inChat, ...inbox, ...variants]);

export default designFrames;
