/* @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { FolderTree, Grid2x2, Inbox, LayoutGrid } from 'lucide-react';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { MobileBrandHeader, type ShellNavItem } from '../MobileChrome';
import { WorkbenchMobileTabBar } from '../WorkbenchMobileTabBar';
import { ProjectPicker } from '../workbench/ProjectPicker';
import { HomeAsks } from './HomeAsks';
import { useHomeAsks } from './homeCopy';
import { HomeGreeting } from './HomeGreeting';
import { HomeGuide } from './HomeGuide';
import { HomeLayout } from './HomeLayout';

const translations: Record<'en' | 'zh', Record<string, unknown>> = { en, zh };
let currentLang: 'en' | 'zh' = 'en';

function lookup(lang: 'en' | 'zh', key: string, values?: Record<string, unknown>): string {
  const parts = key.split('.');
  let cur: unknown = translations[lang];
  for (const part of parts) {
    if (cur && typeof cur === 'object' && part in (cur as Record<string, unknown>)) {
      cur = (cur as Record<string, unknown>)[part];
    } else {
      return key;
    }
  }
  if (typeof cur !== 'string') return key;
  if (!values) return cur;
  return cur.replace(/\{\{(\w+)\}\}/g, (_, k) => String(values[k] ?? ''));
}

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => lookup(currentLang, key, values),
    i18n: { language: currentLang },
  }),
}));

vi.mock('../../lib/useAuthAccount', () => ({
  useAuthAccount: () => ({
    email: null,
    signingOut: false,
    signOut: vi.fn(),
  }),
}));

vi.mock('../../lib/useNativeInstanceName', () => ({
  useNativeInstanceName: () => null,
}));

vi.mock('./useHomePreferences', () => ({
  useHomePreferences: () => ({
    preferences: { setup_not_needed: [], setup_hidden_until: null, hide_asks: false },
    loaded: true,
    update: vi.fn(),
  }),
}));

vi.mock('./useSetupGaps', () => ({
  useSetupGaps: () => ({ pending: [], loaded: true }),
}));

const botsDisabled: BotsState = {
  enabled: false,
  canManage: false,
  bots: [],
  loaded: true,
  listed: true,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: () => undefined,
  botForAgent: () => undefined,
  botForHandle: () => undefined,
  displayName: (bot) => bot.display_name,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => true,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

const emptyInbox: InboxState = {
  feed: [],
  unreadBySession: {},
  unreadSessions: 0,
  totalUnread: 0,
  loaded: true,
  error: null,
  refresh: async () => undefined,
  markRead: () => undefined,
  markUnread: () => undefined,
  forgetSession: () => undefined,
};

function accessibleName(element: HTMLElement): string {
  const ariaLabel = element.getAttribute('aria-label');
  if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();
  const labelledBy = element.getAttribute('aria-labelledby');
  if (labelledBy) {
    const joined = labelledBy
      .split(/\s+/)
      .map((id) => document.getElementById(id)?.textContent?.trim() ?? '')
      .filter(Boolean)
      .join(' ');
    if (joined) return joined;
  }
  const text = (element.textContent ?? '').replace(/\s+/g, ' ').trim();
  if (text) return text;
  const imgAlt = element.querySelector('img[alt]')?.getAttribute('alt')?.trim();
  return imgAlt ?? '';
}

function RealHomeAsks() {
  const asks = useHomeAsks({ member: true, project: 'Workspace' });
  return <HomeAsks asks={asks} quiet={false} onAsk={() => undefined} />;
}

function renderPhoneWorkbench(lang: 'en' | 'zh') {
  currentLang = lang;
  const items: ShellNavItem[] = [
    { to: '/inbox', label: lookup(lang, 'nav.inbox'), icon: Inbox },
    { to: '/projects', label: lookup(lang, 'nav.workbench'), icon: FolderTree },
    { to: '/agents', label: lookup(lang, 'nav.capabilities'), icon: LayoutGrid },
    { label: lookup(lang, 'nav.apps'), icon: Grid2x2, onClick: () => undefined },
  ];
  return render(
    <MemoryRouter initialEntries={['/']}>
      <InstanceAuthorizationContext.Provider
        value={{
          role: 'owner',
          capabilities: capabilitiesFor('owner'),
          loaded: true,
          refresh: async () => undefined,
        }}
      >
        <BotsContext.Provider value={botsDisabled}>
          <WorkbenchInboxContext.Provider value={emptyInbox}>
            <MobileBrandHeader />
            <main>
              <HomeLayout>
                <HomeGreeting bot={null} name="" introduce={false} />
                <HomeGuide owner={false} noModel={false} name="" onAsk={() => undefined} />
                <RealHomeAsks />
                <ProjectPicker
                  projects={[
                    { id: 'proj_1', display_name: 'Workspace', folder_path: '/tmp/ws', session_count: 1 },
                  ]}
                  targetId="proj_1"
                  onSelect={() => undefined}
                  onNewProject={() => undefined}
                />
              </HomeLayout>
            </main>
            <WorkbenchMobileTabBar items={items} onNewSession={() => undefined} />
          </WorkbenchInboxContext.Provider>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </MemoryRouter>,
  );
}

describe('phone Workbench accessible names', () => {
  afterEach(() => {
    cleanup();
  });

  it.each([
    { lang: 'en' as const, centerName: 'New chat', projectName: 'New project', visibleProjectLabel: 'New' },
    { lang: 'zh' as const, centerName: '新建会话', projectName: '新建项目', visibleProjectLabel: '新项目' },
  ])('gives every tappable element a unique accessible name ($lang)', ({
    lang,
    centerName,
    projectName,
    visibleProjectLabel,
  }) => {
    const { container } = renderPhoneWorkbench(lang);

    const centerPlus = screen.getByRole('button', { name: centerName });
    expect(centerPlus.dataset.testid).toBe('mobile-tab-bar-new-chat');

    const newProjectBtn = screen.getByRole('button', { name: projectName });
    expect(newProjectBtn.textContent?.trim()).toBe(visibleProjectLabel);

    const tappables = Array.from(
      container.querySelectorAll<HTMLElement>('button, a[href], [role="button"], [role="link"]'),
    );
    expect(tappables.length).toBeGreaterThanOrEqual(6);

    const seen = new Map<string, HTMLElement>();
    const duplicates: string[] = [];
    for (const el of tappables) {
      const name = accessibleName(el);
      expect(name.length).toBeGreaterThan(0);
      if (seen.has(name)) {
        duplicates.push(name);
      } else {
        seen.set(name, el);
      }
    }
    expect(duplicates).toEqual([]);
  });
});
