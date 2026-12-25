// A message typed into a running Turn whose delivery Avibe could not confirm, drawn by the shipped ChatPage. While
// the Turn still runs it reads as being sent (发送中…), nothing to do. Once the Turn has ended and the
// delivery is still unconfirmed, the message is one row on the queue strip's surface: the person's words, 「未确认送达」,
// and two actions, 再发一次 and 删除. Avibe never sends it again by itself, and the row holds nothing back.
// Both languages: `npm run design:shot -- chat/queue-unconfirmed --lang en`.
import regionUrl from '../../assets/annotation-region.svg';
import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, message, runningTurn, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const before = [
  userSays(tText('帮我把三家文档平台的免费额度整理成表。', 'Put the free-tier limits of the three doc platforms into a table.'), 26),
  agentSays(tText('好的，正在查 CloudDoc、NoteGrid 和 SheetFlow 的公开定价页。', 'On it. Reading the public pricing pages of CloudDoc, NoteGrid and SheetFlow.'), 22),
];
const after = [
  ...before,
  agentSays(tText(
    '整理好了：CloudDoc 免费版每天 1000 次请求，NoteGrid 250 次，SheetFlow 500 次。',
    'Done: CloudDoc free allows 1,000 requests a day, NoteGrid 250, SheetFlow 500.',
  ), 1),
];
const TEXT = tText('顺便把并发限制也加一列。', 'Also add a column for the concurrency limits.');

const steering = message('user', 'queued', TEXT, 2, { state: 'reconciling_steer' });
const unconfirmed = message('user', 'queued', TEXT, 2, { state: 'retired', unconfirmed: true });
const withFile = message('user', 'queued', tText('这是 NoteGrid 现在的定价页，按这个核对一下。', "Here is NoteGrid's pricing page as it is now. Check against it."), 3, {
  state: 'retired',
  unconfirmed: true,
  content: { attachments: [{ url: '/api/media/tok_region', name: 'notegrid-pricing.png', mime: 'image/png', kind: 'image', width: 640, height: 300 }] },
});

const unsent = message('user', 'queued', TEXT, 2, { state: 'retired', unconfirmed: true, unsent: true });

// Keep the frame's --lang active instead of letting settingsConfig override i18n back to zh.
const api = { '/api/media/tok_region': regionUrl, '/api/config': { ...settingsConfig, language: undefined } };
const title = tText('竞品调研', 'Competitor research');
const ended = (queued = [unconfirmed]) => chatFixtures({ session: { title }, messages: after, queued, api });
const running = chatFixtures({ session: { title }, messages: before, queued: [steering], turnState: runningTurn, api });

const DESKTOP = { width: 1192, height: 720 };
const PHONE = { width: 390, height: 844 };
const base = { status: 'shipped' as const, route: chatRoute() };

const designFrames = frames([
  { ...base, ...DESKTOP, name: 'desktop-running', title: '桌面 · 这一轮还在跑：显示「发送中…」，什么都不用做', fixtures: running, render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-ended', title: '桌面 · 这一轮结束了、仍未确认送达：再发一次，或删除', fixtures: ended(), render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-ended-files', title: '桌面 · 带附件：附件在话下面，状态在最后', fixtures: ended([withFile]), render: chatDesktop },
  { ...base, ...PHONE, name: 'phone-running', title: '手机 · 这一轮还在跑：显示「发送中…」，什么都不用做', fixtures: running, render: chatPhone },
  { ...base, ...PHONE, name: 'phone-ended-files', title: '手机 · 带附件：附件在话下面，状态在最后', fixtures: ended([withFile]), render: chatPhone },
  { ...base, ...DESKTOP, name: 'desktop-unsent', title: '桌面 · 确定没有送到：「没有发出」，再发一次，或删除', fixtures: ended([unsent]), render: chatDesktop },
  { ...base, ...PHONE, name: 'phone-unsent', title: '手机 · 确定没有送到：「没有发出」，再发一次，或删除', fixtures: ended([unsent]), render: chatPhone },
  { ...base, ...PHONE, name: 'phone-ended', title: '手机 · 这一轮结束了、仍未确认送达：再发一次，或删除', fixtures: ended(), render: chatPhone },
]);

export default designFrames;
