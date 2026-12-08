/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { useDock } from './DockContext';
import { DockProvider } from './DockProvider';

const authState: {
  capabilities: {
    can_manage_instance: boolean;
    can_use_files?: boolean;
    can_use_terminal?: boolean;
    can_use_show_pages?: boolean;
  };
} = {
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
  const { order, builtinIds, canEdit, dock, undock, setOrder, unpin } = useDock();
  return (
    <div>
      <div data-testid="order">{order.join(',')}</div>
      <div data-testid="builtins">{(builtinIds ?? []).join(',')}</div>
      <div data-testid="can-edit">{String(canEdit)}</div>
      <button type="button" onClick={() => void dock('models')}>
        dock-models
      </button>
      <button type="button" onClick={() => void undock('models')}>
        undock-models
      </button>
      <button type="button" onClick={() => void setOrder(['terminal', 'files', 'editor', 'library', 'show:ses_1'])}>
        reorder-with-pin
      </button>
      <button type="button" onClick={() => void unpin('ses_1')}>
        unpin-ses-1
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
    expect(screen.getByTestId('builtins').textContent).toBe('files,terminal,editor,library,models');
  });

  it('captures the pin baseline when a reorder is queued even if an unpin is queued right behind it', async () => {
    const user = userEvent.setup();
    let resolveFirstGet!: (value: unknown) => void;
    apiMock.getDock.mockImplementationOnce(
      () => new Promise((resolve) => { resolveFirstGet = resolve; }),
    );
    let resolveReorder!: (value: unknown) => void;
    apiMock.setDockOrder.mockImplementationOnce(
      () => new Promise((resolve) => { resolveReorder = resolve; }),
    );
    apiMock.unpinDockShowPage.mockResolvedValueOnce({
      ok: true,
      dock: { order: ['terminal', 'files', 'editor', 'library'], pins: [] },
      builtins: ['files', 'terminal', 'editor', 'library', 'models'],
    });

    render(
      <DockProvider>
        <Probe />
      </DockProvider>,
    );

    resolveFirstGet({
      ok: true,
      dock: {
        order: ['files', 'terminal', 'editor', 'library', 'show:ses_1'],
        pins: [{ session_id: 'ses_1', title_snapshot: 'One', pinned_at: '2026-01-01T00:00:00Z' }],
      },
      builtins: ['files', 'terminal', 'editor', 'library', 'models'],
    });
    await waitFor(() =>
      expect(screen.getByTestId('order').textContent).toBe('files,terminal,editor,library,show:ses_1'),
    );

    // Queue a reorder, then immediately queue an unpin while the reorder is still in flight.
    await user.click(screen.getByRole('button', { name: 'reorder-with-pin' }));
    await user.click(screen.getByRole('button', { name: 'unpin-ses-1' }));

    await waitFor(() =>
      expect(apiMock.setDockOrder).toHaveBeenCalledWith(
        ['terminal', 'files', 'editor', 'library', 'show:ses_1'],
        ['files', 'terminal', 'editor', 'library', 'models', 'show:ses_1'],
      ),
    );

    resolveReorder({
      ok: true,
      dock: {
        order: ['terminal', 'files', 'editor', 'library', 'show:ses_1'],
        pins: [{ session_id: 'ses_1', title_snapshot: 'One', pinned_at: '2026-01-01T00:00:00Z' }],
      },
      builtins: ['files', 'terminal', 'editor', 'library', 'models'],
    });
    await waitFor(() => expect(apiMock.unpinDockShowPage).toHaveBeenCalledWith('ses_1'));
    expect(screen.getByTestId('order').textContent).toBe('terminal,files,editor,library');
  });

  it('exposes only the read-only Library entry without calling /api/dock when disabled for a Viewer', () => {
    authState.capabilities = {
      can_manage_instance: false,
      can_use_files: false,
      can_use_terminal: false,
      can_use_show_pages: true,
    };

    render(
      <DockProvider enabled={false}>
        <Probe />
      </DockProvider>,
    );

    expect(screen.getByTestId('order').textContent).toBe('library');
    expect(screen.getByTestId('builtins').textContent).toBe('library');
    expect(screen.getByTestId('can-edit').textContent).toBe('false');
    expect(apiMock.getDock).not.toHaveBeenCalled();
  });
});
