// Workspace notice when one or several Hub subscription sign-ins expire:
// shows 「通知」 and 「打开「模型」页」, never 「中断了」 or 「重试」.
import { frames } from '../../frame';
import { chatFixtures, chatPhone, message } from './fixtures';

const WORKSPACE = 'ses-workspace-notices';

const messages = [
  message('agent', 'notify', 'Claude Pro 的登录过期了，重新登录后才能用。', 72, {
    source: 'agent',
    read_at: null,
    metadata: {
      event: 'model_auth_expired',
      failure_next_step: 'models',
      failure_source_id: 'src_claude',
    },
  }),
  message('agent', 'notify', 'Codex、Gemini 的登录过期了，重新登录后才能用。', 4, {
    source: 'agent',
    read_at: null,
    metadata: {
      event: 'model_auth_expired',
      failure_next_step: 'models',
    },
  }),
];

const fixtures = chatFixtures({
  session: { id: WORKSPACE, title: '工作区通知', visibility: 'system', project_id: null, scope_id: null },
  messages,
});

const designFrames = frames([
  {
    name: 'phone',
    title: '工作区通知 · 模型订阅登录过期（单条与合并多条）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: `/chat/${WORKSPACE}`,
    fixtures,
    render: chatPhone,
  },
]);

export default designFrames;
