/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { useDock } from './DockContext';
import { DockProvider } from './DockProvider';

const authState = {
  capabilities: { can_manage_instance: true },
};
let modelHubEnabled: boolean | null = true;

const apiMock = {
  getDock: vi.fn(),
  setDockOrder: vi.fn(),
  pinDockShowPage: vi.fn(),
  unpinDockShowPage: vi.fn(),
};

vi.mock('./ApiContext', () => ({
  useApi: () => apiMock,
}));
vi.mock('./InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authState,
}));
vi.mock('@/components/settings/models/useModelHubCapability', () => ({
  useModelHubCapability: () => modelHubEnabled,
}));

const Probe: React.FC = () => {
  const { order, dock, undock } = useDock();
  return (
    <div>
      <div data-testid="order">{order.join(',')}</div>
      <button type="button" onClick={() => void dock('models')}>
        dock-models
      </button>
      <button type="button" onClick={() => void undock('models')}>
        undock-models
      </button>
    </div>
  );
};

beforeEach(() => {
  authState.capabilities = { can_manage_instance: true };
  modelHubEnabled = true;
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('DockProvider Model Hub gating and pinning', () => {
  it('seeds default Dock without models, and allows Owner with Model Hub enabled to pin/unpin it', async () => {
    const user = userEvent.setup();
    apiMock.getDock.mockResolvedValue({
      ok: true,
      dock: { order: ['files', 'terminal', 'editor', 'library'], pins: [] },
    });
    apiMock.setDockOrder.mockImplementation(async (order: string[]) => ({
      ok: true,
      dock: { order, pins: [] },
    }));

    render(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );

    expect(screen.getByTestId('order').textContent).toBe('files,terminal,editor,library');

    await user.click(screen.getByRole('button', { name: 'dock-models' }));
    await waitFor(() =>
      expect(apiMock.setDockOrder).toHaveBeenCalledWith(
        ['files', 'terminal', 'editor', 'library', 'models'],
        ['files', 'terminal', 'editor', 'library', 'models'],
      ),
    );
    expect(screen.getByTestId('order').textContent).toBe('files,terminal,editor,library,models');

    await user.click(screen.getByRole('button', { name: 'undock-models' }));
    await waitFor(() =>
      expect(apiMock.setDockOrder).toHaveBeenLastCalledWith(
        ['files', 'terminal', 'editor', 'library'],
        ['files', 'terminal', 'editor', 'library', 'models'],
      ),
    );
    expect(screen.getByTestId('order').textContent).toBe('files,terminal,editor,library');
  });

  it('hides models from visible order when Model Hub is disabled or unauthorized, then restores when capability resolves', async () => {
    apiMock.getDock.mockResolvedValue({
      ok: true,
      dock: { order: ['files', 'models', 'library'], pins: [] },
    });

    modelHubEnabled = null;
    const { rerender } = render(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );

    await waitFor(() => expect(screen.getByTestId('order').textContent).toBe('files,library'));

    // Once capability resolves true, the preserved models entry appears without losing it.
    modelHubEnabled = true;
    rerender(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );
    expect(screen.getByTestId('order').textContent).toBe('files,models,library');

    // Non-owner hides models again.
    authState.capabilities = { can_manage_instance: false };
    rerender(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );
    expect(screen.getByTestId('order').textContent).toBe('files,library');
  });

  it('recovers authoritative server builtins after a transient /api/config failure and stale_order rejection', async () => {
    const user = userEvent.setup();
    // Simulate transient /api/config failure settling capability to false and
    // an initial offline getDock failure.
    modelHubEnabled = false;
    apiMock.getDock
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({
        ok: true,
        dock: { order: ['files', 'terminal', 'editor', 'library'], pins: [] },
        builtins: ['files', 'terminal', 'editor', 'library', 'models'],
      });
    apiMock.setDockOrder
      .mockResolvedValueOnce({ ok: false, error: 'stale_order' })
      .mockImplementationOnce(async (order: string[]) => ({
        ok: true,
        dock: { order, pins: [] },
        builtins: ['files', 'terminal', 'editor', 'library', 'models'],
      }));

    render(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );

    // First write fails stale_order with the 4-builtin fallback, triggering getDock recovery.
    await user.click(screen.getByRole('button', { name: 'dock-models' }));
    await waitFor(() => expect(apiMock.getDock).toHaveBeenCalledTimes(2));

    // Next write uses the recovered 5-builtin baseline and succeeds without page reload.
    await user.click(screen.getByRole('button', { name: 'dock-models' }));
    await waitFor(() =>
      expect(apiMock.setDockOrder).toHaveBeenLastCalledWith(
        ['files', 'terminal', 'editor', 'library', 'models'],
        ['files', 'terminal', 'editor', 'library', 'models'],
      ),
    );
    expect(screen.getByTestId('order').textContent).toBe('files,terminal,editor,library,models');
  });
});
