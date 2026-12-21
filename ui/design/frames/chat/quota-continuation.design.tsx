// A Model Hub quota cut ends the Turn, not the work (docs/plans/quota-auto-continue.md, Q4). The notice that
// ends the cut Turn is the server's own text and says the Session continues by itself once the quota is back,
// with the expected time when the provider gave a trusted one. While that continuation is pending
// (`content.quota_continuation.state: pending`) the notice offers 「不用继续」 in Retry's place. Once it is
// canceled the server sends the ordinary notice again, with Retry.
import { frames } from '../../frame';
import { agentSays, at, chatDesktop, chatFixtures, chatPhone, chatRoute, failureApi, message, userSays } from './fixtures';

const TURN = 'turn_quota';
const continuation = {
  id: '~quota_del_design', state: 'pending', cut_turn_id: TURN, source: 'Claude',
  since: at(6), reset_at: '2026-11-01T12:00:00.000Z',
};
// Without a trusted reset time the server sends no `reset_at` at all.
const { reset_at: _resetAt, ...untimed } = continuation;

const ending = (text: string, content: Record<string, unknown>) =>
  message('agent', 'notify', text, 6, {
    source: 'agent',
    metadata: { event: 'backend_failure', backend: 'claude', failure_id: `turn:${TURN}`, turn_id: TURN },
    // The server sets the row's text and `content.text` to the same line.
    content: { text, ...content },
  });

const conversation = (notice: ReturnType<typeof ending>) => [
  userSays('把 3.2.12 的发版说明按模块整理一下，Desktop 和 iOS 分开写。', 12),
  agentSays('好，先读一遍这次合并的 PR 列表，再按模块分组。', 11),
  notice,
];

const chat = (notice: ReturnType<typeof ending>) => chatFixtures({
  session: { title: '3.2.12 发版说明', agent_name: 'claude', agent_backend: 'claude', agent_variant: 'claude', model: 'claude-opus-5-5' },
  messages: conversation(notice),
  api: failureApi(TURN),
});

const withTime = chat(ending('Claude 额度已用完，预计 11 月 1 日 20:00 恢复，届时自动继续。', { quota_continuation: continuation }));
const withoutTime = chat(ending('Claude 额度已用完，恢复后自动继续。', { quota_continuation: untimed }));
const canceled = chat(ending('Claude 额度已用完，预计 11 月 1 日 20:00 恢复。', {}));

const designFrames = frames([
  {
    name: 'pending',
    title: '额度用完 · 会话会自动继续：通知下方只有「不用继续」',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: withTime,
    render: chatDesktop,
  },
  {
    name: 'pending-no-time',
    title: '额度用完 · 没有可信的恢复时间',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: withoutTime,
    render: chatDesktop,
  },
  {
    name: 'canceled',
    title: '点「不用继续」之后：服务端恢复原来的通知，重新提供「重试」',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: canceled,
    render: chatDesktop,
  },
  {
    name: 'phone-pending',
    title: '额度用完 · 会话会自动继续 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: withTime,
    render: chatPhone,
  },
]);

export default designFrames;
