// Consecutive status/failure notices in a chat timeline: runs of two or more
// fold upward above their newest notice behind a single quiet toggle line, while
// a single notice stays untouched.
import { frames } from '../../frame';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, failureApi, message, userSays } from './fixtures';

const modelUnavailable = (turnId: string, minutesAgo: number) =>
  message(
    'agent',
    'notify',
    '本次请求未完成：当前通道暂时无法提供模型，请稍后重试或切换模型。',
    minutesAgo,
    {
      source: 'agent',
      metadata: { event: 'backend_failure', backend: 'vibey', failure_id: `turn:${turnId}`, turn_id: turnId },
    },
  );

const forwardedOnce = (minutesAgo: number) =>
  message(
    'system',
    'notify',
    '这些输入已转交过一次，不再重复自动发送。',
    minutesAgo,
    { source: 'system' },
  );

const context = [
  userSays('把昨天的 SQLite 兼容测试跑一遍，顺便看下最近的迁移脚本有没有漏项。', 42),
  agentSays('我先检查一下 `alembic/versions/` 里的最新迁移和兼容夹具。', 41),
  userSays('顺便把报错日志也整理一下发我。', 20),
];

// The ten-notice burst from the failing-request case: eight model-unavailable
// failures and two duplicate-forward notices in a row, newest retryable.
const tenTurnIds = ['turn_n1', 'turn_n2', 'turn_n3', 'turn_n4', 'turn_n5', 'turn_n6', 'turn_n7', 'turn_n8'];
const tenNotices = [
  ...context,
  modelUnavailable(tenTurnIds[0], 18),
  modelUnavailable(tenTurnIds[1], 16),
  forwardedOnce(15),
  modelUnavailable(tenTurnIds[2], 14),
  modelUnavailable(tenTurnIds[3], 12),
  modelUnavailable(tenTurnIds[4], 10),
  forwardedOnce(9),
  modelUnavailable(tenTurnIds[5], 7),
  modelUnavailable(tenTurnIds[6], 5),
  modelUnavailable(tenTurnIds[7], 2),
];

const tenApi = Object.assign({}, ...tenTurnIds.map(failureApi));

const pairNotices = [
  ...context,
  forwardedOnce(6),
  modelUnavailable('turn_p2', 2),
];

const singleNotice = [
  ...context,
  modelUnavailable('turn_s1', 2),
];

const openFold = ['button[data-notice-fold]'];

const designFrames = frames([
  {
    name: 'folded',
    title: '连续通知 · 10 条通知默认折叠（留最新一条，上方「更早的 9 条通知」）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: tenNotices, api: tenApi }),
    render: chatDesktop,
  },
  {
    name: 'opened',
    title: '连续通知 · 10 条通知向上展开',
    width: 1192,
    height: 1500,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: tenNotices, api: tenApi }),
    click: openFold,
    render: chatDesktop,
  },
  {
    name: 'pair',
    title: '连续通知 · 2 条通知折叠（「更早的 1 条通知」）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: pairNotices, api: failureApi('turn_p2') }),
    render: chatDesktop,
  },
  {
    name: 'single',
    title: '连续通知 · 单条通知保持不变',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: singleNotice, api: failureApi('turn_s1') }),
    render: chatDesktop,
  },
  {
    name: 'phone-folded',
    title: '连续通知 · 10 条通知默认折叠 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: tenNotices, api: tenApi }),
    render: chatPhone,
  },
  {
    name: 'phone-opened',
    title: '连续通知 · 10 条通知向上展开 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: tenNotices, api: tenApi }),
    click: openFold,
    render: chatPhone,
  },
  {
    name: 'phone-pair',
    title: '连续通知 · 2 条通知折叠 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: pairNotices, api: failureApi('turn_p2') }),
    render: chatPhone,
  },
  {
    name: 'phone-single',
    title: '连续通知 · 单条通知保持不变 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: '排查模型通道报错' }, messages: singleNotice, api: failureApi('turn_s1') }),
    render: chatPhone,
  },
]);

export default designFrames;
