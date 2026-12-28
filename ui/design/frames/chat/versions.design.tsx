// The earlier versions of a message its partner rewrote, behind the mark 改过 under the bubble (chat/changed).
// One version at a time, opened on the newest, where the change is: what was taken out is struck, what came
// in stands on mint, in the message itself; a version that is almost all new stands plain and says 重写.
// ‹ ›, a swipe and the track go through time; a version that arrives meanwhile turns the way forward mint.
// The owner's yes: 2026-12-26. Every sentence is made up.
import { frames, type FrameSpec } from '../../frame';
import { demoBots, demoProjects } from '../../shell/fixtures';
import { agentsApi } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, at, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const partner = demoBots[2];
const TOPIC_ID = 'topk7m2x9qf5d';

const STEPS = [
  ['列出这一版改了什么', 'List what changed'], ['提纲', 'Outline'], ['话题那段', 'The part on topics'], ['余额那段', 'The part on balances'],
  ['配图，浅色深色各一张', 'Pictures, light and dark'], ['英文版', 'English version'], ['核对链接和版本号', 'Check links and versions'],
] as const;
const progress = (done: number) =>
  `${pick('更新说明，我按这个顺序做：', 'Release notes, in this order:')}\n\n${STEPS.map(([zh, en], n) => `- [${n < done ? 'x' : ' '}] ${pick(zh, en)}`).join('\n')}`;

function sheet(name: string, title: string, texts: string[], over: Partial<FrameSpec> = {}, contents: Record<string, unknown>[] = []): FrameSpec {
  const versions = texts.map((text, n) => ({ revision: n + 1, at: at(20 - n), text, content: contents[n] ?? {} }));
  const newest = versions[versions.length - 1];
  const message = agentSays(newest.text, 24, {
    metadata: { author_backend: 'vibey' }, revision: versions.length, revised_at: newest.at, read_at: newest.at, seen_revision: versions.length, content: newest.content,
  });
  return {
    name, title, width: 390, height: 844, status: 'shipped', route: chatRoute(TOPIC_ID), render: chatPhone,
    fixtures: {
      ...chatFixtures({
        session: {
          id: TOPIC_ID, title: pick('更新说明', 'Release notes'), visibility: 'topic', partner: partner.handle, project_id: null, agent_name: null, agent_backend: null, model: null,
        },
        messages: [userSays(pick('更新说明写到哪了？', 'How far are the release notes?'), 30), message],
        api: {
          ...agentsApi,
          '/api/config': { ...settingsConfig, language: undefined },
          [`/api/sessions/${TOPIC_ID}/browser-handovers`]: { handovers: [] },
          [`/api/sessions/${TOPIC_ID}/messages/${message.id}/versions`]: { message_id: message.id, total: versions.length, versions },
        },
        extra: { projects: demoProjects, bots: demoBots, botStatus: {}, topicList: true },
      }),
      reviseLatest: true,
    },
    click: ['[data-message-rewritten]'],
    ...over,
  };
}

const SHORT = [
  pick('好，最后一版放在这里，周一发之前我再对一遍。', 'Good. The last version is here; I will check it before Monday.'),
  pick('好，最后一版放在这里，周一上午发之前我再对一遍。', 'Good. The last version is here; I will check it once more before Monday.'),
];

const designFrames = frames([
  sheet('phone', '手机 · 打开就是最新一版，改动标在原文里', SHORT),
  sheet('list', '手机 · 清单改了七次：只有新勾的那个框是薄荷色', Array.from({ length: 7 }, (_, n) => progress(n + 1))),
  sheet('anew', '手机 · 几乎全改了：不标，只说「重写」', [
    pick('标题我想再改改。', 'I want to rework the title.'),
    pick('「不需要重新登录」放在最前面，单独一行。老用户最怕的是这个。', '"No need to sign in again" goes first, on a line of its own: it is what people worry about most.'),
  ]),
  sheet('buttons', '手机 · 那一版带的按钮：只是记录，按不了', SHORT, {}, [
    { quick_replies: [pick('发', 'Send it')] },
    { quick_replies: [pick('发', 'Send it'), pick('再等等', 'Wait a little')] },
  ]),
  sheet('desktop', '桌面 · 同一个，是对话框', Array.from({ length: 5 }, (_, n) => progress(n + 1)), { width: 1280, height: 800, render: chatDesktop }),
]);

export default designFrames;
