// Proposed: every member of an Avibe connects his own iPhone's Apple Health to it. What differs from the
// frames of mobile-app/disclosures: the sheet before he connects says where it goes, which kinds, and one
// sentence on who can read it (the rest behind the details button); the account row then says which Avibe
// it is synced to. The sheet is native: kit/ios-consent-sheets.tsx draws the stand-in; the account page is
// the shipped one. Both languages: `npm run design:shot -- mobile-app/members-health --lang en`.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { AccountPage, AccountSheetPage } from '@/mobile/MobileOnboarding';
import type { MobileInstance } from '@/mobile/bridge';

import { frames } from '../../frame';
import { AppleHealthSheet } from '../../kit/ios-consent-sheets';
import { NativeSheet } from '../../kit/mobile-instance-sheet';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { homeFactsApi, workbenchFixtures } from '../workbench/fixtures';
import { account, noop, personal, signedInSession } from './fixtures';

// A family's Avibe, and a member of it with his iPhone.
const family: MobileInstance = {
  ...personal,
  id: 'family',
  name: 'Zhou Family',
  host: 'zhou-family-app.avibe.bot',
  url: 'https://zhou-family-app.avibe.bot',
  relationship: 'shared',
  owner_email: 'Zhou Min',
};
const session = signedInSession([family], family.id);

const pageFixtures = { bots: [], api: { '/api/session': { remote: true, authenticated: true, email: account.email } } };
const homeFixtures = workbenchFixtures({
  ...agentsApi,
  ...homeFactsApi({ model: true, push: false, computerUse: true, chatApps: true, paired: true }),
  '/api/session': { remote: true, authenticated: true, email: account.email },
  '/api/config': { ...settingsConfig, language: undefined },
}, { ...mainRunningFixtures, nativeShell: { ...IOS_APP_CAPABILITIES, instancePresentation: 1 }, nativeInstanceName: family.name });

type Health = Parameters<typeof AccountPage>[0]['health'];
const accountPage = (health: Health) => (
  <AccountPage
    session={session}
    busy={false}
    locked={false}
    errorKey={null}
    licenses={false}
    showCurrent
    onBack={noop}
    onSwitch={noop}
    onLogout={noop}
    onLicenses={noop}
    onAccountData={noop}
    health={health}
  />
);
const accountSheet = (health: Health) => () => (
  <NativeSheet>
    <AccountSheetPage
      session={session}
      busy={false}
      locked={false}
      errorKey={null}
      licenses
      onClose={noop}
      onBack={noop}
      onSwitch={noop}
      onLogout={noop}
      onLicenses={noop}
      onAccountData={noop}
      onSwitchInstance={noop}
      health={health}
    />
  </NativeSheet>
);

/** The sheet with its one sentence, in the frame's language. `everybody`: the sentence without "other",
 *  which is true for the owner as well, so one sheet serves both. */
function Sheet({ everybody = false }: { everybody?: boolean }) {
  const en = useTranslation().i18n.language.startsWith('en');
  const told = en
    ? `The owner and ${everybody ? '' : 'the other '}members of this Avibe can read this through its partners, and it may go to the AI services it uses.`
    // Each phrase stays whole when the sentence breaks.
    : [`这台 Avibe 的所有者和${everybody ? '' : '其他'}成员，`, '都能通过伙伴', '读到这些数据，', '也可能交给', '它用的 AI 服务。'].map((phrase) => (
      <span key={phrase} className="inline-block">{phrase}</span>
    ));
  return <AppleHealthSheet instance={family.name} origin={family.url} told={told} underneath={accountPage({ syncedTo: null, onOpen: noop })} />;
}

const frame = (name: string, title: string, render: () => ReactNode, home = false) => ({
  name,
  title,
  ...IPHONE_17_PRO,
  status: 'proposed' as const,
  ...(home ? { route: '/', fixtures: homeFixtures } : { fixtures: pageFixtures }),
  render,
});

const designFrames = frames([
  frame('sheet', 'App · 成员连接之前：同步到哪一台、哪几类数据、一句话说谁能读到；其余在 ⓘ 后面', () => <Sheet />),
  frame('sheet-everybody', 'App · 同一页，那句话去掉「其他」：对主人也成立，主人和成员用同一页', () => <Sheet everybody />),
  frame('row-on', 'App · 账号页 ·「Apple 健康」一行：已同步到哪一台', accountSheet({ syncedTo: family.name, onOpen: noop }), true),
  frame('row-off', 'App · 账号页 ·「Apple 健康」一行：未连接', accountSheet({ syncedTo: null, onOpen: noop }), true),
]);

export default designFrames;
