/** @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../i18n/en.json';
import type { ShowPage } from '../lib/showPagesStore';
import { ShowPagesView } from './ShowPagesPage';

const counters = vi.hoisted(() => ({
  avatarRenders: 0,
  copyHrefCalls: 0,
}));

vi.mock('../apps/showPageAvatarTile', () => ({
  ShowPageAvatarTile: ({ sessionId }: { sessionId: string }) => {
    counters.avatarRenders += 1;
    return <span data-testid={`avatar-${sessionId}`} />;
  },
}));

vi.mock('../lib/utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/utils')>();
  return {
    ...actual,
    copyTextToClipboard: vi.fn(() => Promise.resolve()),
  };
});

const dockState = vi.hoisted(() => ({
  canEdit: true as boolean | undefined,
  isPinned: () => false,
  pin: vi.fn(),
  unpin: vi.fn(),
}));

vi.mock('../context/DockContext', () => ({
  useDock: () => dockState,
}));

const windowManager = vi.hoisted(() => ({
  windows: [] as never[],
  setParams: vi.fn(),
  setTitle: vi.fn(),
}));

vi.mock('../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../context/WindowManagerContext')>()),
  useWindowManager: () => windowManager,
}));

vi.mock('./workbench/ShowPageSharingSettings', () => ({
  ShowPageSharingSettings: () => null,
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const makePage = (index: number): ShowPage => ({
  session_id: `ses-${index}`,
  visibility: index % 4 === 0 ? 'public' : 'private',
  access_mode: index % 4 === 0 ? 'public' : 'private',
  access_revision: 0,
  can_manage: true,
  can_publish_public: true,
  title: `Show Page ${index}`,
  platform: 'web',
  agent: 'codex',
  path: `/tmp/show/ses-${index}`,
  icon_version: null,
  active_url: `/show/ses-${index}/`,
  private_url: `/show/ses-${index}/`,
  public_url: index % 4 === 0 ? `https://example.test/show/ses-${index}` : null,
  url_available: true,
  share_id: `share-${index}`,
  offline: false,
  offline_at: null,
  created_at: '2026-08-17T00:00:00Z',
  updated_at: '2026-08-18T00:00:00Z',
});

const allPages = Array.from({ length: 225 }, (_, i) => makePage(i));
const stableSetOffline = vi.fn();
const stableRename = vi.fn(() => Promise.resolve());
const stableUploadIcon = vi.fn(() => Promise.resolve());
const stableReload = vi.fn();
const stableOpenApp = vi.fn();

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'], now: Date.UTC(2026, 7, 18, 1, 0, 0) });
  counters.avatarRenders = 0;
  counters.copyHrefCalls = 0;
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('ShowPagesView scale & render isolation', () => {
  it('progressively slices 225 Show Pages, searches the full dataset, and re-renders O(1) rows on expand, copy, and timer ticks', async () => {
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={allPages}
            loading={false}
            loaded
            busyId={null}
            setOffline={stableSetOffline}
            rename={stableRename}
            uploadIcon={stableUploadIcon}
            reload={stableReload}
            onOpenApp={stableOpenApp}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );

    // Initial mount renders 60 rows instead of all 225.
    expect(counters.avatarRenders).toBe(60);
    expect(screen.queryByText('Show Page 59')).toBeTruthy();
    expect(screen.queryByText('Show Page 60')).toBeNull();

    // 1. With no row expanded, a 60s timer tick triggers 0 row re-renders.
    counters.avatarRenders = 0;
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(counters.avatarRenders).toBe(0);

    // 2. Expanding row 0 re-renders only row 0 (1 avatar in header + 1 avatar in expanded IconEditor = 2).
    counters.avatarRenders = 0;
    const detailButtons = screen.getAllByRole('button', { name: 'Details' });
    fireEvent.click(detailButtons[0]);
    expect(counters.avatarRenders).toBe(2);

    // 3. While row 0 is expanded, a 60s timer tick re-renders ONLY row 0 (IconEditor stays memoized, so 1 header avatar).
    counters.avatarRenders = 0;
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(counters.avatarRenders).toBe(1);

    // 4. Copying link on expanded row 0 re-renders ONLY row 0 (and IconEditor stays memoized, so 1 header avatar).
    counters.avatarRenders = 0;
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
    });
    expect(counters.avatarRenders).toBe(1);

    // 5. Switching expansion from row 0 to row 1 re-renders only row 0 (collapsing: 1) and row 1 (expanding: 2).
    counters.avatarRenders = 0;
    fireEvent.click(detailButtons[1]);
    expect(counters.avatarRenders).toBe(3);

    // 6. Clicking Load More appends 60 more rows without re-rendering the existing 60 rows.
    counters.avatarRenders = 0;
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    expect(screen.queryByText('Show Page 119')).toBeTruthy();
    expect(screen.queryByText('Show Page 120')).toBeNull();
    expect(counters.avatarRenders).toBe(60);

    // 7. Search searches the full 225-page dataset and finds page #220 immediately.
    const searchInput = screen.getByPlaceholderText('Search pages…');
    fireEvent.change(searchInput, { target: { value: 'Show Page 220' } });
    expect(screen.getByText('Show Page 220')).toBeTruthy();
  });

  it('keeps O(1) ShowPageRow re-renders when parent rerenders with fresh inline callback closures', () => {
    const view = render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={allPages}
            loading={false}
            loaded
            busyId={null}
            setOffline={() => undefined}
            rename={() => Promise.resolve()}
            uploadIcon={() => Promise.resolve()}
            reload={() => undefined}
            onOpenApp={() => undefined}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );

    expect(counters.avatarRenders).toBe(60);

    // Rerender with brand-new inline callbacks AND a single updated page (row 5).
    counters.avatarRenders = 0;
    const nextPages = [...allPages];
    nextPages[5] = { ...nextPages[5], title: 'Updated Show Page 5' };
    view.rerender(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={nextPages}
            loading={false}
            loaded
            busyId={null}
            setOffline={() => undefined}
            rename={() => Promise.resolve()}
            uploadIcon={() => Promise.resolve()}
            reload={() => undefined}
            onOpenApp={() => undefined}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );

    // Only the 1 updated row re-renders despite fresh parent closures.
    expect(counters.avatarRenders).toBe(1);
    expect(screen.getByText('Updated Show Page 5')).toBeTruthy();
  });
});
