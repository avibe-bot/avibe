// The engine was given up: no message is answered before a person presses Retry. The line says it at once, and both
// ways out stand under it: Retry gives the engine one more try and asks again, Models has the same Retry for the engine.
import { frames } from '../../frame';
import { chatFixtures, chatPhone, message } from './fixtures';

const CHAT = 'ses-engine-locked';

const designFrames = frames([
  {
    name: 'phone',
    title: '聊天 · 模型网关没能启动',
    width: 390,
    height: 844,
    status: 'shipped',
    route: `/chat/${CHAT}`,
    fixtures: chatFixtures({
      session: { id: CHAT, title: '周末去哪儿' },
      messages: [
        message('user', 'user', '周六想带孩子去爬山，有没有近一点的地方？', 3),
        message('agent', 'notify', '❌ 模型网关没能启动，这条消息还没有回答。', 2, {
          source: 'agent',
          metadata: { event: 'backend_failure', backend: 'vibey', turn_id: 'turn-1', failure_id: 'turn:turn-1', failure_next_step: 'models' },
        }),
      ],
    }),
    render: chatPhone,
  },
]);

export default designFrames;
