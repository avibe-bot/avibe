// Synthetic design frames for the replacement display-only model family metadata views
// (Product decision 774a7fffb27d), separate from the approved #5251 Source/Add Model gallery:
// 1. Saved catalog (BackendModelCatalogDialog): single saved family member (`gemini-4-hydrogen-low`
//    shown as family `Gemini 4 Hydrogen` + plain `gemini-4-hydrogen` + 4 effort chips) vs two
//    saved siblings (`gemini-4-hydrogen-low` and `gemini-4-hydrogen-high`, showing exact IDs on
//    line 2 with distinct Edit/Remove actions).
// 2. Agent / locked Session menu (AgentRoutePicker): locked Bot Session inheriting
//    `gemini-4-hydrogen-low` (shown as family with separate effort radio chips resolved from
//    declared `family_efforts`) and a multi-sibling menu showing exact IDs on line 2.
//
// Synthetic fixture data only: no live catalog, credentials, account labels, or keychain reads.
import { BackendModelCatalogDialog } from '@/components/settings/models/BackendModelCatalogDialog';
import type { BackendModel, PickerCatalogModel } from '@/components/settings/models/types';
import { AgentRoutePicker } from '@/components/workbench/AgentRoutePicker';

import { frames } from '../../frame';
import { agentBrief } from '../agents/fixtures';
import { backendModel, baseApi, hubApi, ok, type AgentSpec } from './fixtures';

const HYDROGEN_EFFORTS = ['low', 'medium', 'high', 'xhigh'];
const catalogWrite = { pending: false, track: () => new Promise<void>(() => {}) };
const sourceNames = { src_gemini: 'Gemini', src_anthropic: 'Anthropic' };

const savedLow: BackendModel = backendModel('gemini-4-hydrogen-low', {
  display_name: 'Gemini 4 Hydrogen',
  origin: 'provider',
  reasoning_efforts: ['low'],
  family_id: 'gemini-4-hydrogen',
  family_efforts: HYDROGEN_EFFORTS,
});

const savedHigh: BackendModel = backendModel('gemini-4-hydrogen-high', {
  display_name: 'Gemini 4 Hydrogen',
  origin: 'provider',
  reasoning_efforts: ['high'],
  family_id: 'gemini-4-hydrogen',
  family_efforts: HYDROGEN_EFFORTS,
  family_default: true,
});

const unrelatedModel: BackendModel = backendModel('claude-sonnet-5', {
  display_name: 'Claude Sonnet 5',
  origin: 'provider',
  reasoning_efforts: ['low', 'medium', 'high'],
  supports_reasoning: true,
});

const makeCatalogApi = (catalog: BackendModel[]) => {
  const agents: AgentSpec[] = [
    {
      backend: 'vibey',
      mode: 'hub',
      catalog,
    },
  ];
  return {
    ...baseApi,
    ...hubApi({ agents }),
    '/api/session': { remote: false },
  };
};

const renderCatalog = () => (
  <BackendModelCatalogDialog
    open
    backend="vibey"
    canReadSources
    sourceNames={sourceNames}
    catalogWrite={catalogWrite}
    onClose={() => {}}
    onSaved={() => {}}
    onObserved={() => {}}
  />
);

const pickerCatalogRow = (model: BackendModel): PickerCatalogModel => ({
  ...model,
  effort_menu: { omitted: [], not_on: {} },
});

const lockedBotAgents = [
  agentBrief('main', 'vibey', {
    display_name: '奶酪包',
    source: 'builtin',
    model: 'gemini-4-hydrogen-low',
    reasoning_effort: 'low',
    bot: { handle: 'main', display_name: '奶酪包', builtin: true },
  }),
];

const standardAgents = [
  agentBrief('vibey', 'vibey', {
    display_name: 'Vibey',
    source: 'builtin',
    model: 'gemini-4-hydrogen-low',
    reasoning_effort: 'low',
  }),
];

const makeSessionMenuApi = (catalog: BackendModel[]) => ({
  ...baseApi,
  '/api/session': { remote: false },
  '/api/agents': { ok: true, agents: lockedBotAgents, default_agent_name: 'vibey' },
  '/api/bots': { ok: true, bots: [], limit: null },
  '/api/models/agents': { ok: true, agents: [] },
  '/api/models/agents/vibey/models': ok({
    agent: {
      backend: 'vibey',
      mode: 'hub',
      catalog_models: catalog.map(pickerCatalogRow),
    },
  }),
  '/api/models/agents/vibey/models/candidates': ok({
    candidates: { builtin: [], providers: [], in_list: [] },
  }),
});

const renderLockedSessionMenu = () => (
  <div className="flex min-h-full items-start justify-start bg-background p-4">
    <AgentRoutePicker
      presentation="compact"
      align="start"
      agentLocked
      value={{
        agent_name: 'main',
        agent_backend: 'vibey',
        model: null,
        reasoning_effort: 'low',
      }}
      agents={lockedBotAgents}
      onChange={() => {}}
    />
  </div>
);

const renderMultiSiblingSessionMenu = () => (
  <div className="flex min-h-full items-start justify-start bg-background p-4">
    <AgentRoutePicker
      presentation="compact"
      align="start"
      value={{
        agent_name: 'vibey',
        agent_backend: 'vibey',
        model: 'gemini-4-hydrogen-low',
        reasoning_effort: 'low',
      }}
      agents={standardAgents}
      onChange={() => {}}
    />
  </div>
);

const designFrames = frames([
  {
    name: 'catalog-single-saved-phone',
    title: '管理模型 · 单条已保存成员（按系列展示，手机）',
    width: 390,
    height: 700,
    status: 'shipped',
    fixtures: { api: makeCatalogApi([savedLow, unrelatedModel]) },
    render: renderCatalog,
  },
  {
    name: 'catalog-single-saved-desktop',
    title: '管理模型 · 单条已保存成员（按系列展示，桌面）',
    width: 900,
    height: 640,
    status: 'shipped',
    fixtures: { api: makeCatalogApi([savedLow, unrelatedModel]) },
    render: renderCatalog,
  },
  {
    name: 'catalog-multi-siblings-phone',
    title: '管理模型 · 两条已保存同系列成员（二行精确 ID，手机）',
    width: 390,
    height: 700,
    status: 'shipped',
    fixtures: { api: makeCatalogApi([savedLow, savedHigh, unrelatedModel]) },
    render: renderCatalog,
  },
  {
    name: 'catalog-multi-siblings-desktop',
    title: '管理模型 · 两条已保存同系列成员（二行精确 ID，桌面）',
    width: 900,
    height: 640,
    status: 'shipped',
    fixtures: { api: makeCatalogApi([savedLow, savedHigh, unrelatedModel]) },
    render: renderCatalog,
  },
  {
    name: 'session-locked-menu-phone',
    title: '锁定伙伴会话菜单 · 继承选择与独立推理强度（手机）',
    width: 390,
    height: 680,
    status: 'shipped',
    fixtures: { api: makeSessionMenuApi([savedLow, unrelatedModel]) },
    click: ['button[aria-haspopup="dialog"]'],
    render: renderLockedSessionMenu,
  },
  {
    name: 'session-locked-menu-desktop',
    title: '锁定伙伴会话菜单 · 继承选择与独立推理强度（桌面）',
    width: 860,
    height: 520,
    status: 'shipped',
    fixtures: { api: makeSessionMenuApi([savedLow, unrelatedModel]) },
    click: ['button[aria-haspopup="dialog"]'],
    render: renderLockedSessionMenu,
  },
  {
    name: 'session-multi-siblings-desktop',
    title: '会话菜单 · 两条已保存同系列成员（二行精确 ID，桌面）',
    width: 860,
    height: 520,
    status: 'shipped',
    fixtures: { api: makeSessionMenuApi([savedLow, savedHigh, unrelatedModel]) },
    click: ['button[aria-haspopup="dialog"]'],
    render: renderMultiSiblingSessionMenu,
  },
]);

export default designFrames;
