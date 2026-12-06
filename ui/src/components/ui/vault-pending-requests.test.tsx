/* @vitest-environment jsdom */

// A dialog opened from a pending row outlives that row: the request it answers leaves the list while
// the dialog finishes (a seed-phrase wallet's done screen, a failed restriction's retry), so the
// section keeps the dialog until the user closes it. The Inbox drops a request as soon as a read no
// longer lists it, which is how the dialog would otherwise vanish mid-step.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { VaultRequest } from '@/context/ApiContext';
import {
  readVaultPendingRequestsOpen,
  VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY,
  writeVaultPendingRequestsOpen,
} from '@/lib/vaultPendingRequests';

import { LazyVaultApprovalDialog } from './vault-approval-dialog-lazy';
import { VaultPendingRequests } from './vault-pending-requests';
import { LazyVaultSecretDialog } from './vault-secret-dialog-lazy';

const mockApi = vi.hoisted(() => ({
  getVaultRequest: vi.fn(),
}));
const mockShowToast = vi.hoisted(() => vi.fn());

vi.mock('@/context/ApiContext', async (original) => ({ ...await original<typeof import('@/context/ApiContext')>(), useApi: () => mockApi }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: mockShowToast }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('./vault-approval-dialog', () => ({
  VaultApprovalDialog: ({ request }: { request: VaultRequest | null }) => (request ? <div role="dialog">{`approve:${request.id}`}</div> : null),
}));
vi.mock('./vault-secret-dialog', () => ({
  VaultSecretDialog: ({ request }: { request: VaultRequest }) => <div role="dialog">{`provide:${request.id}`}</div>,
}));

beforeAll(async () => {
  await Promise.all([LazyVaultApprovalDialog.preload(), LazyVaultSecretDialog.preload()]);
});
afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

const request = (id: string, type: string) =>
  ({ id, request_type: type, secret_name: id.toUpperCase(), card: { request_type: type }, session: null }) as unknown as VaultRequest;

it('starts folded by default, toggles on header click, and remembers the choice', () => {
  const first = request('vrq_first', 'access');
  const second = request('vrq_second', 'sign');
  const view = (requests: VaultRequest[]) => (
    <MemoryRouter><VaultPendingRequests requests={requests} onSettled={vi.fn()} /></MemoryRouter>
  );

  const rendered = render(view([first, second]));
  const toggle = screen.getByRole('button', { name: 'vaults.requests.expand' });
  expect(toggle.getAttribute('aria-expanded')).toBe('false');
  expect(toggle.textContent).toContain('2');
  expect(screen.queryByText('VRQ_FIRST')).toBeNull();
  expect(screen.queryByRole('button', { name: 'vaults.requests.review' })).toBeNull();

  // Unfold: rows appear and the choice is persisted.
  fireEvent.click(toggle);
  expect(toggle.getAttribute('aria-expanded')).toBe('true');
  expect(toggle.getAttribute('aria-label')).toBe('vaults.requests.collapse');
  expect(window.localStorage.getItem(VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY)).toBe('true');
  const listId = toggle.getAttribute('aria-controls');
  expect(listId).toBeTruthy();
  expect(document.getElementById(listId!)?.textContent).toContain('VRQ_FIRST');
  expect(screen.getByText('VRQ_SECOND')).toBeTruthy();

  // Remounting resumes the unfolded state from storage.
  rendered.unmount();
  const remounted = render(view([first, second]));
  const openToggle = screen.getByRole('button', { name: 'vaults.requests.collapse' });
  expect(openToggle.getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_FIRST')).toBeTruthy();

  // Folding again hides the rows and persists the folded state.
  fireEvent.click(openToggle);
  expect(openToggle.getAttribute('aria-expanded')).toBe('false');
  expect(window.localStorage.getItem(VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY)).toBe('false');
  expect(screen.queryByText('VRQ_FIRST')).toBeNull();

  remounted.unmount();
  render(view([first, second]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_FIRST')).toBeNull();
});

it('stays folded and updates the count when a new request arrives', () => {
  const first = request('vrq_one', 'access');
  const second = request('vrq_two', 'sign');
  const view = (requests: VaultRequest[]) => (
    <MemoryRouter><VaultPendingRequests requests={requests} onSettled={vi.fn()} /></MemoryRouter>
  );

  const { rerender } = render(view([first]));
  const toggle = screen.getByRole('button', { name: 'vaults.requests.expand' });
  expect(toggle.getAttribute('aria-expanded')).toBe('false');
  expect(toggle.textContent).toContain('1');

  rerender(view([first, second]));
  expect(toggle.getAttribute('aria-expanded')).toBe('false');
  expect(toggle.textContent).toContain('2');
  expect(screen.queryByText('VRQ_ONE')).toBeNull();
  expect(screen.queryByText('VRQ_TWO')).toBeNull();
});

it('falls back to folded when storage is corrupt or throws', () => {
  window.localStorage.setItem(VAULT_PENDING_REQUESTS_OPEN_STORAGE_KEY, 'maybe');
  expect(readVaultPendingRequestsOpen()).toBe(false);

  const broken = {
    getItem: () => { throw new Error('blocked'); },
    setItem: () => { throw new Error('blocked'); },
  };
  expect(readVaultPendingRequestsOpen(broken)).toBe(false);
  expect(() => writeVaultPendingRequestsOpen(true, broken)).not.toThrow();
});

it.each([
  ['an approval', request('vrq_use', 'access'), 'vaults.requests.review', 'approve:vrq_use'],
  ['a value to provide', request('vrq_new', 'provision'), 'vaults.request.provide', 'provide:vrq_new'],
])('keeps %s open after its request leaves the list', (_label, pending, button, dialog) => {
  const view = (requests: VaultRequest[]) => (
    <MemoryRouter><VaultPendingRequests requests={requests} onSettled={vi.fn()} /></MemoryRouter>
  );
  const { rerender } = render(view([pending]));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.expand' }));
  fireEvent.click(screen.getByRole('button', { name: button }));
  expect(screen.getByRole('dialog').textContent).toBe(dialog);

  rerender(view([]));
  expect(screen.getByRole('dialog').textContent).toBe(dialog);
});

it('draws nothing while nothing is listed, open or to open', () => {
  const { container } = render(<MemoryRouter><VaultPendingRequests requests={[]} onSettled={vi.fn()} /></MemoryRouter>);
  expect(container.innerHTML).toBe('');
});

// A new Bitcoin request is listed as a proof-free summary (no card): it names its key and tier like a
// Taproot row when the server sends them, keeps the generic line when the name is withheld, and is
// still read in full before anything is decided (the dialog's own read; vault-approval-dialog.test).
const summary = (secret_name: string | null, protection: 'protected' | null) => ({
  id: 'vrq_btc', request_type: 'sign', status: 'pending', created_at: '2026-11-16T00:00:00Z', decided_at: null, expires_at: null,
  secret_name, protection, requester: null, delivery: null, message_id: null, card: null, session: null,
}) as unknown as VaultRequest;

it.each([
  ['its key and the Protected chip', summary('R9_PROT_KEY', 'protected'), 'R9_PROT_KEY', true],
  ['the generic line when the name is withheld, still Protected', summary(null, 'protected'), 'vaults.requests.detailsOnReview', true],
  ['its key without a chip on a standard key', summary('STD_KEY', null), 'STD_KEY', false],
])('a summary row shows %s', (_label, pending, name, isProtected) => {
  render(<MemoryRouter><VaultPendingRequests requests={[pending]} onSettled={vi.fn()} /></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.expand' }));
  expect(screen.getByText(name)).toBeTruthy();
  expect(screen.getByText('vaults.requests.sign')).toBeTruthy();
  expect(Boolean(screen.queryByText('vaults.protected'))).toBe(isProtected);
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.review' }));
  expect(screen.getByRole('dialog').textContent).toBe('approve:vrq_btc');
});

it('keeps a focused hand-off unconsumed if loading its lazy dialog fails', async () => {
  mockShowToast.mockReset();
  mockApi.getVaultRequest.mockResolvedValue({ request: { ...request('vrq_handoff', 'access'), status: 'pending' } });
  const preloadSpy = vi.spyOn(LazyVaultApprovalDialog, 'preload')
    .mockRejectedValue(new TypeError('Failed to fetch dynamically imported module'));
  const onFocusRequestOpened = vi.fn();

  render(
    <MemoryRouter>
      <VaultPendingRequests
        requests={[]}
        focusRequestId="vrq_handoff"
        onFocusRequestOpened={onFocusRequestOpened}
        onSettled={vi.fn()}
      />
    </MemoryRouter>,
  );

  await waitFor(() => expect(mockShowToast).toHaveBeenCalledWith('errorBoundary.chunkLoadBody', 'error'));
  expect(onFocusRequestOpened).not.toHaveBeenCalled();
  preloadSpy.mockRestore();
});
