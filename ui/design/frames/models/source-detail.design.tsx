// A provider's detail: the shipped SourceDetailPanel, opened from a row of 模型供应商, and its
// 测试 dialog.
import { SettingsModelsPage } from '@/components/settings/models/SettingsModelsPage';
import { SourceDetailPanel } from '@/components/settings/models/SourceDetailPanel';
import { SourceTestDialog } from '@/components/settings/models/SourceTestDialog';
import type { TrackSourceMutation } from '@/components/settings/models/mutationSettlement';
import { readyRegion } from '@/components/settings/models/regionRead';
import { builtinSearchSource, webSearchTool } from '@/components/settings/models/searchServices';
import type { ResponsesContinuationState, Source, SourceProbeResult } from '@/components/settings/models/types';

import { frames } from '../../frame';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { baseApi, chatgptPro, claudeMax, demoAgents, hostedTools, hubApi, ok, relayClaude, relayGpt, tavily, usageApi } from './fixtures';

const pending: TrackSourceMutation = () => new Promise(() => {});
const modelsPage = settingsPage('models', <SettingsModelsPage />);
const relayClaudeRoute = `/settings/models?source=${relayClaude.id}`;
const relayGptRoute = `/settings/models?source=${relayGpt.id}`;
const probeHubFixtures = (probe: SourceProbeResult) => settingsFixtures({
  ...hubApi({ agents: demoAgents }),
  [`POST /api/models/sources/${relayClaude.id}/probe`]: ok({ probe }),
});
const probeResponsesFixtures = (probe: SourceProbeResult) => settingsFixtures({
  ...hubApi({ agents: demoAgents }),
  [`POST /api/models/sources/${relayGpt.id}/probe`]: ok({ probe }),
});
const probeRunClicks = [
  'role=button[name="{t:settings.models.sourceTest.open}"]',
  'role=button[name="{t:settings.models.sourceTest.run}"]',
];
const probeResponsesBody = JSON.stringify({
  id: 'resp_019a2f',
  object: 'response',
  status: 'completed',
  model: 'gpt-5.6-luna',
  output_text: 'Pong!',
  usage: { input_tokens: 14, output_tokens: 3 },
}, null, 2);
const probeResponses = (responses_continuation: ResponsesContinuationState): SourceProbeResult => ({
  source_id: relayGpt.id,
  model_id: 'gpt-5.6-luna',
  protocol: 'openai_responses',
  reachable: true,
  latency_ms: 340,
  error: null,
  responses_continuation,
  provider_response: {
    reached: true,
    http_status: 200,
    stage: 'success',
    error_type: null,
    error_message: null,
    reply_excerpt: 'Pong!',
    local_error: null,
    elapsed_ms: 340,
    body: probeResponsesBody,
    body_format: 'json',
    truncated: false,
  },
});
const probePassedBody = JSON.stringify({
  id: 'msg_019a2f',
  type: 'message',
  role: 'assistant',
  model: 'claude-sonnet-5',
  content: [{ type: 'text', text: 'Pong!' }],
  stop_reason: 'end_turn',
  usage: { input_tokens: 12, output_tokens: 3 },
}, null, 2);
const probeFailedBody = JSON.stringify({
  error: {
    type: 'forbidden',
    message: 'Request not allowed',
  },
}, null, 2);
const probePassed: SourceProbeResult = {
  source_id: relayClaude.id,
  model_id: 'claude-sonnet-5',
  protocol: 'anthropic',
  reachable: true,
  latency_ms: 340,
  error: null,
  provider_response: {
    reached: true,
    http_status: 200,
    stage: 'success',
    error_type: null,
    error_message: null,
    reply_excerpt: 'Pong!',
    local_error: null,
    elapsed_ms: 340,
    body: probePassedBody,
    body_format: 'json',
    truncated: false,
  },
};
const probeFailedProvider: SourceProbeResult = {
  source_id: relayClaude.id,
  model_id: 'claude-sonnet-5',
  protocol: 'anthropic',
  reachable: false,
  latency_ms: 225,
  error: 'models.probe.request_refused',
  provider_response: {
    reached: true,
    http_status: 403,
    stage: 'provider',
    error_type: 'forbidden',
    error_message: 'Request not allowed',
    reply_excerpt: null,
    local_error: null,
    elapsed_ms: 225,
    body: probeFailedBody,
    body_format: 'json',
    truncated: false,
  },
};
const probeUnreached: SourceProbeResult = {
  source_id: relayClaude.id,
  model_id: 'claude-sonnet-5',
  protocol: 'anthropic',
  reachable: false,
  latency_ms: 6,
  error: 'models.source.backoff.connection_failed',
  provider_response: {
    reached: false,
    http_status: null,
    stage: 'network',
    error_type: null,
    error_message: null,
    reply_excerpt: null,
    local_error: 'Connection refused',
    elapsed_ms: 6,
    body: null,
    body_format: null,
    truncated: false,
  },
};
const tools = readyRegion(hostedTools());
const revokedTools = readyRegion(hostedTools({ tavilyRevoked: true }));
const electedTools = hostedTools({ parallelElected: true });
// The opt-in built-in has no Source row: the page resolves it from the read, as these frames do.
const parallelOff = builtinSearchSource('src_parallelkeyless', webSearchTool(hostedTools()))!;
const parallelOn = builtinSearchSource('src_parallelkeyless', webSearchTool(electedTools))!;
const gatewayBackends = new Set(['claude', 'codex', 'opencode', 'vibey'] as const);
const noPending = new Set<never>();

/**
 * The shipped panel at the size the Models page's provider dialog gives it (720 × 624; a tall
 * sheet on a phone). The dialog itself is inline in SettingsModelsPage and opens from page
 * state, so these frames draw the panel without it.
 */
const detail = (source: Source, serviceView = false, hosted = tools) => () => (
  <div className="flex h-full flex-col">
    <SourceDetailPanel
      source={source}
      serviceView={serviceView}
      hostedTools={hosted}
      hostedPending={noPending}
      onRetryHostedTools={() => {}}
      onClearHostedRefusal={() => {}}
      onSaveSearch={() => {}}
      onSaveFetch={() => {}}
      onRetryService={() => {}}
      onRetryFetch={() => {}}
      onManageSource={() => {}}
      onOpenUsage={() => {}}
      activeBackends={gatewayBackends}
      trackMutation={pending}
      onReauth={() => {}}
      onMutationCommitted={async () => {}}
    />
  </div>
);

const tavilyRevoked: Source = { ...tavily, state: { status: 'needs_action', retry_at: null, detail_key: 'models.source.needs_action.credential_revoked' } };
const relayUnreadable: Source = { ...relayGpt, state: { status: 'needs_action', retry_at: null, detail_key: 'models.source.needs_action.credential_unreadable' } };
const chatgptExpired: Source = { ...chatgptPro, state: { status: 'needs_action', retry_at: null, detail_key: 'models.source.needs_action.oauth_expired' } };

const designFrames = frames([
  {
    name: 'api-key',
    title: '供应商详情 · API Key（ai-relay-gpt）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(relayGpt),
  },
  {
    name: 'capabilities',
    title: '供应商详情 · 模型能力标签（ai-relay-claude）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(relayClaude),
  },
  {
    name: 'subscription',
    title: '供应商详情 · 本机订阅（Claude Max）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(claudeMax),
  },
  {
    name: 'hub-subscription',
    title: '供应商详情 · 模型网关订阅（ChatGPT Pro）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(chatgptPro),
  },
  {
    name: 'hub-subscription-phone',
    title: '供应商详情 · 模型网关订阅 · 手机（ChatGPT Pro）',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(chatgptPro),
  },
  {
    name: 'hub-subscription-reauth-confirm',
    title: '供应商详情 · 模型网关订阅重新登录确认（ChatGPT Pro）',
    width: 1000,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    click: ['role=button[name="{t:settings.models.repair.reauth}"]'],
    render: detail(chatgptPro),
  },
  {
    name: 'hub-subscription-reauth-confirm-phone',
    title: '供应商详情 · 模型网关订阅重新登录确认 · 手机（ChatGPT Pro）',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: { api: baseApi },
    click: ['role=button[name="{t:settings.models.repair.reauth}"]'],
    render: detail(chatgptPro),
  },
  {
    name: 'needs-action',
    title: '供应商详情 · 需要重新登录（ChatGPT Pro）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(chatgptExpired),
  },
  {
    name: 'credential-unreadable',
    title: '供应商详情 · 凭据读不出来（ai-relay-gpt）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(relayUnreadable),
  },
  {
    name: 'search-service',
    title: '供应商详情 · 搜索服务（Tavily）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: { ...baseApi, ...usageApi() } },
    render: detail(tavily, true),
  },
  {
    name: 'search-service-revoked',
    title: '供应商详情 · 搜索服务密钥无效（Tavily）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: { ...baseApi, ...usageApi() } },
    render: detail(tavilyRevoked, true, revokedTools),
  },
  {
    name: 'search-service-keyless-off',
    title: '供应商详情 · 内置免费搜索服务 Parallel（未选用，开关关闭）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: { ...baseApi, ...usageApi() } },
    render: detail(parallelOff, true),
  },
  {
    name: 'search-service-keyless-on',
    title: '供应商详情 · 内置免费搜索服务 Parallel（已选用，开关打开）',
    width: 720,
    height: 624,
    status: 'shipped',
    fixtures: { api: { ...baseApi, ...usageApi() } },
    render: detail(parallelOn, true, readyRegion(electedTools)),
  },
  {
    name: 'hub-subscription-test',
    title: '测试模型网关订阅（ChatGPT Pro）',
    width: 1000,
    height: 600,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: () => <SourceTestDialog source={chatgptPro} onClose={() => {}} trackMutation={pending} />,
  },
  {
    name: 'hub-subscription-test-phone',
    title: '测试模型网关订阅 · 手机（ChatGPT Pro）',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: () => <SourceTestDialog source={chatgptPro} onClose={() => {}} trackMutation={pending} />,
  },
  {
    name: 'test-response-passed',
    title: '测试供应商 · 成功返回（ai-relay-claude）',
    width: 1000,
    height: 640,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probePassed),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-response-passed-phone',
    title: '测试供应商 · 成功返回 · 手机（ai-relay-claude）',
    width: 390,
    height: 760,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probePassed),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-response-failed',
    title: '测试供应商 · 供应商拒绝 403（ai-relay-claude）',
    width: 1000,
    height: 640,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probeFailedProvider),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-response-failed-phone',
    title: '测试供应商 · 供应商拒绝 403 · 手机（ai-relay-claude）',
    width: 390,
    height: 760,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probeFailedProvider),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-response-unreached',
    title: '测试供应商 · 未能到达供应商（ai-relay-claude）',
    width: 1000,
    height: 640,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probeUnreached),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-response-unreached-phone',
    title: '测试供应商 · 未能到达供应商 · 手机（ai-relay-claude）',
    width: 390,
    height: 760,
    status: 'shipped',
    route: relayClaudeRoute,
    fixtures: probeHubFixtures(probeUnreached),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-continuation-ws-verified',
    title: '测试供应商 · 长对话只发送新增内容（ai-relay-gpt）',
    width: 1000,
    height: 640,
    status: 'shipped',
    route: relayGptRoute,
    fixtures: probeResponsesFixtures(probeResponses('ws_verified')),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test-continuation-ws-verified-phone',
    title: '测试供应商 · 长对话只发送新增内容 · 手机（ai-relay-gpt）',
    width: 390,
    height: 760,
    status: 'shipped',
    route: relayGptRoute,
    fixtures: probeResponsesFixtures(probeResponses('ws_verified')),
    click: probeRunClicks,
    render: modelsPage,
  },
  {
    name: 'test',
    title: '测试供应商（ai-relay-gpt）',
    width: 1000,
    height: 600,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: () => <SourceTestDialog source={relayGpt} onClose={() => {}} trackMutation={pending} />,
  },
  {
    name: 'phone',
    title: '供应商详情 · 手机',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: { api: baseApi },
    render: detail(relayGpt),
  },
]);

export default designFrames;
