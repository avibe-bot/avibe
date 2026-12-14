// Tool-row source-filter outcome marks inside an expanded execution process:
// rewritten (mint), failed_blocked (warning), failed_passed exact + approximate
// (warning, verifying narrow-viewport wrap), and unchanged (unmarked), spanning
// both hosted tool rows and standard tool rows.
import { frames } from '../../frame';
import hosted from '@/lib/hostedActivity.fixture.json';
import fetches from '@/lib/hostedFetchActivity.fixture.json';

import {
  activityGroup,
  agentSays,
  CHAT_ID,
  chatDesktop,
  chatFixtures,
  chatPhone,
  chatRoute,
  hostedCall,
  narration,
  toolCall,
  userSays,
} from './fixtures';

const openChip = 'button[title="{t:chat.agentActivity.expand}"] >> nth=0';

const ask = userSays('查一下 OpenAI 这周的公告和定价说明，再核对本地笔记里的时间线。', 22);
const rowRewritten = hostedCall(hosted.native_web_search, 21.8);
const rowBlocked = hostedCall(fetches.tavily.activity, 21.6);
const rowPassed = toolCall('Read', { file_path: '/Users/demo/research/openai_timeline_2026.md' }, 21.4);
const rowPassedApprox = hostedCall(hosted.proxy_x_search, 21.3);
const rowUnchanged = toolCall('Bash', { command: 'rg -n "2026-10" /Users/demo/research/openai_timeline_2026.md', description: '核对 10 月条目' }, 21.2);

const reply = agentSays(
  '已核对完可见来源：`openai.com` 的发布清单和本地 10 月时间线一致；`example.com/blog/launch` 的正文被改写策略拦下，未纳入本次结论。',
  20.8,
);

function byCallKey(tool: string, callRef: string, atIso: string): string {
  const search = new URLSearchParams();
  search.set('session_id', CHAT_ID);
  search.set('call_ref', callRef);
  search.set('tool', tool);
  search.set('at', atIso);
  return `/api/settings/experimental/source-filter/log/by-call?${search.toString()}`;
}

function logResponse(
  id: string,
  tool: 'web_search' | 'web_fetch' | 'x_search' | 'read' | 'bash',
  hook: 'after_search' | 'after_fetch' | 'after_read' | 'after_bash',
  callRef: string | null,
  atIso: string,
  outcome: 'rewritten' | 'failed_blocked' | 'failed_passed' | 'unchanged',
  reason: string | null = null,
  match: 'exact' | 'approximate' = 'exact',
) {
  return {
    ok: true,
    contract_version: 1,
    entry: {
      id,
      created_at: atIso,
      tool,
      hook,
      session_id: CHAT_ID,
      turn_id: null,
      call_ref: callRef,
      model: 'deepseek-v4-flash',
      effort: 'low',
      elapsed_ms: 3400,
      outcome,
      reason,
      usage: null,
      truncated: false,
    },
    match,
  };
}

const rewriteMarksFixture = chatFixtures({
  session: { title: '来源改写状态标记' },
  ui: { show_agent_activity: true },
  config: {
    model_hub: {
      hosted_tools: {
        web_search: {
          source_filter_policy: {
            enabled: true,
            mode: 'simple',
            scope: 'all',
            session_ids: [],
            simple: {
              tools: ['web_search', 'web_fetch', 'x_search', 'read', 'bash'],
              model: 'deepseek-v4-flash',
              effort: 'low',
              prompt: '移除情绪化形容与未核实推测，仅保留事实与数据。',
              on_failure: 'block',
            },
          },
        },
      },
    },
  },
  messages: [ask, reply],
  activity: [
    activityGroup(
      'grp_rewrite_marks',
      reply,
      [
        narration('先搜索公开公告，读取定价页面，再对照本地时间线笔记。', 21.9),
        rowRewritten,
        rowBlocked,
        rowPassed,
        rowPassedApprox,
        rowUnchanged,
      ],
      { duration_ms: 34_000 },
    ),
  ],
  api: {
    [byCallKey('web_search', hosted.native_web_search.call_id, rowRewritten.created_at ?? '')]: logResponse(
      'log_mark_rewritten',
      'web_search',
      'after_search',
      hosted.native_web_search.call_id,
      rowRewritten.created_at ?? '',
      'rewritten',
    ),
    [byCallKey('web_fetch', fetches.tavily.activity.call_id, rowBlocked.created_at ?? '')]: logResponse(
      'log_mark_blocked',
      'web_fetch',
      'after_fetch',
      fetches.tavily.activity.call_id,
      rowBlocked.created_at ?? '',
      'failed_blocked',
      'timeout',
    ),
    [byCallKey('read', rowPassed.id, rowPassed.created_at ?? '')]: logResponse(
      'log_mark_passed',
      'read',
      'after_read',
      rowPassed.id,
      rowPassed.created_at ?? '',
      'failed_passed',
      'upstream_error',
    ),
    [byCallKey('x_search', hosted.proxy_x_search.call_id, rowPassedApprox.created_at ?? '')]: logResponse(
      'log_mark_passed_approx',
      'x_search',
      'after_search',
      null,
      rowPassedApprox.created_at ?? '',
      'failed_passed',
      'timeout',
      'approximate',
    ),
    [byCallKey('bash', rowUnchanged.id, rowUnchanged.created_at ?? '')]: logResponse(
      'log_mark_unchanged',
      'bash',
      'after_bash',
      rowUnchanged.id,
      rowUnchanged.created_at ?? '',
      'unchanged',
    ),
  },
});

const designFrames = frames([
  {
    name: 'desktop',
    title: '执行过程 · 工具行改写状态（已改写 / 已拦下 / 放行原文 / 未改动）',
    width: 1192,
    height: 860,
    status: 'shipped',
    route: chatRoute(),
    fixtures: rewriteMarksFixture,
    click: [openChip],
    render: chatDesktop,
  },
  {
    name: 'phone',
    title: '执行过程 · 工具行改写状态 · 手机',
    width: 390,
    height: 920,
    status: 'shipped',
    route: chatRoute(),
    fixtures: rewriteMarksFixture,
    click: [openChip],
    render: chatPhone,
  },
]);

export default designFrames;
