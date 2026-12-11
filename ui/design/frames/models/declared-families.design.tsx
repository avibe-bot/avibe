// Settings › Models: Source list (SourceDetailPanel) and Add Model (BackendModelPickerDialog)
// comparing three distinct server-projected states:
// 1. Known-picker (`picker: "no"` excluded server-side): one declared family row with plain ID
//    and four effort chips; excluded tiered/Sonar rows do not appear (including when configured).
// 2. Unknown-picker (`picker: "unknown"` preserved server-side with family declaration): declared
//    family row plus preserved exact IDs (`-tiered-high`, `-tiered-xhigh`, `-sonar`) ungrouped.
// 3. Absent family declarations: raw listed IDs verbatim in the pre-existing Model ID / compact
//    one-line layouts with zero frontend parsing or grouping.
//
// All model inventories below are synthetic fixtures (no live catalog, credentials, or account
// labels). Both surfaces render the shipped components directly from the server contract.
import { BackendModelPickerDialog } from '@/components/settings/models/BackendModelPickerDialog';
import { SourceDetailPanel } from '@/components/settings/models/SourceDetailPanel';
import type { TrackSourceMutation } from '@/components/settings/models/mutationSettlement';
import { readyRegion } from '@/components/settings/models/regionRead';
import type { ModelCandidate, Source, SuppliedModel } from '@/components/settings/models/types';

import { frames } from '../../frame';
import { at, baseApi, hostedTools, ok, source } from './fixtures';

const HYDROGEN_EFFORTS = ['low', 'medium', 'high', 'xhigh'];
const GEMINI_SOURCE = { id: 'src_gemini', name: 'Gemini' } as const;
const pending: TrackSourceMutation = () => new Promise(() => {});
const tools = readyRegion(hostedTools());
const gatewayBackends = new Set(['claude', 'codex', 'opencode', 'vibey'] as const);
const noPending = new Set<never>();

const rawModel = (
  id: string,
  extra: Partial<SuppliedModel> = {},
): SuppliedModel => ({
  id,
  display_name: null,
  origin: 'discovered',
  reasoning_efforts: [],
  reasoning_efforts_source: null,
  discovered_at: at(-180),
  ...extra,
});

// 3. Absent family declarations: 7 raw listed rows verbatim.
const geminiAbsentSource: Source = source(GEMINI_SOURCE.id, {
  kind: 'subscription',
  vendor: 'gemini',
  display_name: GEMINI_SOURCE.name,
  protocol: 'openai_chat',
  supply_channel: 'hub',
  billing: 'monthly',
  state: { status: 'active', retry_at: null, detail_key: null },
  account_label: null,
  credential_ref: null,
  models: [
    rawModel('gemini-4-hydrogen-high', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-xhigh', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-low', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-medium', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-tiered-high', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-tiered-xhigh', { reasoning_efforts: HYDROGEN_EFFORTS, reasoning_efforts_source: 'catalog' }),
    rawModel('gemini-4-hydrogen-sonar'),
  ],
  adopted_by: [{ backend: 'vibey', menu_model: 'gemini-4-hydrogen-high' }],
});

const declaredFamilyRow = rawModel('gemini-4-hydrogen', {
  display_name: 'Gemini 4 Hydrogen',
  reasoning_efforts: HYDROGEN_EFFORTS,
  reasoning_efforts_source: 'upstream',
  family_efforts: HYDROGEN_EFFORTS,
});

// 1. Known-picker (`picker: "no"` already excluded server-side): one family row only.
const geminiKnownPickerSource: Source = {
  ...geminiAbsentSource,
  models: [declaredFamilyRow],
};

// 2. Unknown-picker (`picker: "unknown"` preserved server-side with family declaration): 4 rows.
const geminiUnknownPickerSource: Source = {
  ...geminiAbsentSource,
  models: [
    declaredFamilyRow,
    rawModel('gemini-4-hydrogen-tiered-high', {
      display_name: 'Gemini 4 Hydrogen',
      reasoning_efforts: HYDROGEN_EFFORTS,
      reasoning_efforts_source: 'catalog',
    }),
    rawModel('gemini-4-hydrogen-tiered-xhigh', {
      display_name: 'Gemini 4 Hydrogen',
      reasoning_efforts: HYDROGEN_EFFORTS,
      reasoning_efforts_source: 'catalog',
    }),
    rawModel('gemini-4-hydrogen-sonar'),
  ],
};

const supplierHop = (model_id: string) => ({
  source_id: GEMINI_SOURCE.id,
  source_name: GEMINI_SOURCE.name,
  model_id,
});

const rawCandidate = (
  id: string,
  display_name: string | null,
  extra: Partial<ModelCandidate> = {},
): ModelCandidate => ({
  id,
  display_name,
  reasoning_efforts: [],
  suppliers: [supplierHop(id)],
  origin: 'provider',
  ...extra,
});

// 3. Add Model when family declaration is absent (7 raw rows verbatim).
const absentPickerApi = {
  ...baseApi,
  '/api/session': { remote: false },
  '/api/models/agents/vibey/models/candidates': ok({
    candidates: {
      builtin: [],
      providers: [
        rawCandidate('gemini-4-hydrogen-high', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-xhigh', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-low', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-medium', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-tiered-high', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-tiered-xhigh', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
        rawCandidate('gemini-4-hydrogen-sonar', null),
      ],
      in_list: [],
    },
  }),
};

// Declared family candidate carries per-member supplier hops for the same source_id;
// PickerRow deduplicates the displayed pill by source_id while keeping full expected_suppliers.
const declaredFamilyCandidate = rawCandidate('gemini-4-hydrogen', 'Gemini 4 Hydrogen', {
  reasoning_efforts: HYDROGEN_EFFORTS,
  family_efforts: HYDROGEN_EFFORTS,
  suppliers: [
    supplierHop('gemini-4-hydrogen-high'),
    supplierHop('gemini-4-hydrogen-xhigh'),
    supplierHop('gemini-4-hydrogen-low'),
    supplierHop('gemini-4-hydrogen-medium'),
  ],
});

const unknownPickerExtraCandidates: ModelCandidate[] = [
  rawCandidate('gemini-4-hydrogen-tiered-high', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
  rawCandidate('gemini-4-hydrogen-tiered-xhigh', 'Gemini 4 Hydrogen', { reasoning_efforts: HYDROGEN_EFFORTS }),
  rawCandidate('gemini-4-hydrogen-sonar', null),
];

// 1a. Known-picker (`picker: "no"` excluded server-side), family not yet added: 1 row only.
const knownPickerApi = {
  ...baseApi,
  '/api/session': { remote: false },
  '/api/models/agents/vibey/models/candidates': ok({
    candidates: {
      builtin: [],
      providers: [declaredFamilyCandidate],
      in_list: [],
    },
  }),
};

// 1b. Known-picker (`picker: "no"` excluded server-side), family already configured:
//     none of the three excluded rows reappear as new candidates.
const knownPickerConfiguredApi = {
  ...baseApi,
  '/api/session': { remote: false },
  '/api/models/agents/vibey/models/candidates': ok({
    candidates: {
      builtin: [],
      providers: [],
      in_list: [declaredFamilyCandidate],
    },
  }),
};

// 2. Unknown-picker (`picker: "unknown"` preserved server-side with family declaration): 4 rows.
const unknownPickerApi = {
  ...baseApi,
  '/api/session': { remote: false },
  '/api/models/agents/vibey/models/candidates': ok({
    candidates: {
      builtin: [],
      providers: [declaredFamilyCandidate, ...unknownPickerExtraCandidates],
      in_list: [],
    },
  }),
};

const sourceApi = { ...baseApi, '/api/session': { remote: false } };
const emptyListed = new Set<string>();
const configuredListed = new Set([declaredFamilyCandidate.id]);

const renderSource = (item: Source) => () => (
  <div className="flex h-full flex-col">
    <SourceDetailPanel
      source={item}
      hostedTools={tools}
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

const renderPicker = (listedIds: ReadonlySet<string>) => () => (
  <BackendModelPickerDialog
    open
    backend="vibey"
    listedIds={listedIds}
    onCancel={() => {}}
    onAdd={() => {}}
    onCustom={() => {}}
  />
);

const sourceDesktop = { width: 720, height: 624 };
const sourcePhone = { width: 390, height: 760 };
const pickerDesktop = { width: 1000, height: 820 };
const pickerPhone = { width: 390, height: 844 };

const designFrames = frames([
  // ── Settings › Models › Source list (known-picker vs unknown-picker vs absent) ──
  {
    name: 'source-declared',
    title: '供应商模型列表 · 已知可选状态（仅 1 条显式系列行，桌面）',
    ...sourceDesktop,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiKnownPickerSource),
  },
  {
    name: 'source-declared-phone',
    title: '供应商模型列表 · 已知可选状态（仅 1 条显式系列行，手机）',
    ...sourcePhone,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiKnownPickerSource),
  },
  {
    name: 'source-unknown-picker',
    title: '供应商模型列表 · 可选状态未知（显式系列 + 保留的 3 条精确 ID，桌面）',
    ...sourceDesktop,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiUnknownPickerSource),
  },
  {
    name: 'source-unknown-picker-phone',
    title: '供应商模型列表 · 可选状态未知（显式系列 + 保留的 3 条精确 ID，手机）',
    ...sourcePhone,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiUnknownPickerSource),
  },
  {
    name: 'source-absent',
    title: '供应商模型列表 · 无系列声明（7 条原始 ID，桌面）',
    ...sourceDesktop,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiAbsentSource),
  },
  {
    name: 'source-absent-phone',
    title: '供应商模型列表 · 无系列声明（7 条原始 ID，手机）',
    ...sourcePhone,
    status: 'shipped',
    fixtures: { api: sourceApi },
    render: renderSource(geminiAbsentSource),
  },

  // ── Settings › Models › Add Model (known-picker vs configured vs unknown-picker vs absent) ──
  {
    name: 'picker-declared',
    title: '添加模型 · 已知可选状态（仅 1 条显式系列候选，桌面）',
    ...pickerDesktop,
    status: 'shipped',
    fixtures: { api: knownPickerApi },
    render: renderPicker(emptyListed),
  },
  {
    name: 'picker-declared-phone',
    title: '添加模型 · 已知可选状态（仅 1 条显式系列候选，手机）',
    ...pickerPhone,
    status: 'shipped',
    fixtures: { api: knownPickerApi },
    render: renderPicker(emptyListed),
  },
  {
    name: 'picker-declared-configured',
    title: '添加模型 · 已知可选状态且系列已配置（排除项不重现，桌面）',
    ...pickerDesktop,
    status: 'shipped',
    fixtures: { api: knownPickerConfiguredApi },
    render: renderPicker(configuredListed),
  },
  {
    name: 'picker-declared-configured-phone',
    title: '添加模型 · 已知可选状态且系列已配置（排除项不重现，手机）',
    ...pickerPhone,
    status: 'shipped',
    fixtures: { api: knownPickerConfiguredApi },
    render: renderPicker(configuredListed),
  },
  {
    name: 'picker-unknown-picker',
    title: '添加模型 · 可选状态未知（显式系列 + 保留的 3 条精确 ID，桌面）',
    ...pickerDesktop,
    status: 'shipped',
    fixtures: { api: unknownPickerApi },
    render: renderPicker(emptyListed),
  },
  {
    name: 'picker-unknown-picker-phone',
    title: '添加模型 · 可选状态未知（显式系列 + 保留的 3 条精确 ID，手机）',
    ...pickerPhone,
    status: 'shipped',
    fixtures: { api: unknownPickerApi },
    render: renderPicker(emptyListed),
  },
  {
    name: 'picker-absent',
    title: '添加模型 · 无系列声明（7 条原始候选，桌面）',
    ...pickerDesktop,
    status: 'shipped',
    fixtures: { api: absentPickerApi },
    render: renderPicker(emptyListed),
  },
  {
    name: 'picker-absent-phone',
    title: '添加模型 · 无系列声明（7 条原始候选，手机）',
    ...pickerPhone,
    status: 'shipped',
    fixtures: { api: absentPickerApi },
    render: renderPicker(emptyListed),
  },
]);

export default designFrames;
