// Settings · Models with one provider set aside on downgrade: one quiet row under the existing
// providers, and any model routed solely to it shows 「当前版本用不了」 rather than unconfigured.
import { SettingsModelsPage } from '@/components/settings/models/SettingsModelsPage';
import type { SetAsideSource } from '@/components/settings/models/types';

import { frames } from '../../frame';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import {
  chatgptPro,
  claudeMax,
  hubApi,
  relayClaude,
  type AgentSpec,
} from './fixtures';

const page = settingsPage('models', <SettingsModelsPage />);
const route = '/settings/models';

const setAsideSources: SetAsideSource[] = [
  { id: 'src_future01', display_name: 'MiniMax 订阅', reason: 'set_aside' },
];

const sources = [claudeMax, chatgptPro, relayClaude];

const agents: AgentSpec[] = [
  {
    backend: 'vibey',
    cliPresent: false,
    order: [chatgptPro, relayClaude],
    setAsideSources,
    routes: {
      'gpt-6-astra': { hops: [[chatgptPro, 'gpt-6-astra']] },
      'claude-opus-5': { hops: [[relayClaude, 'claude-opus-5']] },
      'minimax-m2': { hops: [], origin: 'manual', routeReason: 'set_aside', setAsideSourceIds: ['src_future01'] },
    },
    namedAgents: [
      { name: 'main', effective_model_id: 'gpt-6-astra', supply_status: 'ok', route_reason: null },
      { name: 'writer', effective_model_id: 'minimax-m2', supply_status: 'interrupted', route_reason: 'set_aside' },
    ],
  },
  {
    backend: 'claude',
    order: [claudeMax, relayClaude],
    setAsideSources,
    routes: {
      'claude-opus-5': { hops: [[claudeMax, 'claude-opus-5'], [relayClaude, 'claude-opus-5']] },
      'claude-sonnet-5': { hops: [[claudeMax, 'claude-sonnet-5'], [relayClaude, 'claude-sonnet-5']] },
    },
    namedAgents: [
      { name: 'claude', effective_model_id: 'claude-opus-5', supply_status: 'ok', route_reason: null },
    ],
  },
];

const fixtures = settingsFixtures(hubApi({ sources, agents }));

const designFrames = frames([
  {
    name: 'desktop',
    title: '模型网关 · 当前版本用不了的供应商（桌面）',
    width: 1440,
    height: 980,
    status: 'shipped',
    route,
    fixtures,
    render: page,
  },
  {
    name: 'phone',
    title: '模型网关 · 当前版本用不了的供应商（手机）',
    width: 390,
    height: 1520,
    status: 'shipped',
    route,
    fixtures,
    render: page,
  },
]);

export default designFrames;
