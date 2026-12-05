import { Route, Routes } from 'react-router-dom';

import { SettingsLayout } from '@/components/settings/SettingsLayout';
import { SettingsExperimentalPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import { SOURCE_FILTER_HOOKS } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec } from '../../frame';
import {
  EXPERIMENTAL_PATH,
  VOICEBOX_PATH,
  VoiceboxExperimentRow,
  VoiceboxSettingsPage,
  type VoiceboxState,
} from '../../kit/cores3-settings';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures } from './fixtures';

const fixtures = settingsFixtures({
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
});

const routes = (state: VoiceboxState) => {
  const VoiceboxFrame = () => (
    <Routes>
      <Route path="/settings" element={<SettingsLayout />}>
        <Route path={EXPERIMENTAL_PATH} element={(
          // Extend the shipped card visually; the real page inserts the row inside its list.
          <div className="[&_div:has(>[data-experiment=bot-replies])]:rounded-b-none [&_div:has(>[data-experiment=bot-replies])]:border-b-0 [&_div:has(>[data-experiment=bot-replies])]:shadow-none">
            <SettingsExperimentalPage />
            <VoiceboxExperimentRow />
          </div>
        )} />
        <Route path={VOICEBOX_PATH} element={<VoiceboxSettingsPage state={state} />} />
      </Route>
    </Routes>
  );
  return VoiceboxFrame;
};

const DESKTOP = { width: 1440, height: 760 };

const page = (
  name: string,
  title: string,
  state: VoiceboxState,
  size: { width: number; height: number; safeArea?: { top: number; bottom: number } },
): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: VOICEBOX_PATH,
  fixtures,
  render: routes(state),
});

const list = (name: string, title: string, size: typeof DESKTOP | typeof IPHONE_17_PRO): FrameSpec => ({
  ...page(name, title, { kind: 'unpaired' }, size),
  route: EXPERIMENTAL_PATH,
});

const designFrames = frames([
  list('desktop-list', '桌面 · 实验性列表', DESKTOP),
  page('desktop-pair', '桌面 · 配对设备（已装插件，未配对）', { kind: 'unpaired' }, DESKTOP),
  page('desktop-waiting', '桌面 · 配对窗口开着，等板子连上来', { kind: 'pairing', secondsLeft: 108 }, DESKTOP),
  page('desktop-unconfirmed', '桌面 · 窗口结束、连接未确认（接入还开着）', { kind: 'unconfirmed', listening: true }, DESKTOP),
  page('desktop-unconfirmed-off', '桌面 · 窗口结束、未确认且接入已停', { kind: 'unconfirmed', listening: false }, DESKTOP),
  page('desktop-running', '桌面 · 已配对并运行', { kind: 'paired', running: true }, DESKTOP),
  page('desktop-stopped', '桌面 · 已配对、已停止', { kind: 'paired', running: false }, DESKTOP),
  page('desktop-not-installed', '桌面 · 还没装语音硬件支持', { kind: 'not-installed' }, DESKTOP),
  list('phone-list', '手机 · 实验性列表', IPHONE_17_PRO),
  page('phone-pair', '手机 · 配对设备', { kind: 'unpaired' }, IPHONE_17_PRO),
  page('phone-waiting', '手机 · 配对窗口开着', { kind: 'pairing', secondsLeft: 108 }, IPHONE_17_PRO),
  page('phone-unconfirmed', '手机 · 窗口结束、未确认且接入已停', { kind: 'unconfirmed', listening: false }, IPHONE_17_PRO),
  page('phone-running', '手机 · 已配对并运行', { kind: 'paired', running: true }, IPHONE_17_PRO),
]);

export default designFrames;
