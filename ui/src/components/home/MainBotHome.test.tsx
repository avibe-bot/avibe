/* @vitest-environment jsdom */

import { type ComponentType } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { preloadableLazy, type PreloadableLazy } from '../../lib/preloadableLazy';

type GuideProps = {
  owner: boolean;
  noModel: boolean;
  name: string;
  onAsk: (ask: string) => void;
};

const mocks = vi.hoisted(() => ({
  loadHomeGuide: vi.fn<() => Promise<ComponentType<GuideProps>>>(),
  reportNativePageReloadReason: vi.fn(),
  api: {
    getVersion: vi.fn(),
  },
  activeLazyHomeGuide: null as PreloadableLazy<GuideProps> | null,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => mocks.api,
}));

vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({
    mainBot: {
      handle: 'main',
      display_name: 'Vibey',
      avatar: null,
      role: '',
      agent_name: 'vibey',
      session_id: 'ses_main',
      builtin: true,
      hide_details: true,
    },
    mainBotUnavailable: null,
    displayName: (bot: { display_name: string }) => bot.display_name,
  }),
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_instance: true },
  }),
}));

vi.mock('../../context/NewSessionSheetContext', () => ({
  useOpenNewSessionSheet: () => undefined,
}));

vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: [] }),
}));

vi.mock('../../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/native')>()),
  reportNativePageReloadReason: mocks.reportNativePageReloadReason,
}));

vi.mock('../../routePages', () => ({
  LazyHomeGuide: Object.assign(
    (props: GuideProps) => mocks.activeLazyHomeGuide!(props),
    {
      preload: () => mocks.activeLazyHomeGuide!.preload(),
      reset: () => mocks.activeLazyHomeGuide!.reset(),
    },
  ),
}));

vi.mock('../workbench/AgentRoutePicker', () => ({
  AgentRoutePicker: () => <div data-testid="route-picker" />,
}));

vi.mock('../workbench/Composer', () => ({
  Composer: () => <div data-testid="home-composer" />,
}));

vi.mock('./HomeAsks', () => ({
  HomeAsks: () => <div data-testid="home-asks" />,
}));

vi.mock('./homeCopy', () => ({
  useHomeAsks: () => [],
}));

vi.mock('./HomeGreeting', () => ({
  HomeGreeting: () => <div data-testid="home-greeting" />,
}));

vi.mock('./useMainBot', () => ({
  useMainBotRoute: () => ({
    agent: null,
    session: null,
    saving: false,
    change: vi.fn(),
  }),
  useNoModel: () => false,
}));

import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { MainBotHome } from './MainBotHome';

const LoadedGuide = () => <div data-testid="home-guide-loaded">Guide ready</div>;
const ThrowingGuide = () => {
  throw new Error('non-chunk render bug');
};

beforeEach(() => {
  mocks.loadHomeGuide.mockReset();
  mocks.reportNativePageReloadReason.mockReset();
  mocks.activeLazyHomeGuide = preloadableLazy(() => mocks.loadHomeGuide());
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('MainBotHome LazyHomeGuide chunk-load recovery', () => {
  it('shows inline localized recovery on chunk load failure and recovers automatically on online event', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.loadHomeGuide
      .mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module: HomeGuide.js'))
      .mockResolvedValueOnce(LoadedGuide);

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toContain('errorBoundary.chunkLoadTitle');
      expect(alert.textContent).toContain('errorBoundary.chunkLoadBody');
      expect(screen.getByRole('button', { name: 'errorBoundary.retry' })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'errorBoundary.reload' })).toBeTruthy();
      expect(screen.getByTestId('home-composer')).toBeTruthy();

      fireEvent(window, new Event('online'));

      expect(await screen.findByTestId('home-guide-loaded')).toBeTruthy();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(mocks.loadHomeGuide).toHaveBeenCalledTimes(2);
    } finally {
      consoleError.mockRestore();
    }
  });

  it('recovers when Retry is clicked after a transient chunk load failure', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.loadHomeGuide
      .mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module: HomeGuide.js'))
      .mockResolvedValueOnce(LoadedGuide);

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      const retryButton = await screen.findByRole('button', { name: 'errorBoundary.retry' });
      fireEvent.click(retryButton);

      expect(await screen.findByTestId('home-guide-loaded')).toBeTruthy();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(mocks.loadHomeGuide).toHaveBeenCalledTimes(2);
    } finally {
      consoleError.mockRestore();
    }
  });

  it('recovers when returning from Settings overlay and supports explicit Reload page action', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    const reload = vi.fn();
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, reload },
    });

    mocks.loadHomeGuide
      .mockRejectedValueOnce(new TypeError('Importing a module script failed.'))
      .mockResolvedValueOnce(LoadedGuide);

    try {
      const view = render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      const reloadButton = await screen.findByRole('button', { name: 'errorBoundary.reload' });
      fireEvent.click(reloadButton);
      expect(mocks.reportNativePageReloadReason).toHaveBeenCalledWith('error_reload');
      expect(reload).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('button', { name: 'errorBoundary.reloading' })).toBeTruthy();

      // Returning from Settings overlay (active false -> true) resets the boundary and retries LazyHomeGuide.
      view.rerender(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value={false}>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );
      view.rerender(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      expect(await screen.findByTestId('home-guide-loaded')).toBeTruthy();
      expect(mocks.loadHomeGuide).toHaveBeenCalledTimes(2);
    } finally {
      Object.defineProperty(window, 'location', {
        configurable: true,
        value: originalLocation,
      });
      consoleError.mockRestore();
    }
  });

  it('keeps non-chunk HomeGuide errors silent while leaving the home usable', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    mocks.loadHomeGuide.mockResolvedValueOnce(ThrowingGuide);

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <RouteSurfaceActiveContext.Provider value>
            <MainBotHome />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>,
      );

      await waitFor(() => expect(mocks.loadHomeGuide).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('alert')).toBeNull();
      expect(screen.getByTestId('home-greeting')).toBeTruthy();
      expect(screen.getByTestId('home-composer')).toBeTruthy();
    } finally {
      consoleError.mockRestore();
    }
  });
});
