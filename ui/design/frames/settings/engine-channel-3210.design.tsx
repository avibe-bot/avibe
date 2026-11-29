// Settings · Dependencies · 3.2.10 Model Hub engine channel owner review frames.
// Renders the shipped `SettingsDependenciesPage` against the 3.2.10 bundled pin
// (`model-hub-engine-v8.1.7-1`) and existing i18n strings for each distinct user-visible state:
//   1. channel-off: no first accepted index (also covers a refused index before first accepted,
//      because `controls.project` forces `update_state = 'uncommissioned'` while
//      `participation == 'awaiting_first_index'`).
//   2. update-offered: newer channel release `model-hub-engine-v8.1.7-2` offered after first accepted.
//   3. update-applied: `model-hub-engine-v8.1.7-2` applied and running.
//   4. rolled-back-to-pin: failed activation rolled back to bundled pin `model-hub-engine-v8.1.7-1`.
//   5. refused-index-after-first-accepted: subsequent index rejected (`update_state: 'rejected'`)
//      after first accepted index; visible as the `cannotCheck` strip while the running build is unaffected.
import type { DependencyItem } from '@/context/ApiContext';
import { SettingsDependenciesPage } from '@/components/settings/SettingsDependenciesPage';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { settingsFixtures, settingsPage } from './fixtures';

const page = settingsPage('dependencies', <SettingsDependenciesPage />);
const route = '/settings/dependencies';
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();

const PIN_VERSION = '8.1.7';
const PIN_RELEASE = 'model-hub-engine-v8.1.7-1';
const NEXT_RELEASE = 'model-hub-engine-v8.1.7-2';

const dep = (id: string, version: string, extra: Partial<DependencyItem> = {}): DependencyItem => ({
  id,
  kind: id === 'node' ? 'node' : id === 'show-runtime' ? 'runtime' : 'tool',
  required: true,
  installed: true,
  version,
  latest_version: version,
  has_update: false,
  status: 'ready',
  readiness: 'ready',
  action_class: 'repairable',
  reason: null,
  ...extra,
});

const deps = (engine: Partial<DependencyItem>) => [
  dep('askill', '0.1.13'),
  dep('avault', '0.7.0'),
  dep('show-runtime', '1.4.0'),
  dep('node', '22.11.0', { action_class: 'none' }),
  dep('model-hub-engine', PIN_VERSION, {
    active_release: PIN_RELEASE,
    default_release: PIN_RELEASE,
    available_release: null,
    min_avibe_version: null,
    auto_update: true,
    update_state: 'up_to_date',
    update_reason: 'up_to_date',
    last_checked_at: ago(5),
    last_result: null,
    operation_id: null,
    ...engine,
  }),
  dep('tmux', '3.5a', { required: false }),
];

const state = (name: string, title: string, engine: Partial<DependencyItem>): FrameSpec[] => {
  const fixtures = settingsFixtures({
    '/api/version': { current: '3.2.10', latest: '3.2.10', has_update: false, error: null },
    '/api/dependencies': { ok: true, deps: deps(engine) },
  });
  return [
    {
      name,
      title: `设置 · 依赖 · 3.2.10 引擎通道 · ${title}`,
      width: 1440,
      height: 960,
      themes: ['light'],
      status: 'shipped',
      route,
      fixtures,
      render: page,
    },
    {
      name: `${name}-phone`,
      title: `设置 · 依赖 · 3.2.10 引擎通道 · ${title} · 手机`,
      width: 390,
      height: 1400,
      themes: ['light'],
      status: 'shipped',
      route,
      fixtures,
      render: page,
    },
  ];
};

const designFrames = frames([
  // 1. Channel off today (no first accepted index). A refused index before the first accepted
  // index projects to the exact same `uncommissioned` payload and is not visible in the UI.
  ...state('channel-off', '通道未开启（尚未接受首个索引）', {
    active_release: null,
    default_release: PIN_RELEASE,
    update_state: 'uncommissioned',
    update_reason: 'uncommissioned',
    last_checked_at: null,
  }),
  // 2. Update offered (after first accepted index).
  ...state('update-offered', '已发现可用更新', {
    active_release: PIN_RELEASE,
    default_release: PIN_RELEASE,
    available_release: NEXT_RELEASE,
    min_avibe_version: '3.2.10',
    update_state: 'available',
    update_reason: null,
    last_checked_at: ago(5),
  }),
  // 3. Update applied (running the new channel build).
  ...state('update-applied', '更新已应用', {
    active_release: NEXT_RELEASE,
    default_release: PIN_RELEASE,
    available_release: null,
    update_state: 'applied',
    update_reason: null,
    last_result: 'applied',
    last_checked_at: ago(1),
  }),
  // 4. Rolled back to the bundled pin after activation failed.
  ...state('rolled-back-to-pin', '已回滚到随版固定版本', {
    active_release: PIN_RELEASE,
    default_release: PIN_RELEASE,
    available_release: null,
    update_state: 'rolled_back',
    update_reason: 'activation_failed',
    last_result: 'rolled_back',
    last_checked_at: ago(2),
  }),
  // 5. Refused index after first accepted index (signature/sequence/schema rejected).
  ...state('refused-index-after-first-accepted', '已接受首个索引后拒绝无效索引', {
    active_release: PIN_RELEASE,
    default_release: PIN_RELEASE,
    available_release: null,
    update_state: 'rejected',
    update_reason: 'signature_invalid',
    last_result: null,
    last_checked_at: ago(5),
  }),
]);

export default designFrames;
