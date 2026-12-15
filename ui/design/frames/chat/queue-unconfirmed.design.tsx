// Approved by the owner 2026-12-15 (「这个图可以」, words his): a message sent into a running Turn whose
// delivery Avibe could not confirm. While the Turn runs it reads as being sent (发送中…), nothing to do;
// once the Turn has ended, 「未确认送达」 with 再发一次 (a new message) and remove. Avibe never resends it.
// The chat is the shipped page; the row (kit/queue-unconfirmed.tsx) is drawn in the queue's place.
import { frames, type FrameSpec } from '../../frame';
import { AboveComposer, UnconfirmedRow, type UnconfirmedMoment } from '../../kit/queue-unconfirmed';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, message, runningTurn, userSays } from './fixtures';

const before = [
  userSays('帮我把三家文档平台的免费额度整理成表。', 26),
  agentSays('好的，正在查 CloudDoc、NoteGrid 和 SheetFlow 的公开定价页。', 22),
];
const after = [
  ...before,
  agentSays('整理好了：CloudDoc 免费版每天 1000 次请求，NoteGrid 250 次，SheetFlow 500 次。', 1),
];
const TEXT = '顺便把并发限制也加一列。';
const TEXT_EN = 'Also add a column for the concurrency limits.';
const unconfirmed = message('user', 'queued', TEXT, 2, { state: 'reconciling_steer' });

const fixtures = (moment: UnconfirmedMoment) =>
  chatFixtures({ session: { title: '竞品调研' }, messages: moment === 'running' ? before : after, turnState: moment === 'running' ? runningTurn : undefined });

const DESKTOP = { width: 1192, height: 720 };
const PHONE = { width: 390, height: 844 };

const desktop = (moment: UnconfirmedMoment, lang: 'zh' | 'en' = 'zh') => () => (
  <div className="relative h-[720px]">
    {chatDesktop()}
    <AboveComposer above={608} inset={56}>
      <UnconfirmedRow text={lang === 'zh' ? TEXT : TEXT_EN} moment={moment} lang={lang} />
    </AboveComposer>
  </div>
);
const phone = (moment: UnconfirmedMoment, lang: 'zh' | 'en' = 'zh') => () => (
  <div className="relative h-[844px]">
    {chatPhone()}
    <AboveComposer above={733} inset={16}>
      <UnconfirmedRow text={lang === 'zh' ? TEXT : TEXT_EN} moment={moment} lang={lang} phone />
    </AboveComposer>
  </div>
);

const base = { status: 'approved' as const, route: chatRoute() };

const designFrames: FrameSpec[] = frames([
  { ...base, ...DESKTOP, name: 'today-desktop', title: '今天 · 桌面（对照）', themes: ['light'], fixtures: chatFixtures({ session: { title: '竞品调研' }, messages: before, queued: [unconfirmed], turnState: runningTurn }), render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-running', title: '桌面 · 这一轮还在跑：显示「发送中…」，什么都不用做', fixtures: fixtures('running'), render: desktop('running') },
  { ...base, ...DESKTOP, name: 'desktop-ended', title: '桌面 · 这一轮结束了：「未确认送达」，再发一次或删除', fixtures: fixtures('ended'), render: desktop('ended') },
  { ...base, ...DESKTOP, name: 'desktop-running-en', title: 'Desktop · the Turn still runs (English)', themes: ['light'], fixtures: fixtures('running'), render: desktop('running', 'en') },
  { ...base, ...DESKTOP, name: 'desktop-ended-en', title: 'Desktop · the Turn has ended (English)', themes: ['light'], fixtures: fixtures('ended'), render: desktop('ended', 'en') },
  { ...base, ...PHONE, name: 'phone-running', title: '手机 · 这一轮还在跑：显示「发送中…」', fixtures: fixtures('running'), render: phone('running') },
  { ...base, ...PHONE, name: 'phone-ended', title: '手机 · 这一轮结束了：「未确认送达」，再发一次或删除', fixtures: fixtures('ended'), render: phone('ended') },
  { ...base, ...PHONE, name: 'phone-ended-en', title: 'Phone · the Turn has ended (English)', themes: ['light'], fixtures: fixtures('ended'), render: phone('ended', 'en') },
]);

export default designFrames;
