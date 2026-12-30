// Proposed 2026-12-30: every row in the Desktop instance list names the Runtime version that
// instance last reported, online or offline (Max, 2026-12-30 11:31).
//
// Placement: on the name's line, right after the name, as a soft tag: the row's quiet secondary type
// (`text-xs text-muted tabular-nums`) on the neutral chip fill (`bg-field`, as `Badge` secondary and the
// icon tile use), compact radius, no border or shadow (Max, 2026-12-30 11:44). The version belongs to the instance, so it sits with its name,
// as the bottom row's instance chip does; the detail line (「离线 · … 共享 · host」) and the action
// column (chevron / 「当前」) stay exactly as shipped, so a long shared/offline line cannot get
// more crowded. Not a button: nothing here opens the update panel, so it has no edge, hover or chevron.
//
// Format: the version chip's (`v` + `normalizeVersion`), so `3.2.15-rc.45` reads `v3.2.15rc45`
// everywhere. A row without a reported version shows nothing, no placeholder. A long name wraps and
// the version, never broken, follows it onto the next line.
//
// Data: a new optional `Instance.version` from native's catalog, kept while the instance is offline.
import { desktopEn as en, desktopZh as zh } from '@/i18n/desktop';
import { InstanceSwitcherView, type InstanceSwitcherViewProps } from '@/desktop/InstanceSwitcherView';
import type { Instance } from '@/desktop/bridge';
import { frames, type FrameSpec } from '../../frame';
import { copyFor } from './instances-fixtures';
import { workbenchFixtures, homeFactsApi } from '../workbench/fixtures';
import { agentsApi } from '../agents/fixtures';

type Lang = 'zh' | 'en';

const own = (id: string, name: string, available: boolean, version?: string): Instance => ({
  id, name, host: `${id}-app.avibe.bot`, url: `https://${id}-app.avibe.bot`, relationship: 'owner', owner_email: 'max@example.test', available, version,
});

/** The rows of Max's own list: online, offline with a version, offline never reported, shared offline. */
const instances = (longName: boolean): Instance[] => [
  own('littlemax', 'littlemax', true, '3.2.15-rc.45'),
  own('milly', 'milly', true, '3.2.15-rc.39'),
  own('octoarms', longName ? 'octoarms — 跨时区产品研发团队 cross-region research workstation' : 'octoarms', true, '3.2.15-rc.45'),
  own('browser-test', 'browser-test', false, '3.2.15-rc.31'),
  own('max', 'max', false),
  { id: 'team-test', name: 'team-test', host: 'team-test-app.avibe.bot', url: 'https://team-test-app.avibe.bot', relationship: 'shared', owner_email: longName ? 'chen.yuhang.design-and-research@cross-region-workstations.example.test' : 'chen.yuhang@example.test', available: false, version: '3.2.15-rc.42' },
];

const props = (longName: boolean): InstanceSwitcherViewProps => ({
  state: {
    version: 1, revision: 1, generation: 1,
    account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' }, email: 'max@example.test', gate: null, methods: ['totp'] },
    connection: { status: 'local', committed: { kind: 'local', name: 'littlemax.local', instance_id: 'littlemax' }, pending: null },
    enrollment: { status: 'paired_this_account', instance_id: 'littlemax', error_code: null },
    local: { name: 'littlemax.local', instance_id: 'littlemax', slug: 'littlemax', remote_access: 'on' },
    catalog: { status: 'ready', instances: instances(longName) },
    desktop: { version: '3.2.15-rc.45', update: { phase: 'current', latest: null, channel: 'test', skippedVersion: null, interactive: false } },
    instance_update: null, consent: null, remote_auxiliary: 'local',
  },
  localInstanceId: 'littlemax', busy: false, pendingId: null, failure: null,
  onSignOut: () => {}, onAdd: () => {}, onSelect: () => {}, onLocal: () => {}, onCancel: () => {}, onRefresh: () => {}, onConsent: () => {},
});

function frame(name: string, title: string, lang: Lang, longName: boolean, themes: FrameSpec['themes'] = ['light', 'dark'], width = 1200): FrameSpec {
  return {
    name: `${name}-${lang}`,
    title: `${title} · ${lang}`,
    width, height: 980, themes, status: 'proposed', route: '/',
    fixtures: workbenchFixtures({
      ...agentsApi(),
      ...homeFactsApi({ model: true, push: true, computerUse: true, chatApps: true, paired: true }),
      '/api/session': { remote: false },
      '/api/version': { current: '3.2.15rc45', latest: '3.2.15rc45', has_update: false, error: null },
    }, { copy: copyFor(lang === 'en' ? en : zh) }),
    render: () => <div className="h-full overflow-y-auto bg-background px-10 py-5 text-foreground"><InstanceSwitcherView {...props(longName)} /></div>,
  };
}

const designFrames = frames([
  frame('list', '每条实例名后显示版本：在线、离线、未上报、共享离线', 'zh', false),
  frame('list', 'Version after every instance name', 'en', false, ['dark']),
  frame('long-name', '窄窗口 · 长名称折行，版本整体跟到下一行；长共享邮箱照常折行', 'zh', true, ['light', 'dark'], 720),
]);

export default designFrames;
