// A browser the agent handed over to the person, drawn by the shipped ChatPage and its BrowserHandovers strip.
// The strip is one row above the composer per open handover, as `GET /api/sessions/<id>/browser-handovers`
// lists it: whether the browser's connection is online or offline, and, independently, whether the agent is
// waiting for the person's reply. Every row offers one action, 收回 (Take back). A browser that went offline
// still reads as a handover, not as something already taken back, and waiting carries no timeout.
// Both languages: `npm run design:shot -- chat/browser-handovers --lang en`.
import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { CHAT_ID, agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tText = (zh: string, en: string) => (isEn ? en : zh);

const messages = [
  userSays(tText('帮我在 NoteGrid 后台把团队席位从 5 个加到 8 个。', 'Raise our NoteGrid team seats from 5 to 8 in the admin console.'), 14),
  agentSays(tText(
    'NoteGrid 要求重新登录并做短信验证。我把浏览器交给你了：登录完成后回我一句，我接着改席位。',
    'NoteGrid wants a fresh sign-in with an SMS code. I handed the browser to you: reply once you are signed in and I will change the seats.',
  ), 9),
];

type Hold = { hold_id: string; online: boolean; waiting_for_user: boolean };
const hold = (online: boolean, waiting: boolean, id = 'hold_01jg4m8c2x'): Hold => ({ hold_id: id, online, waiting_for_user: waiting });

// Keep the frame's --lang active instead of letting settingsConfig override i18n back to zh.
const config = { '/api/config': { ...settingsConfig, language: undefined } };
const handed = (handovers: Hold[]) =>
  chatFixtures({
    session: { title: tText('NoteGrid 席位', 'NoteGrid seats') },
    messages,
    api: { ...config, [`/api/sessions/${CHAT_ID}/browser-handovers`]: { handovers } },
  });

const DESKTOP = { width: 1192, height: 720 };
const PHONE = { width: 390, height: 844 };
const base = { status: 'shipped' as const, route: chatRoute() };

const designFrames = frames([
  { ...base, ...DESKTOP, name: 'desktop-online', title: '桌面 · 浏览器交出、在线：可收回', fixtures: handed([hold(true, false)]), render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-offline', title: '桌面 · 浏览器交出、离线：仍是交出，可收回', fixtures: handed([hold(false, false)]), render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-online-waiting', title: '桌面 · 在线 + 等你回复：等待与在线互不影响', fixtures: handed([hold(true, true)]), render: chatDesktop },
  { ...base, ...DESKTOP, name: 'desktop-offline-waiting', title: '桌面 · 离线 + 等你回复：等待不因离线结束、无超时', fixtures: handed([hold(false, true)]), render: chatDesktop },
  {
    ...base,
    ...DESKTOP,
    name: 'desktop-two',
    title: '桌面 · 两个交出：在线一个、离线等待一个，各自可收回',
    fixtures: handed([hold(true, false, 'hold_01jg4m8c2x'), hold(false, true, 'hold_01jg4q1v7k')]),
    render: chatDesktop,
  },
  { ...base, ...PHONE, name: 'phone-online-waiting', title: '手机 · 在线 + 等你回复', fixtures: handed([hold(true, true)]), render: chatPhone },
  { ...base, ...PHONE, name: 'phone-offline-waiting', title: '手机 · 离线 + 等你回复', fixtures: handed([hold(false, true)]), render: chatPhone },
]);

export default designFrames;
