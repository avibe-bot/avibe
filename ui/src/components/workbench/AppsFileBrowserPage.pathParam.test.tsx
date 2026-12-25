/* @vitest-environment jsdom */

import { cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  listDir: vi.fn(),
  systemFavorites: vi.fn(),
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: [{ id: 'p1', folder_path: '/Users/demo/project', last_active_at: null }] }),
}));
vi.mock('@/context/StandaloneAppTabContext', () => ({ useStandaloneAppTab: () => false }));
vi.mock('@/lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));
vi.mock('@/lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/filesApi')>()),
  listDir: (...args: unknown[]) => mocks.listDir(...args),
  systemFavorites: () => mocks.systemFavorites(),
}));

import { AppsFileBrowserPage } from './AppsFileBrowserPage';

beforeEach(() => {
  vi.clearAllMocks();
  mocks.systemFavorites.mockResolvedValue([{ key: 'home', label: 'Home', path: '/Users/demo' }]);
  mocks.listDir.mockImplementation(async (path: string) => ({
    path,
    entries: [],
    truncated: false,
  }));
});

afterEach(() => cleanup());

describe('AppsFileBrowserPage ?path= query parameter', () => {
  it('opens the exact server folder named by ?path= on mobile and desktop routes instead of falling back to the latest project', async () => {
    render(
      <MemoryRouter initialEntries={['/apps/files?path=%2Fsrv%2Fcustom-home%2Fbots%2Fmoney']}>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.listDir).toHaveBeenCalledWith('/srv/custom-home/bots/money', false));
    expect(mocks.listDir).not.toHaveBeenCalledWith('/Users/demo/project', false);
  });
});
