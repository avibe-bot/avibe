// What the 现场 frames share: the demo team's Inbox behind them, and the shipped Inbox page with the summary
// as the first thing under its head (a phone shows no page head, so there it is the first thing on the page,
// above the search field).
import type { ReactNode } from 'react';

import { InboxPage } from '@/components/workbench/InboxPage';

import { botList } from '../../kit/board/cases';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { agentsApi, teamInbox } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { vaultApi, vaultFixtures } from '../vault/fixtures';
import { phoneShell } from '../workbench/fixtures';

export const api = {
  ...agentsApi,
  ...vaultApi({ grants: [], requests: [] }),
  '/api/devices/requests/pending': { requests: [], current_device_id: null },
  '/api/config': { ...settingsConfig, language: undefined },
  '/api/session': { remote: true, authenticated: true, email: 'owner@example.com' },
};
export const fixtures = vaultFixtures(api, { bots: botList, botStatus: { ses_pm: 'running' }, inboxSessions: teamInbox, unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3 } });

const top = (node: ReactNode): Patch => ({
  key: 'live',
  find: (root) => root.querySelector('.max-w-4xl > div'),
  place: 'after',
  className: 'contents',
  node,
});

const inbox = (node: ReactNode) => (
  <PatchedScreen patches={[top(node)]}>
    <InboxPage onOpenSearch={() => {}} />
  </PatchedScreen>
);

/** The desktop Inbox with `node` at its top, and anything in `over` drawn over the whole window. */
export const desktopInbox = (node: ReactNode, over?: ReactNode) => () => (
  <div className="relative h-full">
    <DesktopScreen page={inbox(node)} />
    {over}
  </div>
);

/** The phone Inbox with `node` at its top, and anything in `over` drawn over the whole screen. */
export const phoneInbox = (node: ReactNode, over?: ReactNode) => {
  const Phone = phoneShell('/inbox', inbox(node));
  return () => (
    <div className="relative h-full overflow-hidden">
      <Phone />
      {over}
    </div>
  );
};

// Both themes. A frame's status is the owner's word on its light drawing; he has not seen any of them in
// dark (docs/plans/2026-12-20-live-board.md §10, §11).
const base = { themes: ['light', 'dark'] as ('light' | 'dark')[], route: '/inbox', fixtures };
/** A phone frame the owner has approved, on the prototype or on stills (which, and when: the plan's section 11). */
export const P = { ...base, width: 390, height: 844, status: 'approved' as const };
/** A desktop frame he has approved, on stills. */
export const D = { ...base, width: 1440, height: 900, status: 'approved' as const };
/** A desktop and a phone frame he has not approved in this form. */
export const DRAFT = { ...D, status: 'proposed' as const };
export const DRAFT_P = { ...P, status: 'proposed' as const };

/** The full decision card over a desktop window: the shipped dialog scrim, the card centred. */
export const overDesktop = (card: ReactNode) => (
  <div className="absolute inset-0 z-50 grid place-items-center bg-background/70 px-12 py-8 backdrop-blur-sm">
    <div className="flex max-h-full w-full max-w-6xl">{card}</div>
  </div>
);

/** The full decision card on a phone: a sheet that leaves the top of the screen showing. */
export const overPhone = (card: ReactNode) => (
  <div className="absolute inset-0 z-50 bg-background/70 backdrop-blur-sm">
    <div className="absolute inset-x-0 bottom-0 top-11">{card}</div>
  </div>
);
