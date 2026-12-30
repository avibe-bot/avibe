// A partner's message read aloud on a tap (the owner, 2026-12-30): 「念出来」 last in the bar of its bubble, and with a mouse
// a third small button beside it. On the bubble's corner four dots until the first sound, then moving bars, and a tap on them
// stops it; where it could not be read one line says why, for four seconds. Nothing is ever read by itself.
import { frames } from '../../frame';
import { chatDesktop, chatPhone, chatRoute } from './fixtures';
import { aloudFixtures, TOPIC_ID, type AloudCase } from './readAloudScene';

const LAST = '[data-message-bubble] >> nth=-1';
const READ = '[data-bar-read]';
const PHONE = { width: 390, height: 844, status: 'shipped' as const, route: chatRoute(TOPIC_ID), render: chatPhone, fixtures: aloudFixtures() };
const DESKTOP = { ...PHONE, width: 1280, height: 800, render: chatDesktop };
const pressed = (name: AloudCase, title: string) => ({ ...PHONE, name, title, fixtures: aloudFixtures(name), click: [LAST, READ], wait: 300 });

const designFrames = frames([
  { ...PHONE, name: 'bar', title: '手机 · 点一下气泡，「念出来」在最后', click: [LAST] },
  { ...PHONE, name: 'bar-small', title: '小手机（375）· 放不下时整行只留字', width: 375, height: 812, click: [LAST] },
  pressed('waiting', '手机 · 点了，还没出声：四个点'),
  pressed('speaking', '手机 · 正在念，点一下停'),
  pressed('used-up', '手机 · 这个月念完了'),
  pressed('nothing', '手机 · 这条没有能念的文字'),
  pressed('failed', '手机 · 没念出来'),
  { ...pressed('waiting', '手机 · 以前选过「不允许」'), name: 'not-allowed', fixtures: aloudFixtures('waiting', 'declined') },
  { ...PHONE, name: 'ask', title: '手机 · 从没回答过语音那一问的人第一次点；允许后就念', fixtures: aloudFixtures('waiting', null), click: [LAST, READ], wait: 400 },
  { ...DESKTOP, name: 'desktop', title: '桌面 · 鼠标在旁边找到第三个小按钮', hover: LAST },
  { ...DESKTOP, name: 'desktop-speaking', title: '桌面 · 正在念，旁边的按钮成了「停下」', fixtures: aloudFixtures('speaking'), hover: LAST, click: [LAST, READ], wait: 300 },
]);

export default designFrames;
