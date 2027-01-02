// Proposed: the App when the computer does not answer, in two states. Nobody answers: the shipped
// ChatPage inside the App with the App's own card above the field and no second line from the page
// (what he sends then comes back to the field, as the page does today), and the App's screen when
// nothing is kept. The way on is the code on the computer: the scan stands in Retry's place, in the
// card and on the screen, and opens the scanner. Both languages:
// `npm run design:shot -- mobile-app/computer-silent --lang en`.
import { frames } from '../../frame';
import { CodeScanner, KeptPageCard, NothingKeptScreen, type ScanState } from '../../kit/app-computer-silent';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { agentSays, CHAT_ID, chatFixtures, chatPhone, chatRoute, userSays } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { personal } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const NAME = personal.name;
const messages = [
  userSays(tText('帮我把三家文档平台的免费额度整理成表。', 'Put the free-tier limits of the three doc platforms into a table.'), 26),
  agentSays(tText('好的，正在查 CloudDoc、NoteGrid 和 SheetFlow 的公开定价页。', 'On it. Reading the public pricing pages of CloudDoc, NoteGrid and SheetFlow.'), 22),
  agentSays(tText(
    '整理好了：CloudDoc 免费版每天 1000 次请求，NoteGrid 250 次，SheetFlow 500 次。',
    'Done: CloudDoc free allows 1,000 requests a day, NoteGrid 250, SheetFlow 500.',
  ), 9),
];
const TEXT = tText('顺便把并发限制也加一列。', 'Also add a column for the concurrency limits.');

// Keep the frame's --lang active instead of letting settingsConfig override i18n back to zh.
const config = { '/api/config': { ...settingsConfig, language: undefined } };
// The computer does not answer a send.
const silent = { [`POST /api/sessions/${CHAT_ID}/messages`]: new Response('{}', { status: 503, headers: { 'content-type': 'application/json' } }) };
const kept = (api: Record<string, unknown> = {}) => chatFixtures({
  session: { title: tText('竞品调研', 'Competitor research') },
  messages,
  api: { ...config, ...api },
  extra: { nativeShell: IOS_APP_CAPABILITIES, nativeInstanceName: NAME },
});
const conversation = (withScan = false) => () => (
  <>
    {chatPhone()}
    <KeptPageCard instance={NAME} scan={withScan} />
  </>
);

const base = { ...IPHONE_17_PRO, status: 'proposed' as const };
const scan = (name: string, title: string, state: ScanState) => ({
  ...base,
  name,
  title,
  themes: ['dark' as const],
  render: () => <CodeScanner instance={NAME} state={state} />,
});

const designFrames = frames([
  { ...base, name: 'kept', title: 'App · 电脑没有回应 · 留着的对话：输入框上方一张 App 自己的卡片', route: chatRoute(), fixtures: kept(), render: conversation() },
  {
    ...base,
    name: 'kept-unsent',
    title: 'App · 电脑没有回应 · 这时发一句：没有发出，文字回到输入框',
    route: chatRoute(),
    fixtures: kept(silent),
    click: [{ fill: '[contenteditable="true"]', text: TEXT }, 'role=button[name="{t:chat.compose.send}"]'],
    wait: 400,
    render: conversation(),
  },
  { ...base, name: 'empty', title: 'App · 电脑没有回应 · 没有留着的内容：App 自己的页面', render: () => <NothingKeptScreen instance={NAME} /> },
  { ...base, name: 'kept-scan', title: 'App · 要扫电脑上的二维码 · 留着的对话：卡片上「扫码」换下「重试」', route: chatRoute(), fixtures: kept(), render: conversation(true) },
  { ...base, name: 'empty-scan', title: 'App · 要扫电脑上的二维码 · 没有留着的内容：「扫描电脑上的二维码」换下「重试」', render: () => <NothingKeptScreen instance={NAME} scan /> },
  scan('scan', 'App · 扫描电脑上的二维码：相机，一行字，取消', 'scanning'),
  scan('scan-wrong', 'App · 扫描 · 不是这个 Avibe 的二维码：同一行说明，相机继续', 'wrong'),
  scan('scan-expired', 'App · 扫描 · 二维码已过期', 'expired'),
  scan('scan-no-camera', 'App · 扫描 · 没有相机权限：去 iPhone 的设置', 'noCamera'),
]);

export default designFrames;
