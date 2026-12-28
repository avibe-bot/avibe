// Settings › Experimental › Topics (ui/design: topics/one-list/*): the owner's switch for the one list.
// The Experimental list has one row that opens the page and carries no switch; the page has the switch
// with its line, the busy sign while it turns, and the two failures. Drawn by the shipped page from
// fixtures: the server's answer to the read, and to the save a click starts.
import { SettingsExperimentalPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import { SettingsTopicListPage } from '@/components/settings/experimental/SettingsTopicListPage';
import { SOURCE_FILTER_HOOKS } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec } from '../../frame';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { UNANSWERED } from '../../shell/network';
import { settingsFixtures, settingsPage } from './fixtures';

const PATH = '/api/settings/experimental/topic-list';
const theSwitch = 'role=switch';
/** The other experiments of the list, as a new install has them: off. */
const others = {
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
  '/api/settings/experimental/voicebox': {
    ok: true,
    enabled: false,
    model: 'm5stack-cores3',
    models: [{ id: 'm5stack-cores3', name: 'M5Stack CoreS3' }],
    host_name: 'Studio Mac',
    bots: [{ id: 'main', name: 'Vibey' }],
    plugin: { state: 'missing', source: 'shipped', version: null, download_size: null },
    installed: false,
    reason: null,
  },
};
const failed = () => new Response(JSON.stringify({ ok: false, code: 'unavailable' }), { status: 503, headers: { 'content-type': 'application/json' } });

type Device = 'phone' | 'desktop';
const size = (device: Device, height: number) => (device === 'phone' ? { ...IPHONE_17_PRO, height } : { width: 1440, height });

const list = (device: Device, on: boolean, title: string): FrameSpec => ({
  name: `${device}-list-${on ? 'on' : 'off'}`,
  title,
  ...size(device, device === 'phone' ? 1000 : 760),
  status: 'shipped',
  route: '/settings/experimental',
  fixtures: settingsFixtures(others, { topicList: on }),
  render: settingsPage('experimental', <SettingsExperimentalPage />),
});

const page = (device: Device, name: string, title: string, api: Record<string, unknown>, extra: Partial<FrameSpec> = {}, on = false): FrameSpec => ({
  name: `${device}-${name}`,
  title,
  ...size(device, device === 'phone' ? IPHONE_17_PRO.height : 760),
  status: 'shipped',
  route: '/settings/experimental/topics',
  fixtures: settingsFixtures(api, { topicList: on }),
  render: settingsPage('experimental/topics', <SettingsTopicListPage />),
  ...extra,
});

const states = (device: Device, label: string): FrameSpec[] => [
  page(device, 'off', `${label} · 实验性 › 话题 · 关闭（默认）`, { [PATH]: { ok: true, enabled: false } }),
  page(device, 'on', `${label} · 实验性 › 话题 · 已开启`, { [PATH]: { ok: true, enabled: true } }, {}, true),
  page(device, 'turning', `${label} · 实验性 › 话题 · 正在打开：服务器还没回答`, { [PATH]: { ok: true, enabled: false }, [`PUT ${PATH}`]: UNANSWERED }, { click: [theSwitch], wait: 500 }),
  page(device, 'save-failed', `${label} · 实验性 › 话题 · 没保存上：开关回到原位`, { [PATH]: { ok: true, enabled: false }, [`PUT ${PATH}`]: failed() }, { click: [theSwitch], wait: 300 }),
  page(device, 'load-failed', `${label} · 实验性 › 话题 · 没读到设置：开关不能动，可以重试`, { [PATH]: failed() }),
];

const designFrames = frames([
  list('phone', false, '手机 · 实验性 · 列表里的「话题」一行（关闭）'),
  list('phone', true, '手机 · 实验性 · 列表里的「话题」一行（已开启）'),
  ...states('phone', '手机'),
  list('desktop', false, '桌面 · 实验性 · 列表里的「话题」一行（关闭）'),
  list('desktop', true, '桌面 · 实验性 · 列表里的「话题」一行（已开启）'),
  ...states('desktop', '桌面'),
]);

export default designFrames;
