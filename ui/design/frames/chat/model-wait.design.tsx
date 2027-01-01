// A model request that waits to be tried again: the line beside the working dots, from five seconds on. The same
// for a Hub source that is retried and for a program's own sign-in that cools (docs/plans/model-hub-retry-experience.md).
import type { ModelRecoveryState } from '@/lib/apiClient/types/sessions';
import { frames } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { agentSays, at, chatFixtures, chatPhone, chatRoute, runningTurn, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);
const inSeconds = (seconds: number) => new Date(DESIGN_NOW + seconds * 1000).toISOString();

const wait = {
  request_id: 'launch',
  phase: 'waiting' as const,
  attempt_count: 1,
  started_at: at(0.1),
  window_end: inSeconds(24),
  source_id: null,
  reason: null,
  next_eligible_at: inSeconds(24),
};

const chat = (model_recovery: ModelRecoveryState[]) => chatFixtures({
  messages: [
    userSays(pick('给新功能想三个名字', 'Three names for the new feature, please'), 9),
    agentSays(pick('「随行」「接力」「回声」。我倾向「接力」：它说的就是换一台设备接着做。', 'Along, Relay, Echo. I lean towards Relay: it says that you go on from another device.'), 8),
    userSays(pick('用「接力」，写一句介绍', 'Relay it is. One sentence to introduce it, please'), 0.1),
  ],
  turnState: { ...runningTurn, native_turn_started: false, model_recovery },
});

const designFrames = frames([
  {
    name: 'phone',
    title: '手机 · 供应商短暂出错，这条消息在等待重试',
    width: 390,
    height: 844,
    status: 'shipped' as const,
    route: chatRoute(),
    fixtures: chat([wait]),
    render: chatPhone,
  },
  {
    name: 'engine-replaced-phone',
    title: '手机 · 坏的引擎正被换掉，这条消息在等新的那个',
    width: 390,
    height: 844,
    status: 'shipped' as const,
    route: chatRoute(),
    fixtures: chat([{ ...wait, reason: 'engine_is_replaced', attempt_count: 0, next_eligible_at: null }]),
    render: chatPhone,
  },
  {
    name: 'engine-does-not-start-phone',
    title: '手机 · 引擎没能启动，会自己再试，这条消息在等它',
    width: 390,
    height: 844,
    status: 'shipped' as const,
    route: chatRoute(),
    fixtures: chat([{ ...wait, reason: 'engine_does_not_start', attempt_count: 0, next_eligible_at: inSeconds(20 * 60) }]),
    render: chatPhone,
  },
]);

export default designFrames;
