// The desktop app showing another computer's instance names how this page reaches it, beside that
// instance's name in the sidebar's bottom row: the same tag the phone draws in its header
// (ui/design: mobile-app/direct-tag). 「直连」 only for an IPv4 or IPv6 address, 「中继」 through the
// relay, never 「直连」 for a relayed path. A Cloudflare tunnel or this computer's own instance shows
// nothing, and the name simply ends there: no reserved slot, so nothing shifts when the path changes.
// The tag is always whole. A long name truncates first, down to about 40 px; only below that is the version
// cut (a prerelease one, in the narrowest sidebar): its tooltip and the update panel have it in full.
import { Route, Routes } from 'react-router-dom';

import { AppShell, AppShellFooter } from '@/components/AppShell';
import { VersionBadge } from '@/components/VersionBadge';
import { Workbench } from '@/components/Workbench';
import { DesktopAccountRowView } from '@/desktop/DesktopAccountRowView';
import { InstanceVersionChipView } from '@/desktop/InstanceVersionChip';
import type { DesktopClientProjection } from '@/desktop/bridge';

import { frames, type FrameSpec } from '../../frame';
import type { DesignStreamEvent } from '../../shell/network';
import { agentsApi } from '../agents/fixtures';
import { homeFactsApi, workbenchFixtures } from '../workbench/fixtures';

type Lang = 'zh' | 'en';
type Path = 'ipv4' | 'ipv6' | 'relay';
const LOCAL = '小麦的 Mac';
const REMOTE = 'milly';
const LONG = 'milly-research-and-product-planning-workstation';

/** The stream's own handshake, saying how it came in. */
const handshake = (via: 'direct' | 'other'): DesignStreamEvent => ({ after: 0, event: 'connected', raw: true, data: { sub_id: 1, via } });

const projection = (remote: boolean, name: string): DesktopClientProjection => ({
  version: 1, revision: 1, generation: 1,
  account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' } },
  connection: remote
    ? { status: 'remote_connected', committed: { kind: 'remote', name, instance_id: 'milly', canonical_origin: 'https://milly.avibe.bot' }, pending: null }
    : { status: 'local', committed: { kind: 'local', name: LOCAL, instance_id: null }, pending: null },
  local: { name: LOCAL, remote_access: 'off', slug: 'max' },
  desktop: { version: '3.2.7', update: { phase: 'current', latest: null, channel: 'stable', skippedVersion: null, interactive: false } },
  remote_auxiliary: remote ? 'disabled_incomplete' : 'local',
});

function frame(name: string, title: string, lang: Lang, opts: {
  remote?: boolean; via?: 'direct' | 'other'; path?: Path; instance?: string; width?: number; version?: string;
} = {}): FrameSpec {
  const { remote = true, via = 'direct', path = 'ipv6', instance = REMOTE, width = 1200, version = '3.2.7' } = opts;
  const row = <DesktopAccountRowView
    state={projection(remote, instance)}
    onPresent={() => {}}
    localUpdater={remote ? null : <VersionBadge openUpward size="row" />}
    instanceVersion={remote ? <InstanceVersionChipView name={instance} version={version} attention={false} size="row" /> : undefined}
  />;
  const home = homeFactsApi({ model: true, push: true, computerUse: true, chatApps: true, paired: true });
  return {
    name,
    title,
    width,
    height: 800,
    status: 'shipped',
    route: '/',
    wait: 300,
    fixtures: workbenchFixtures({
      ...agentsApi(),
      ...home,
      '/api/config': { ...home['/api/config'], language: lang },
      '/api/session': { remote: false },
      '/api/version': { current: version, latest: version, has_update: false, error: null },
    }, {
      desktopShell: true,
      // The desktop app only injects its direct bridge on remote instance pages.
      ...(remote ? {
        nativeShell: { direct: 3, directPreference: 2, directMeasure: 1 },
        nativeDirectStatus: { preferred: 'direct', sequence: 3, closure: 0, path },
      } : {}),
      stream: [handshake(via)],
    }),
    render: () => (
      <Routes>
        <Route element={<AppShell footer={({ tools }) => <AppShellFooter tools={tools} divided>{row}</AppShellFooter>} />}>
          <Route path="/" element={<Workbench />} />
        </Route>
      </Routes>
    ),
  };
}

const designFrames = frames([
  frame('direct-zh', '桌面应用连 milly，走 IPv4/IPv6 直连：实例名旁「直连」', 'zh'),
  frame('relay-zh', '桌面应用连 milly，经直连入口走中继：「中继」，从不称为直连', 'zh', { path: 'relay' }),
  frame('tunnel-zh', '桌面应用连 milly，走 Cloudflare 隧道：不显示标签，不留空位', 'zh', { via: 'other' }),
  frame('local-zh', '桌面应用在本机实例：不显示标签', 'zh', { remote: false, via: 'other' }),
  frame('long-name-zh', '超长实例名＋直连 · 窄窗口 880：名字截断，标签与版本号不挤压', 'zh', { instance: LONG, width: 880 }),
  frame('direct-en', 'Desktop on milly over a direct address: "Direct"', 'en'),
  frame('relay-en', 'Desktop on milly over the relay: "Relay"', 'en', { path: 'relay' }),
  frame('prerelease-zh', '预发布版本＋直连：实例名、标签与版本号都完整', 'zh', { version: '3.2.15rc45' }),
  frame('prerelease-en', 'A prerelease version: the name and the tag stay whole, the version is cut', 'en', { version: '3.2.15rc45' }),
  frame('prerelease-long-name-en', 'A long name beside a prerelease version: the name keeps about 40 px', 'en', { instance: LONG, version: '3.2.15rc45' }),
]);

export default designFrames;
