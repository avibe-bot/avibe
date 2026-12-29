/** @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../i18n/en.json';
import type { ShowPage } from '../lib/showPagesStore';
import { ShowPagesView } from './ShowPagesPage';

const dockState = vi.hoisted(() => ({
  canEdit: true as boolean | undefined,
  isPinned: () => false,
  pin: vi.fn(),
  unpin: vi.fn(),
}));

vi.mock('../context/DockContext', () => ({
  useDock: () => dockState,
}));

vi.mock('../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../context/WindowManagerContext')>()),
  useWindowManager: () => ({
    windows: [],
    setParams: vi.fn(),
    setTitle: vi.fn(),
  }),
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

const page = (offline: boolean): ShowPage => ({
  session_id: 'ses-1',
  visibility: offline ? 'offline' : 'private',
  access_mode: 'private',
  access_revision: 0,
  can_manage: true,
  can_publish_public: true,
  title: 'Demo page',
  platform: 'web',
  agent: 'codex',
  path: '/tmp/show/ses-1',
  icon_version: null,
  active_url: offline ? null : '/show/ses-1/',
  private_url: '/show/ses-1/',
  public_url: null,
  url_available: true,
  share_id: 'stable-link',
  offline,
  offline_at: offline ? '2026-08-18T00:00:00Z' : null,
  created_at: '2026-08-17T00:00:00Z',
  updated_at: '2026-08-18T00:00:00Z',
});

const renderView = (offline: boolean, setOffline: ReturnType<typeof vi.fn>) => render(
  <MemoryRouter>
    <I18nextProvider i18n={i18n}>
      <ShowPagesView
        pages={[page(offline)]}
        loading={false}
        loaded
        busyId={null}
        setOffline={setOffline}
        rename={vi.fn()}
        uploadIcon={vi.fn()}
        reload={vi.fn()}
      />
    </I18nextProvider>
  </MemoryRouter>,
);

afterEach(() => {
  cleanup();
  dockState.canEdit = true;
  dockState.pin.mockReset();
  dockState.unpin.mockReset();
});

describe('ShowPagesView availability control', () => {
  it('treats an enabled switch as online and turning it off as going offline', () => {
    const setOffline = vi.fn();
    renderView(false, setOffline);
    fireEvent.click(screen.getByRole('button', { name: 'Details' }));

    const toggle = screen.getByRole('switch', { name: 'Page online' });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('This page is online. Turn it off to stop serving it.')).toBeTruthy();
    fireEvent.click(toggle);

    expect(setOffline).toHaveBeenCalledWith(page(false), true);
  });

  it('treats a disabled switch as offline and turning it on as restoring access', () => {
    const setOffline = vi.fn();
    renderView(true, setOffline);
    fireEvent.click(screen.getByRole('button', { name: 'Details' }));

    const toggle = screen.getByRole('switch', { name: 'Page online' });
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.getByText('This page is offline. Turn it on to restore access.')).toBeTruthy();
    fireEvent.click(toggle);

    expect(setOffline).toHaveBeenCalledWith(page(true), false);
  });

  it('uses localized removedAssistant only when a removed Show Page has no binding snapshot', () => {
    const withSnapshot: ShowPage = {
      ...page(false),
      session_id: 'ses-snap',
      title: 'Snapshot page',
      agent: '旧版代码助手',
      agent_display_state: 'removed',
    };
    const withoutSnapshot: ShowPage = {
      ...page(false),
      session_id: 'ses-nosnap',
      title: 'Missing snapshot page',
      agent: null,
      agent_display_state: 'removed',
    };
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={[withSnapshot, withoutSnapshot]}
            loading={false}
            loaded
            busyId={null}
            setOffline={vi.fn()}
            rename={vi.fn()}
            uploadIcon={vi.fn()}
            reload={vi.fn()}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText(/旧版代码助手/)).toBeTruthy();
    expect(screen.getByText(/Removed assistant/)).toBeTruthy();
  });

  it('renders Show Pages read-only when Dock editing and page management are unavailable', () => {
    dockState.canEdit = false;
    const readOnlyPage: ShowPage = {
      ...page(false),
      can_manage: false,
      can_publish_public: false,
    };
    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={[readOnlyPage]}
            loading={false}
            loaded
            busyId={null}
            setOffline={vi.fn()}
            rename={vi.fn()}
            uploadIcon={vi.fn()}
            reload={vi.fn()}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );

    expect(screen.getByText('Demo page')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Add to App/i })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Details' }));
    expect(screen.queryByRole('button', { name: 'Rename' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Upload icon/i })).toBeNull();
    expect(screen.queryByRole('switch', { name: 'Page online' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Copy' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Open' })).toBeTruthy();
    expect(screen.getByText('ses-1')).toBeTruthy();
  });

  it('shows loading before the first answer, loadErrorInitial with retry on initial failure, and keeps rows on stale error', () => {
    const reload = vi.fn();
    const { rerender } = render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={[]}
            loading
            loaded={false}
            error={false}
            busyId={null}
            setOffline={vi.fn()}
            rename={vi.fn()}
            uploadIcon={vi.fn()}
            reload={reload}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText(en.common.loading)).toBeTruthy();
    expect(screen.queryByText(en.showPages.empty)).toBeNull();

    rerender(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={[]}
            loading={false}
            loaded={false}
            error
            busyId={null}
            setOffline={vi.fn()}
            rename={vi.fn()}
            uploadIcon={vi.fn()}
            reload={reload}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );
    expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial);
    expect(screen.queryByText(en.showPages.empty)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    expect(reload).toHaveBeenCalledTimes(1);

    rerender(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ShowPagesView
            pages={[page(false)]}
            loading={false}
            loaded
            error
            busyId={null}
            setOffline={vi.fn()}
            rename={vi.fn()}
            uploadIcon={vi.fn()}
            reload={reload}
          />
        </I18nextProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText('Demo page')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain(en.waits.loadError);
  });
});
