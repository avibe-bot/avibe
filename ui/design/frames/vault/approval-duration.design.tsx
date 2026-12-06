// The access approval's "Agent access duration" control with each of its four choices selected
// (one-time, 5 min, 30 min, 1 hour), at the narrowest phone width (360), a common phone width (390)
// and the desktop dialog, in both languages (`design:shot -- --lang en`). The four labels must fit
// the segmented control on one line at 360.
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { accessRequest, pendingRequestsUnfoldedStorage, vaultApi, vaultFixtures } from './fixtures';

// The shell adopts the instance's saved language, so the en capture needs the config to say en.
const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const fixtures = vaultFixtures({
  ...vaultApi({ grants: [], requests: [accessRequest] }),
  '/api/config': { ...settingsConfig, language: isEn ? 'en' : 'zh' },
}, { storage: pendingRequestsUnfoldedStorage });
const review = 'role=button[name="{t:vaults.requests.review}"]';
const choice = (index: number) => `role=radiogroup[name="{t:vaults.approval.grantDuration}"] >> role=radio >> nth=${index}`;

const durations = [
  { name: 'one-time', label: '仅一次' },
  { name: '5m', label: '5 分钟' },
  { name: '30m', label: '30 分钟' },
  { name: '1h', label: '1 小时' },
];
const sizes = [
  { name: 'phone-360', width: 360, height: 800, render: phoneShell('/vaults', <VaultsPage />) },
  { name: 'phone-390', width: 390, height: 844, render: phoneShell('/vaults', <VaultsPage />) },
  { name: 'desktop', width: 1192, height: 900, render: consolePage(<VaultsPage />) },
];

const designFrames = frames(
  sizes.flatMap(({ name: size, width, height, render }) =>
    durations.map(({ name, label }, index) => ({
      name: `${size}-${name}`,
      title: `审批 · Agent 授权时长选「${label}」· ${size}`,
      width,
      height,
      status: 'shipped' as const,
      route: '/vaults',
      fixtures,
      click: [review, choice(index)],
      render,
    })),
  ),
);

export default designFrames;
