// Chat failed turn when a model's only configured provider was set aside on downgrade:
// explains why the model cannot run, offers Open Models and Retry, and never claims no provider is enabled.
import { frames } from '../../frame';
import { ok } from '../models/fixtures';
import { at, chatDesktop, chatFixtures, chatPhone, chatRoute, message, userSays } from './fixtures';

const TURN_ID = 'turn_set_aside_1';

const messages = [
  userSays('帮我看一下刚才那份周报里的数据有没有算错', 2),
  message(
    'agent',
    'notify',
    '模型 minimax-m2 现在用不了：当前版本的 Avibe 用不了供应商 MiniMax 订阅，它可能是在更新的版本里设置的。更新 Avibe 通常就能恢复，也可以先换一个模型。',
    1,
    {
      source: 'agent',
      metadata: {
        event: 'backend_failure',
        backend: 'vibey',
        failure_id: `turn:${TURN_ID}`,
        turn_id: TURN_ID,
        failure_next_step: 'models',
      },
    },
  ),
];

const fixtures = chatFixtures({
  session: { title: '周报数据核对', model: 'minimax-m2' },
  messages,
  api: {
    [`/api/models/turns/${TURN_ID}/provenance`]: ok({
      provenance: {
        contract_version: 23,
        turn_id: TURN_ID,
        ts: at(1),
        agent: 'vibey',
        requested_model_id: 'minimax-m2',
        outcome: 'no_candidate',
        failed_attempts: [],
        served: null,
        canceled_attempt: null,
        terminal_error: null,
        model_supply_state: 'interrupted',
        blockers: [],
      },
    }),
    '/api/models/sources': ok({ sources: [] }),
    '/api/sessions/sesm0b1ux7d2q/browser-handovers': { ok: true, handovers: [] },
  },
});

const designFrames = frames([
  {
    name: 'desktop',
    title: '对话 · 供应商被当前版本搁置导致回合失败（桌面）',
    width: 1080,
    height: 760,
    status: 'shipped',
    route: chatRoute(),
    fixtures,
    render: chatDesktop,
  },
  {
    name: 'phone',
    title: '对话 · 供应商被当前版本搁置导致回合失败（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures,
    render: chatPhone,
  },
]);

export default designFrames;
