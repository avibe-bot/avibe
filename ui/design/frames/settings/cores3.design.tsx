import { Route, Routes } from 'react-router-dom';

import { SettingsLayout } from '@/components/settings/SettingsLayout';
import { SettingsExperimentalPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import { EXPERIMENTAL_PATH, SettingsVoiceboxPage, VOICEBOX_PATH } from '@/components/settings/experimental/SettingsVoiceboxPage';
import { SOURCE_FILTER_HOOKS } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { IPHONE_17_PRO, type WorkbenchFixtures } from '../../shell/fixtures';
import { settingsFixtures } from './fixtures';

// Shipped: Settings › Experimental › Voice hardware (docs/plans/cores3-experimental-settings.md),
// drawn with the shipped page over the Owner-only API's answers.
const API = '/api/settings/experimental/voicebox';
const OTA = 'https://192.168.1.10:8766/device/v2#Qm9hcmQtcGlubmVkLWluc3RhbmNlLWtleS1leGFtcGxlMDE';
const bots = [{ id: 'main', name: 'Vibey' }];
const binding = { binding_id: '0f3c9a2b7d4e1f60a8b5c2d9e7f1a3b4', device_id: 'a0:85:e3:4c:11:92', bot: 'main', confirmed: true };

type Status = Record<string, unknown>;
const installed = (overrides: Status = {}): Status => ({
  ok: true, installed: true, state_unavailable: false, running: false, paired: false, binding: null,
  ota_address: null, can_unpair: true, bots, ...overrides,
});

const fixtures = (status: Status, extra: Record<string, unknown> = {}, shell: WorkbenchFixtures = {}) => settingsFixtures({
  '/api/settings/experimental/source-filter': {
    ok: true,
    enabled: false,
    scope: 'selected',
    dir: '/Users/demo/.avibe/hooks/source_filter',
    hooks: Object.fromEntries(SOURCE_FILTER_HOOKS.map((name) => [name, { found: false, last_failure: null }])),
    session_ids: [],
    selected_sessions: [],
    selected_count: 0,
    eligible_count: 0,
  },
  [API]: status,
  ...extra,
}, shell);

const voiceboxFrame = () => (
  <Routes>
    <Route path="/settings" element={<SettingsLayout />}>
      <Route path={EXPERIMENTAL_PATH} element={<SettingsExperimentalPage />} />
      <Route path={VOICEBOX_PATH} element={<SettingsVoiceboxPage />} />
    </Route>
  </Routes>
);

const DESKTOP = { width: 1440, height: 760 };
type Size = { width: number; height: number; safeArea?: { top: number; bottom: number } };

const page = (name: string, title: string, status: Status, size: Size, more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'shipped',
  route: VOICEBOX_PATH,
  fixtures: fixtures(status),
  render: voiceboxFrame,
  ...more,
});

const list = (name: string, title: string, size: Size): FrameSpec => ({
  ...page(name, title, installed(), size),
  route: EXPERIMENTAL_PATH,
});

const accepting = installed({ running: true, ota_address: OTA });
const openGuide: FrameStep[] = ['[data-voicebox=guide] summary'];
// Types six digits, one field each, then presses Bind; the API answers that the code is stale.
const wrongCode: FrameStep[] = [
  ...[3, 9, 1, 2, 0, 7].map((digit, index) => ({ fill: `[role=group] input:nth-of-type(${index + 1})`, text: String(digit) })),
  'form button[type=submit]',
];

const designFrames = frames([
  list('desktop-list', '桌面 · 实验性列表', DESKTOP),
  page('desktop-pair-off', '桌面 · 还没开启接入（配对的第一步）', installed(), DESKTOP),
  page('desktop-pair', '桌面 · 配对（已看到码，直接输）', accepting, DESKTOP),
  // Taller on purpose: an expanded guide that runs past the capture cannot be visually verified.
  page('desktop-pair-guide', '桌面 · 没看到码时展开的流程引导', accepting, { ...DESKTOP, height: 1100 }, { click: openGuide }),
  page('desktop-pair-error', '桌面 · 配对（码不对或已过期）', accepting, DESKTOP, {
    click: wrongCode,
    fixtures: fixtures(accepting, {
      [`POST ${API}/bind`]: new Response(JSON.stringify({ ok: false, error: 'wrong_or_expired' }), { status: 422 }),
    }),
  }),
  page('desktop-running', '桌面 · 已配对并运行', installed({ running: true, paired: true, binding, ota_address: OTA }), DESKTOP),
  page('desktop-stopped', '桌面 · 已配对、已停止', installed({ paired: true, binding }), DESKTOP),
  page('desktop-not-installed', '桌面 · 还没装语音硬件支持', { ok: true, installed: false, reason: 'missing', bots }, DESKTOP),
  // The one new Owner action: shown only when the pairing record and key no longer match.
  page('desktop-reset', '桌面 · 配对记录需要重置（仅异常时出现）', installed({ state_unavailable: true }), DESKTOP),
  list('phone-list', '手机 · 实验性列表', IPHONE_17_PRO),
  {
    ...list('phone-list-member', '手机 · 实验性列表（非 Owner，无语音硬件入口）', IPHONE_17_PRO),
    fixtures: fixtures(installed(), {}, { instanceKind: 'organization', instanceRole: 'member' }),
  },
  page('phone-not-installed', '手机 · 还没装语音硬件支持', { ok: true, installed: false, reason: 'missing', bots }, IPHONE_17_PRO),
  page('phone-pair-off', '手机 · 还没开启接入（配对的第一步）', installed(), IPHONE_17_PRO),
  page('phone-pair', '手机 · 配对（已看到码）', accepting, IPHONE_17_PRO),
  page('phone-pair-error', '手机 · 配对（码不对或已过期）', accepting, IPHONE_17_PRO, {
    click: wrongCode,
    fixtures: fixtures(accepting, {
      [`POST ${API}/bind`]: new Response(JSON.stringify({ ok: false, error: 'wrong_or_expired' }), { status: 422 }),
    }),
  }),
  page('phone-pair-narrow', '手机 · 320px 窄屏配对（六格码全部可见）', accepting, { width: 320, height: 760 }),
  page('phone-pair-guide', '手机 · 展开的流程引导（站在设备旁边时看的就是这屏）', accepting, { ...IPHONE_17_PRO, height: 1500 }, { click: openGuide }),
  page('phone-running', '手机 · 已配对并运行', installed({ running: true, paired: true, binding, ota_address: OTA }), IPHONE_17_PRO),
]);

export default designFrames;
