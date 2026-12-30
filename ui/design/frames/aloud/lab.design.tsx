// SCRATCH (the read-aloud lab), never merged. A partner's message read aloud on a tap: 「念出来」 in the bar a tap
// on its bubble brings, a third small button beside the bubble with a mouse, and on the bubble's corner the sign
// that it is about to speak, then that it speaks. The page is the shipped chat with the main partner; the chat
// is made up, and its three answers are the very sentences the recorded samples say, so that each is read as
// itself. What a server would do is done by the page.
// The page that holds this one may hand in, by its address: `sounds` (where the samples lie; without it nothing
// sounds and a message "is read" for a minute, for the pictures), `aloud=used` (this month's voice is used up),
// `aloud=net` (it does not come through), `aloud=off` (speech is not set up), `wait=<ms>` (how long the first
// sound takes; 1200 without it).
import { Navigate, Route, Routes, useParams } from 'react-router-dom';

import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { setAloudEngine, type AloudEngine } from '@/lib/readAloud';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { botConversationApi, demoBots, demoProjects, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { idleTurn, message } from '../chat/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

// ----- What the page around says -----

const asked = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search);
// A picture says its case by its own name, since nothing can be added to a picture's address.
const FRAME = asked.get('frame') ?? '';
const SOUNDS = asked.get('sounds');
const named = (suffix: string) => FRAME.endsWith(`-${suffix}`);
const CASE = asked.get('aloud') ?? (['used', 'net', 'off', 'waiting'].find(named) ?? null);
const FIRST_SOUND_MS = Number(asked.get('wait')) || 1200;

// ----- The chat -----

const partner = demoBots[0];
const CHAT_ID = partner.session_id;
const CHAT = `/chat/${CHAT_ID}`;
const here = { session_id: CHAT_ID, scope_id: null };
const his = (id: string, text: string, minutesAgo: number) => message('user', 'user', text, minutesAgo, { id, ...here });
const its = (id: string, text: string, minutesAgo: number, more: object = {}) =>
  message('agent', 'result', text, minutesAgo, { id, ...here, metadata: { author_backend: 'vibey' }, ...more });

/** Which recorded sentence each answer is. */
const SAMPLE: Record<string, string> = { m_schedule: '01_schedule', m_release: '03_release', m_weather: '02_weather' };
const VOICE = 'longanlingxin';
const MESSAGES = [
  his('u_schedule', '今天还剩什么事？', 190),
  its('m_schedule', '今天还剩两件：下午三点和周航开会，晚上八点前把合同发给小林。', 189),
  his('u_release', '新版本装上了吗', 64),
  its('m_release', '版本 3.2.15 已经装好了，用了 47 秒，一切正常。', 63, { reactions: [{ emoji: '👍', by: 'user', mine: true }] }),
  his('u_weather', '明天去上海，要带伞吗', 3),
  its('m_weather', '查好了，明天上海有小雨，十二到十七度，出门带把伞。', 2),
];

const fixtures: WorkbenchFixtures = workbenchFixtures(
  {
    ...agentsApi,
    ...botConversationApi(partner, demoBots, MESSAGES),
    '/api/config': { ...settingsConfig, language: undefined },
    [`/api/sessions/${CHAT_ID}/turn-state`]: idleTurn,
    [`/api/sessions/${CHAT_ID}/browser-handovers`]: { handovers: [] },
  },
  {
    bots: demoBots,
    botStatus: {},
    projects: demoProjects,
    inboxSessions: [],
    unreadBySession: {},
    todos: { todos: [], struckToday: [], todosStatus: 'loaded', todosLoadedOnce: true, keeps: [], keepsStatus: 'loaded', keepsLoadedOnce: true },
  },
);

// ----- The sound -----

// One element for every sentence: the tap that asks opens it, so that it may sound a moment later (a phone
// refuses a sound that no tap began).
let player: HTMLAudioElement | null = null;
// A phone that refused the later start once: from then on a sentence starts in the tap itself, so that a second
// tap does read it.
let inTheTap = false;
const engine: AloudEngine = {
  available: CASE !== 'off',
  begin(which, tell) {
    let over = false;
    const timers: number[] = [];
    const later = (what: () => void, ms: number) => {
      timers.push(window.setTimeout(() => {
        if (!over) what();
      }, ms));
    };
    const cut = () => {
      over = true;
      timers.forEach((each) => window.clearTimeout(each));
      if (!player) return;
      player.onplaying = null;
      player.onended = null;
      player.onerror = null;
      player.pause();
    };
    // In a picture nothing takes time: it shows the state its name says.
    if (CASE === 'used') later(() => tell.cannot('usedUp'), SOUNDS ? 600 : 0);
    else if (CASE === 'net') later(() => tell.cannot('failed'), SOUNDS ? FIRST_SOUND_MS + 1400 : 0);
    else if (CASE === 'waiting') return cut;
    else if (!SOUNDS) {
      later(tell.sound, FRAME.includes('try') ? FIRST_SOUND_MS : 0);
      later(tell.end, 60_000);
    } else {
      const sound = player ?? new Audio();
      player = sound;
      let broken = false;
      sound.onplaying = null;
      sound.onended = null;
      sound.onerror = () => {
        broken = true;
      };
      sound.src = `${SOUNDS}${VOICE}_${SAMPLE[which.id] ?? 'none'}.mp3`;
      sound.load();
      const start = () => {
        if (broken) {
          tell.cannot('failed');
          return;
        }
        const failed = (error?: unknown) => {
          if (error instanceof DOMException && error.name === 'NotAllowedError') inTheTap = true;
          if (!over) tell.cannot('failed');
        };
        sound.onerror = () => failed();
        sound.onplaying = () => {
          if (!over) tell.sound();
        };
        sound.onended = () => {
          if (!over) tell.end();
        };
        void sound.play().catch(failed);
      };
      if (inTheTap) start();
      else {
        void sound.play().catch(() => undefined);
        sound.pause();
        // A real voice needs a second or two for its first sound; the recorded one waits as long.
        later(start, FIRST_SOUND_MS);
      }
    }
    return cut;
  },
};
setAloudEngine(engine);

// ----- The page -----

/** The one chat there is. A door that leads elsewhere (the list, another partner) leads back here: the chat has
 *  been left on the way, so what was being read has stopped. */
function Chat() {
  const { sessionId } = useParams();
  return sessionId === CHAT_ID ? <ChatPage /> : <Navigate to={CHAT} replace />;
}
const pages = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/chat/:sessionId" element={<Chat />} />
      <Route path="*" element={<Navigate to={CHAT} replace />} />
    </Route>
  </Routes>
);

// ----- The frames -----

const SMALL = { width: 375, height: 812 };
const PHONE = { width: 390, height: 844 };
const DESK = { width: 1280, height: 800 };
const bubble = (id: string) => `[data-message-id="${id}"] [data-message-bubble]`;
const WEATHER = bubble('m_weather');
const READ = '[data-bar-read]';

const shot = (name: string, title: string, size: { width: number; height: number }, click: FrameStep[] = []): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: CHAT,
  fixtures,
  click: click.length ? click : undefined,
  wait: click.length ? 400 : undefined,
  render: pages,
});

const designFrames = frames([
  // To hold: the product's chat. A tap on an answer, then 「念出来」.
  shot('try', '拿在手里 · 手机', PHONE),
  shot('try-small', '拿在手里 · 手机 375 宽', SMALL),
  shot('try-desk', '拿在手里 · 电脑', DESK),
  // The pictures, each reached by the taps a person makes.
  shot('bar-small', '375 宽 · 点一下伙伴的气泡：一行五个，「念出来」在最后', SMALL, [WEATHER]),
  shot('bar', '390 宽 · 同一条：前四个的间距和今天一样', PHONE, [WEATHER]),
  shot('bar-tight', '375 宽 · 英文：一行放不下，整行去掉小图标，字都留着（中文放得下，不变）', SMALL, [WEATHER]),
  shot('bar-own', '375 宽 · 他自己的话：没有「念出来」', SMALL, ['[data-message-id="u_weather"] [data-own-bubble]']),
  shot('tap-waiting', '点了「念出来」，还没出声：气泡角上四个小点', SMALL, [WEATHER, READ]),
  shot('speaking', '出声了：四根薄荷色的条在动；点它就停', SMALL, [WEATHER, READ]),
  shot('bar-speaking', '正在念的那条再点一下：最后一个成了「停下」', SMALL, [WEATHER, READ, WEATHER]),
  shot('speaking-emoji', '这条上已经有表情：同一枚小牌，条在表情后面', SMALL, [bubble('m_release'), READ]),
  shot('case-used', '这个月的语音用完了：角上一行字，自己消失', SMALL, [WEATHER, READ]),
  shot('case-net', '没念出来（网断了）：同一个地方一行字，自己消失', SMALL, [WEATHER, READ]),
  shot('case-off', '还没接语音：这一行里没有「念出来」，和今天一样', SMALL, [WEATHER]),
  shot('desk-beside', '电脑 · 鼠标停在伙伴的气泡上：旁边第三个小按钮', DESK, [{ hover: WEATHER }]),
  shot('desk-speaking', '电脑 · 点了它：角上的条在动，旁边那个成了停', DESK, [{ hover: WEATHER }, '[data-beside-read]', { hover: WEATHER }]),
]);

export default designFrames;
