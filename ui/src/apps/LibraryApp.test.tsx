/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const dockState: {
  order: string[];
  pins: { session_id: string; title_snapshot: string; pinned_at: string }[];
  builtinIds?: string[];
  dock: ReturnType<typeof vi.fn>;
  undock: ReturnType<typeof vi.fn>;
  unpin: ReturnType<typeof vi.fn>;
  setOrder: ReturnType<typeof vi.fn>;
} = {
  order: ['files', 'terminal', 'editor', 'library'],
  pins: [],
  builtinIds: undefined,
  dock: vi.fn(() => Promise.resolve()),
  undock: vi.fn(() => Promise.resolve()),
  unpin: vi.fn(() => Promise.resolve()),
  setOrder: vi.fn(() => Promise.resolve()),
};
const authState = {
  capabilities: { can_manage_instance: true },
};
let modelHubEnabled: boolean | null = true;
const launchAppSpy = vi.fn(() => Promise.resolve('fallback'));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../context/DockContext', () => ({
  useDock: () => dockState,
}));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authState,
}));
vi.mock('@/components/settings/models/useModelHubCapability', () => ({
  useModelHubCapability: () => modelHubEnabled,
}));
vi.mock('./useAppLaunch', () => ({
  useAppLaunch: () => launchAppSpy,
}));
vi.mock('../components/useShowPages', () => ({
  useShowPages: () => ({ pages: [], loading: false, error: null, refresh: vi.fn() }),
}));
vi.mock('../components/ShowPagesPage', () => ({
  ShowPagesView: () => <div data-testid="show-pages-view" />,
}));

import { LibraryApp } from './LibraryApp';

beforeEach(() => {
  dockState.order = ['files', 'terminal', 'editor', 'library'];
  dockState.pins = [];
  dockState.builtinIds = undefined;
  authState.capabilities = { can_manage_instance: true };
  modelHubEnabled = true;
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('LibraryApp Model Hub integration', () => {
  it('lists Model Hub as an undocked built-in app that can be opened and pinned to the Dock', async () => {
    const user = userEvent.setup();
    render(<LibraryApp />);

    // Apps count includes all 5 built-ins (4 docked + Model Hub undocked).
    expect(screen.getByRole('button', { name: /library\.tab\.apps/ }).textContent).toContain('5');
    const row = screen.getByText('apps.modelHub.label').closest('[role="button"]');
    expect(row).toBeTruthy();

    // Clicking the Pin button inside the Model Hub row docks it.
    const pinButton = row!.querySelector('button');
    expect(pinButton?.textContent).toContain('library.apps.dock');
    await user.click(pinButton!);
    expect(dockState.dock).toHaveBeenCalledWith('models');

    // Clicking the Model Hub row itself launches the standalone app.
    await user.click(row!);
    expect(launchAppSpy).toHaveBeenCalledWith({ appId: 'models' }, 'activate');
  });

  it('offers Unpin when Model Hub is already docked', async () => {
    const user = userEvent.setup();
    dockState.order = ['files', 'terminal', 'editor', 'library', 'models'];
    render(<LibraryApp />);

    const row = screen.getByText('apps.modelHub.label').closest('[role="button"]');
    expect(row).toBeTruthy();
    const unpinButton = Array.from(row!.querySelectorAll('button')).find((button) =>
      button.textContent?.includes('library.apps.undock'),
    );
    expect(unpinButton).toBeTruthy();

    await user.click(unpinButton!);
    expect(dockState.undock).toHaveBeenCalledWith('models');
  });

  it('hides Model Hub from App Library when disabled or unauthorized', () => {
    modelHubEnabled = false;
    const { rerender } = render(<LibraryApp />);
    expect(screen.queryByText('apps.modelHub.label')).toBeNull();
    expect(screen.getByRole('button', { name: /library\.tab\.apps/ }).textContent).toContain('4');

    modelHubEnabled = true;
    authState.capabilities = { can_manage_instance: false };
    rerender(<LibraryApp />);
    expect(screen.queryByText('apps.modelHub.label')).toBeNull();
    expect(screen.getByRole('button', { name: /library\.tab\.apps/ }).textContent).toContain('4');
  });

  it('uses authoritative DockProvider builtinIds so a transient /api/config failure never hides a docked Model Hub row', () => {
    modelHubEnabled = false;
    dockState.order = ['files', 'terminal', 'editor', 'library', 'models'];
    dockState.builtinIds = ['files', 'terminal', 'editor', 'library', 'models'];

    render(<LibraryApp />);
    expect(screen.getByText('apps.modelHub.label')).toBeTruthy();
    expect(screen.getByRole('button', { name: /library\.tab\.apps/ }).textContent).toContain('5');
  });
});
