// What the frames of a message read aloud (`read-aloud.design.tsx`) stand on: a short chat with the main partner and what
// the instance answers when a piece is asked for. Every sentence is made up.
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { UNANSWERED } from '../../shell/network';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatFixtures, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
export const pick = (zh: string, en: string) => (isEn ? en : zh);
export const TOPIC_ID = 'topk7m2x9qf6a';
const partner = demoBots[0];
const says = { metadata: { author_backend: 'vibey' } };

const messages = [
  userSays(pick('今天还剩什么事？', 'What is left for today?'), 190, { id: 'u1' }),
  agentSays(pick('今天还剩两件：下午三点和周航开会，晚上八点前把合同发给小林。', 'Two things are left: the meeting with Zhou Hang at three, and the contract, which goes to Lin before eight.'), 189, { id: 'a1', ...says }),
  userSays(pick('明天去上海，要带伞吗', 'Off to Shanghai tomorrow. Do I need an umbrella?'), 3, { id: 'u2' }),
  agentSays(pick('查好了，明天上海有小雨，十二到十七度，出门带把伞。', 'Yes: light rain in Shanghai tomorrow, twelve to seventeen degrees. Take one with you.'), 2, { id: 'a2', ...says, reactions: [{ emoji: '👍', by: 'user', mine: true }] }),
];

/** A minute of nothing, frame by frame, as the MP3 a piece is: still being read when the picture is taken. Opened in a real
 *  browser, the bars move only if its player takes MP3. */
function minute(): Response {
  const frame = atob('//MUxAsAAANIAAAAAFVVVVVVVVVVVVVV');
  return new Response(Uint8Array.from(frame.repeat(2500), (byte) => byte.charCodeAt(0)), { headers: { 'content-type': 'audio/mpeg', 'X-Aloud-Pieces': '1' } });
}
const refused = (status: number, code: string, more = {}) =>
  new Response(JSON.stringify({ code, ...more }), { status, headers: { 'content-type': 'application/json' } });
const ANSWERS = {
  waiting: () => UNANSWERED,
  speaking: minute,
  'used-up': () => refused(429, 'voice_used_up', { again_on: '2027-01-01' }),
  nothing: () => refused(422, 'nothing_to_read'),
  failed: () => refused(502, 'voice_failed'),
};
export type AloudCase = keyof typeof ANSWERS;

export const aloudFixtures = (answer: AloudCase = 'waiting', consent: 'granted' | null = 'granted'): WorkbenchFixtures => chatFixtures({
  session: {
    id: TOPIC_ID, title: pick('这一天', 'The day'), visibility: 'topic', partner: partner.handle,
    project_id: null, agent_name: null, agent_backend: null, model: null,
  },
  messages,
  api: {
    ...agentsApi,
    '/api/config': { ...settingsConfig, language: undefined },
    '/api/asr/status': { available: true, max_file_bytes: null, consent, read_aloud: true },
    [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] },
    [`POST /api/sessions/${TOPIC_ID}/messages/a2/aloud`]: ANSWERS[answer](),
  },
  extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
});
