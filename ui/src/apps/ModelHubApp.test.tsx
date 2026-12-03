/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import { StandaloneAppTabContext } from '@/context/StandaloneAppTabContext';
import { WindowManagerContext, type WindowManagerValue } from '@/context/WindowManagerContext';

const authState = {
  provisional: false,
  capabilities: { can_manage_instance: true },
};
let modelHubEnabled: boolean | null = true;
let isDesktop = false;
let nativeAppWindow = false;

const loadSurfaceCopySpy = vi.fn(() => Promise.resolve());
const requestNativeWindowCloseSpy = vi.fn(() => true);
const settingsModelsPageSpy = vi.fn((props: { windowed?: boolean; onBeforeNavigate?: () => void }) => (
  <div data-testid="settings-models-page" data-windowed={String(Boolean(props.windowed))}>
    SettingsModelsPage
  </div>
));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authState,
}));
vi.mock('@/components/settings/models/useModelHubCapability', () => ({
  useModelHubCapability: () => modelHubEnabled,
}));
vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => isDesktop,
}));
vi.mock('@/lib/desktopShell', () => ({
  isNativeAppWindow: () => nativeAppWindow,
}));
vi.mock('./appLaunchProtocol', () => ({
  requestNativeWindowClose: () => requestNativeWindowCloseSpy(),
}));
vi.mock('@/i18n/surfaceCopy', () => ({
  withCopy: <T,>(surface: string, load: () => Promise<T>) =>
    Promise.all([load(), loadSurfaceCopySpy(surface)]).then(([mod]) => mod),
}));
vi.mock('../components/settings/models/SettingsModelsPage', () => ({
  SettingsModelsPage: (props: { windowed?: boolean; onBeforeNavigate?: () => void }) =>
    settingsModelsPageSpy(props),
}));

import { ModelHubApp } from './ModelHubApp';

beforeEach(() => {
  authState.provisional = false;
  authState.capabilities = { can_manage_instance: true };
  modelHubEnabled = true;
  isDesktop = false;
  nativeAppWindow = false;
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('ModelHubApp', () => {
  it('loads settings surface copy and renders SettingsModelsPage with MobileAppHeader on mobile route', async () => {
    render(
      <MemoryRouter initialEntries={['/apps/models']}>
        <Routes>
          <Route path="/apps/models" element={<ModelHubApp />} />
        </Routes>
      </MemoryRouter>,
    );

    const page = await screen.findByTestId('settings-models-page');
    expect(page.getAttribute('data-windowed')).toBe('false');
    expect(loadSurfaceCopySpy).toHaveBeenCalledWith('settings');
    expect(screen.getByText('apps.modelHub.label')).toBeTruthy();
  });

  it('omits MobileAppHeader in standalone tab mode and passes windowed=false to SettingsModelsPage', async () => {
    render(
      <MemoryRouter initialEntries={['/apps/models?standalone=1']}>
        <StandaloneAppTabContext.Provider value>
          <Routes>
            <Route path="/apps/models" element={<ModelHubApp windowed windowId="route-models" />} />
          </Routes>
        </StandaloneAppTabContext.Provider>
      </MemoryRouter>,
    );

    const page = await screen.findByTestId('settings-models-page');
    expect(page.getAttribute('data-windowed')).toBe('false');
    expect(screen.queryByRole('button', { name: 'common.back' })).toBeNull();
  });

  it('redirects route visits to / and never renders SettingsModelsPage when Model Hub is disabled', async () => {
    modelHubEnabled = false;

    render(
      <MemoryRouter initialEntries={['/apps/models']}>
        <Routes>
          <Route path="/" element={<div data-testid="home">Home</div>} />
          <Route path="/apps/models" element={<ModelHubApp />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('home')).toBeTruthy();
    expect(settingsModelsPageSpy).not.toHaveBeenCalled();
  });

  it('closes a restored desktop workbench window when unauthorized or disabled', async () => {
    isDesktop = true;
    authState.capabilities = { can_manage_instance: false };
    const close = vi.fn();
    const wm = { close, minimize: vi.fn() } as unknown as WindowManagerValue;

    render(
      <MemoryRouter initialEntries={['/']}>
        <WindowManagerContext.Provider value={wm}>
          <ModelHubApp windowed windowId="win-42" />
        </WindowManagerContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(close).toHaveBeenCalledWith('win-42'));
    expect(settingsModelsPageSpy).not.toHaveBeenCalled();
  });

  it('waits while capability or authorization is unresolved without mounting SettingsModelsPage', () => {
    modelHubEnabled = null;

    render(
      <MemoryRouter initialEntries={['/apps/models']}>
        <Routes>
          <Route path="/apps/models" element={<ModelHubApp />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.queryByTestId('settings-models-page')).toBeNull();
    expect(settingsModelsPageSpy).not.toHaveBeenCalled();
  });

  it('closes a native desktop app window when denied instead of navigating to the workbench', async () => {
    nativeAppWindow = true;
    modelHubEnabled = false;

    render(
      <MemoryRouter initialEntries={['/apps/models?standalone=1']}>
        <StandaloneAppTabContext.Provider value>
          <Routes>
            <Route path="/" element={<div data-testid="home">Home</div>} />
            <Route path="/apps/models" element={<ModelHubApp windowed windowId="avibe-app-models" />} />
          </Routes>
        </StandaloneAppTabContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(requestNativeWindowCloseSpy).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('home')).toBeNull();
    expect(settingsModelsPageSpy).not.toHaveBeenCalled();
  });
});
