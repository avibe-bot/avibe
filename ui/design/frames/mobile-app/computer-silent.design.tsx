// Proposed: the App when the computer does not answer. A: a kept conversation, as the shipped ChatPage
// draws it inside the App, with the App's own card above the field and no second line from the page;
// what he sends then comes back to the field, as the page does today. B: nothing kept: the App's screen
// with one new button, with and without the shipped line under the title. C: the scanner and what a
// scan can end in. Both languages: `npm run design:shot -- mobile-app/computer-silent --lang en`.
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
const conversation = (asBuilt = false) => () => (
  <>
    {chatPhone()}
    <KeptPageCard instance={NAME} asBuilt={asBuilt} />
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
  { ...base, name: 'kept-as-built', title: 'App · 电脑没有回应 · 留着的对话：卡片按 App 今天的固定距离，压到输入框上', route: chatRoute(), fixtures: kept(), render: conversation(true) },
  {
    ...base,
    name: 'kept-unsent',
    title: 'App · 电脑没有回应 · 这时发一句：没有发出，话回到输入框',
    route: chatRoute(),
    fixtures: kept(silent),
    click: [{ fill: '[contenteditable="true"]', text: TEXT }, 'role=button[name="{t:chat.compose.send}"]'],
    wait: 400,
    render: conversation(),
  },
  { ...base, name: 'empty-today', title: 'App · 电脑没有回应 · 没有留着的内容：今天的页面加一个按钮', render: () => <NothingKeptScreen instance={NAME} /> },
  { ...base, name: 'empty-short', title: 'App · 电脑没有回应 · 没有留着的内容：更短的一版，不猜原因', render: () => <NothingKeptScreen instance={NAME} detail={false} /> },
  scan('scan', 'App · 扫描电脑上的二维码：相机，一行字，取消', 'scanning'),
  scan('scan-wrong', 'App · 扫描 · 不是这个 Avibe 的码：同一行说明，相机继续', 'wrong'),
  scan('scan-expired', 'App · 扫描 · 码已失效', 'expired'),
  scan('scan-no-camera', 'App · 扫描 · 没有相机权限：去 iPhone 的设置', 'noCamera'),
]);

export default designFrames;
