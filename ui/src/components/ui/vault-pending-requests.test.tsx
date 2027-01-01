/* @vitest-environment jsdom */

// A dialog opened from a pending row outlives that row: the request it answers leaves the list while
// the dialog finishes (a seed-phrase wallet's done screen, a failed restriction's retry), so the
// section keeps the dialog until the user closes it. The Inbox drops a request as soon as a read no
// longer lists it, which is how the dialog would otherwise vanish mid-step.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { VaultRequest } from '@/context/ApiContext';
import enLocale from '@/i18n/en.json';
import zhLocale from '@/i18n/zh.json';
import {
  readVaultPendingRequestsFold,
  VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS,
  writeVaultPendingRequestsFold,
  type VaultPendingRequestsSurface,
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
  VaultApprovalDialog: ({ request, ended }: { request: VaultRequest | null; ended?: boolean }) => (request ? <div role="dialog">{`${ended ? 'ended' : 'approve'}:${request.id}`}</div> : null),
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

const section = (surface: VaultPendingRequestsSurface, requests: VaultRequest[]) => (
  <MemoryRouter><VaultPendingRequests surface={surface} requests={requests} onSettled={vi.fn()} /></MemoryRouter>
);

it('defaults to folded in Inbox and unfolded on Vaults when nothing is stored', () => {
  const pending = [request('vrq_a', 'access'), request('vrq_b', 'sign')];

  const inbox = render(section('inbox', pending));
  const inboxToggle = screen.getByRole('button', { name: 'vaults.requests.expand' });
  expect(inboxToggle.getAttribute('aria-expanded')).toBe('false');
  expect(inboxToggle.textContent).toContain('2');
  expect(screen.queryByText('VRQ_A')).toBeNull();
  inbox.unmount();

  render(section('vaults', pending));
  const vaultsToggle = screen.getByRole('button', { name: 'vaults.requests.collapse' });
  expect(vaultsToggle.getAttribute('aria-expanded')).toBe('true');
  expect(vaultsToggle.textContent).toContain('2');
  expect(screen.getByText('VRQ_A')).toBeTruthy();
  expect(screen.getByText('VRQ_B')).toBeTruthy();
});

it.each(['inbox', 'vaults'] as const)('%s stays folded across reload for the same requests and unfolds on a new request (live and after reload)', (surface) => {
  const first = request('vrq_1', 'access');
  const second = request('vrq_2', 'sign');
  const third = request('vrq_3', 'access');
  const fourth = request('vrq_4', 'delete');
  const fifth = request('vrq_5', 'provision');

  const view = render(section(surface, [first, second]));
  // Ensure we fold explicitly on both surfaces so seenIds = [vrq_1, vrq_2] is recorded.
  if (surface === 'inbox') {
    fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.expand' }));
  }
  const collapseBtn = screen.getByRole('button', { name: 'vaults.requests.collapse' });
  fireEvent.click(collapseBtn);
  expect(collapseBtn.getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_1')).toBeNull();

  // Reload with the same requests (or a subset): stays folded.
  view.unmount();
  const sameReload = render(section(surface, [first, second]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_1')).toBeNull();
  sameReload.rerender(section(surface, [first]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');

  // New request arrives live: automatically unfolds and updates count.
  sameReload.rerender(section(surface, [first, second, third]));
  const liveUnfolded = screen.getByRole('button', { name: 'vaults.requests.collapse' });
  expect(liveUnfolded.getAttribute('aria-expanded')).toBe('true');
  expect(liveUnfolded.textContent).toContain('3');
  const listId = liveUnfolded.getAttribute('aria-controls');
  expect(listId).toBeTruthy();
  expect(document.getElementById(listId!)?.textContent).toContain('VRQ_3');

  // Folding again holds for [vrq_1, vrq_2, vrq_3] until the next unseen request arrives.
  fireEvent.click(liveUnfolded);
  expect(liveUnfolded.getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_3')).toBeNull();
  sameReload.unmount();

  const stillFolded = render(section(surface, [first, second, third]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  stillFolded.unmount();

  // New request arrives while the page was closed (after reload): mounts unfolded.
  const arrivedWhileClosed = render(section(surface, [first, second, third, fourth]));
  const reloadUnfolded = screen.getByRole('button', { name: 'vaults.requests.collapse' });
  expect(reloadUnfolded.getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_4')).toBeTruthy();

  // Fold again, then verify a fifth request unfolds it again.
  fireEvent.click(reloadUnfolded);
  expect(reloadUnfolded.getAttribute('aria-expanded')).toBe('false');
  arrivedWhileClosed.rerender(section(surface, [first, second, third, fourth, fifth]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_5')).toBeTruthy();
});

it('auto-unfolds Inbox on a live new request even on first visit with nothing stored, and stays open after that request leaves', () => {
  const first = request('vrq_init', 'access');
  const second = request('vrq_arrived', 'sign');

  const view = render(section('inbox', [first]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_INIT')).toBeNull();

  view.rerender(section('inbox', [first, second]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_ARRIVED')).toBeTruthy();

  // Approving/expiring the triggering request does not snap the remaining row shut (live or after reload).
  view.rerender(section('inbox', [first]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_INIT')).toBeTruthy();

  view.unmount();
  render(section('inbox', [first]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_INIT')).toBeTruthy();
});

it('retains the open state after a new request unfolds a previously folded section and then leaves', () => {
  const first = request('vrq_a', 'access');
  const second = request('vrq_b', 'sign');
  const third = request('vrq_c', 'access');

  // Fold on [A, B], let C arrive (auto-unfolds), then drop C so only [A, B] remain.
  const view = render(section('vaults', [first, second]));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.collapse' }));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');

  view.rerender(section('vaults', [first, second, third]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');

  view.rerender(section('vaults', [first, second]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_A')).toBeTruthy();

  view.unmount();
  render(section('vaults', [first, second]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_A')).toBeTruthy();
});

it('keeps the Inbox first-visit baseline across an empty-list gap so a later arrival unfolds', () => {
  const initial = request('vrq_initial', 'access');
  const later = request('vrq_later', 'sign');

  const { rerender } = render(section('inbox', [initial]));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');

  rerender(section('inbox', []));
  expect(screen.queryByRole('button')).toBeNull();

  rerender(section('inbox', [later]));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_LATER')).toBeTruthy();
});

it('keeps Inbox and Vaults fold state independent', () => {
  const pending = [request('vrq_shared', 'access')];

  // Unfold Inbox by hand: Vaults stays on its own key.
  const inbox = render(section('inbox', pending));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.expand' }));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  inbox.unmount();

  // Fold Vaults by hand: Inbox must remain unfolded when mounted again.
  const vaults = render(section('vaults', pending));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.collapse' }));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  vaults.unmount();

  const inboxAgain = render(section('inbox', pending));
  expect(screen.getByRole('button', { name: 'vaults.requests.collapse' }).getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByText('VRQ_SHARED')).toBeTruthy();
  inboxAgain.unmount();

  render(section('vaults', pending));
  expect(screen.getByRole('button', { name: 'vaults.requests.expand' }).getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByText('VRQ_SHARED')).toBeNull();
});

it('degrades to each surface default when storage is corrupt or throws', () => {
  window.localStorage.setItem(VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.inbox, 'not-json');
  window.localStorage.setItem(VAULT_PENDING_REQUESTS_FOLD_STORAGE_KEYS.vaults, JSON.stringify({ state: 'folded', seenIds: 'bad' }));
  expect(readVaultPendingRequestsFold('inbox')).toBeNull();
  expect(readVaultPendingRequestsFold('vaults')).toBeNull();

  const broken = {
    getItem: () => { throw new Error('blocked'); },
    setItem: () => { throw new Error('blocked'); },
  };
  expect(readVaultPendingRequestsFold('inbox', broken)).toBeNull();
  expect(() => writeVaultPendingRequestsFold('vaults', { state: 'folded', seenIds: ['vrq_1'] }, broken)).not.toThrow();
});

it.each([
  ['an approval', request('vrq_use', 'access'), 'vaults.requests.review', 'approve:vrq_use'],
  ['a value to provide', request('vrq_new', 'provision'), 'vaults.requests.provideAction', 'provide:vrq_new'],
])('keeps %s open after its request leaves the list', (_label, pending, button, dialog) => {
  const { rerender } = render(section('vaults', [pending]));
  fireEvent.click(screen.getByRole('button', { name: button }));
  expect(screen.getByRole('dialog').textContent).toBe(dialog);

  rerender(section('vaults', []));
  expect(screen.getByRole('dialog').textContent).toBe(dialog);
});

it('draws nothing while nothing is listed, open or to open', () => {
  const { container } = render(section('inbox', []));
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
  render(section('vaults', [pending]));
  expect(screen.getByText(name)).toBeTruthy();
  expect(screen.getByText('vaults.requests.sign')).toBeTruthy();
  expect(Boolean(screen.queryByText('vaults.protected'))).toBe(isProtected);
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.review' }));
  expect(screen.getByRole('dialog').textContent).toBe('approve:vrq_btc');
});

it.each([
  ['signed on another device', { ok: true, request: { id: 'vrq_s', status: 'approved' } }, 'ended:vrq_s'],
  ['gone', { ok: false, code: 'request_not_found' }, 'ended:vrq_s'],
  ['only past the end of a short list', { ok: true, request: { id: 'vrq_s', status: 'pending' } }, 'approve:vrq_s'],
  ['not readable just now', { ok: false }, 'approve:vrq_s'],
])('tells an open dialog what became of a request that left the list: %s', async (_label, reply, said) => {
  mockApi.getVaultRequest.mockReset().mockResolvedValue(reply);
  const view = render(section('vaults', [request('vrq_s', 'sign')]));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.review' }));
  view.rerender(section('vaults', [request('vrq_s', 'sign')]));
  expect(mockApi.getVaultRequest).not.toHaveBeenCalled();
  view.rerender(section('vaults', []));
  await waitFor(() => expect(mockApi.getVaultRequest).toHaveBeenCalledWith('vrq_s', expect.anything()));
  await new Promise((done) => setTimeout(done, 0));
  await waitFor(() => expect(screen.getByRole('dialog').textContent).toBe(said));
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
        surface="vaults"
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

it('renders pending device alarm and reminder rows alongside vault rows and invokes device.openRequest on iOS', async () => {
  mockShowToast.mockReset();
  const deviceRequests = [
    {
      id: 'dreq_alarm_1',
      operation: 'alarm.create' as const,
      kind: 'alarm' as const,
      title: 'Avibe 闹钟测试',
      fire_at: '2099-12-07T04:40:00Z',
      time_zone: 'Asia/Shanghai',
      device_id: 'dev_1',
      device_name: 'iPhone 17 Pro',
      state: 'waiting_for_device' as const,
      created_at: '2026-12-07T04:28:00Z',
      expires_at: '2099-12-07T04:40:00Z',
      session: {
        id: 'ses_main',
        title: '奶酪包',
        label: '奶酪包',
        platform: 'avibe',
        scope_kind: 'bot',
        is_workbench: true,
      },
    },
    {
      id: 'dreq_rem_1',
      operation: 'reminder.create' as const,
      kind: 'reminder' as const,
      title: 'Avibe 提醒测试',
      fire_at: '2099-12-07T04:35:00Z',
      time_zone: 'Asia/Shanghai',
      device_id: 'dev_1',
      device_name: 'iPhone 17 Pro',
      state: 'waiting_for_user' as const,
      created_at: '2026-12-07T04:27:00Z',
      expires_at: '2099-12-07T04:35:00Z',
      session: null,
    },
  ];

  // Desktop / browser without deviceOpenRequest capability shows confirm-on-device hint, not Confirm button.
  const desktopView = render(
    <MemoryRouter>
      <VaultPendingRequests
        surface="vaults"
        requests={[request('vrq_mix', 'access')]}
        deviceRequests={deviceRequests}
        onSettled={vi.fn()}
      />
    </MemoryRouter>,
  );
  expect(screen.getByText('Avibe 闹钟测试')).toBeTruthy();
  expect(screen.getByText('Avibe 提醒测试')).toBeTruthy();
  expect(screen.getByText('VRQ_MIX')).toBeTruthy();
  expect(screen.getByText('3')).toBeTruthy();
  expect(screen.getAllByText('vaults.requests.deviceConfirmOn')).toHaveLength(2);
  expect(screen.queryByRole('button', { name: 'vaults.requests.deviceConfirm' })).toBeNull();
  desktopView.unmount();

  const otherPhoneRequest = {
    id: 'dreq_other_1',
    operation: 'alarm.create' as const,
    kind: 'alarm' as const,
    title: '另一台手机闹钟',
    fire_at: '2099-12-07T05:00:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_other',
    device_name: 'iPhone 15',
    state: 'waiting_for_device' as const,
    created_at: '2026-12-07T04:29:00Z',
    expires_at: '2099-12-07T05:00:00Z',
    session: null,
  };

  // iOS shell advertising deviceOpenRequest:1 renders View buttons only for requests targeting
  // the current linked device_id, and retains the confirm-on-device hint for other iPhones.
  const callMock = vi.fn().mockResolvedValue({ opened: true });
  const prevNative = (window as unknown as { avibeNative?: unknown }).avibeNative;
  (window as unknown as { avibeNative?: unknown }).avibeNative = {
    contract: 1,
    platform: 'ios',
    shellVersion: '1.0',
    capabilities: { deviceOpenRequest: 1 },
    call: callMock,
    on: () => () => {},
  };
  const onOpened = vi.fn();
  try {
    render(
      <MemoryRouter>
        <VaultPendingRequests
          surface="vaults"
          requests={[]}
          deviceRequests={[...deviceRequests, otherPhoneRequest]}
          currentDeviceId="dev_1"
          onSettled={vi.fn()}
          onDeviceRequestOpened={onOpened}
        />
      </MemoryRouter>,
    );
    const viewButtons = screen.getAllByRole('button', { name: 'vaults.requests.deviceConfirm' });
    expect(viewButtons).toHaveLength(2);
    expect(screen.getAllByText('vaults.requests.deviceConfirmOn')).toHaveLength(1);
    fireEvent.click(viewButtons[0]);
    await waitFor(() => expect(callMock).toHaveBeenCalledWith('device.openRequest', { requestId: 'dreq_alarm_1' }));
    await waitFor(() => expect(onOpened).toHaveBeenCalledTimes(1));
  } finally {
    if (prevNative === undefined) delete (window as unknown as { avibeNative?: unknown }).avibeNative;
    else (window as unknown as { avibeNative?: unknown }).avibeNative = prevNative;
  }
});

it('marks temporary provision requests with the duration chip on Inbox and Vaults without changing ordinary rows', () => {
  const tempReq: VaultRequest = {
    ...request('vrq_temp', 'provision'),
    secret_name: 'STAGING_TOKEN',
    temporary: true,
    temporary_minutes: 30,
  };
  const ordinaryReq: VaultRequest = {
    ...request('vrq_plain', 'provision'),
    secret_name: 'PLAIN_TOKEN',
  };

  const vaults = render(section('vaults', [tempReq, ordinaryReq]));
  expect(screen.getAllByText('vaults.requests.provision')).toHaveLength(2);
  expect(screen.getAllByText('vaults.requests.tempDuration')).toHaveLength(1);
  expect(screen.queryByText('vaults.protected')).toBeNull();
  vaults.unmount();

  render(section('inbox', [tempReq, ordinaryReq]));
  fireEvent.click(screen.getByRole('button', { name: 'vaults.requests.expand' }));
  expect(screen.getAllByText('vaults.requests.provision')).toHaveLength(2);
  expect(screen.getAllByText('vaults.requests.tempDuration')).toHaveLength(1);
});

it('handles device.openRequest reasons: removes row on not_pending, retries on transient/old-app/error without stacking, and keeps other-device hint separate', async () => {
  expect(enLocale.vaults.requests.deviceOpenNotPending).toBe('This request was already handled or has expired.');
  expect(zhLocale.vaults.requests.deviceOpenNotPending).toBe('这条请求已处理或已过期。');
  expect(enLocale.vaults.requests.deviceOpenRetry).toBe("Couldn't open it. Tap again.");
  expect(zhLocale.vaults.requests.deviceOpenRetry).toBe('没能打开，请再点一次。');

  const deviceRequest = {
    id: 'dreq_rem_42',
    operation: 'reminder.create' as const,
    kind: 'reminder' as const,
    title: '买牛奶',
    fire_at: '2099-12-07T04:35:00Z',
    time_zone: 'Asia/Shanghai',
    device_id: 'dev_1',
    device_name: 'iPhone 17 Pro',
    state: 'waiting_for_user' as const,
    created_at: '2026-12-07T04:27:00Z',
    expires_at: '2099-12-07T04:35:00Z',
    session: null,
  };
  const otherPhoneRequest = {
    ...deviceRequest,
    id: 'dreq_other_42',
    title: '另一台手机提醒',
    device_id: 'dev_other',
    device_name: 'iPhone 15',
  };

  const callMock = vi.fn();
  const prevNative = (window as unknown as { avibeNative?: unknown }).avibeNative;
  (window as unknown as { avibeNative?: unknown }).avibeNative = {
    contract: 1,
    platform: 'ios',
    shellVersion: '1.0',
    capabilities: { deviceOpenRequest: 1 },
    call: callMock,
    on: () => () => {},
  };

  const onOpened = vi.fn();
  const onNotPending = vi.fn();
  mockShowToast.mockReset();

  try {
    render(
      <MemoryRouter>
        <VaultPendingRequests
          surface="vaults"
          requests={[]}
          deviceRequests={[deviceRequest, otherPhoneRequest]}
          currentDeviceId="dev_1"
          onSettled={vi.fn()}
          onDeviceRequestOpened={onOpened}
          onDeviceRequestNotPending={onNotPending}
        />
      </MemoryRouter>,
    );

    // Other phone keeps confirm-on-device text and no View button.
    expect(screen.getByText('vaults.requests.deviceConfirmOn')).toBeTruthy();
    const viewButton = screen.getByRole('button', { name: 'vaults.requests.deviceConfirm' });

    // Every transient reason, older App { opened: false } without reason, and bridge error (null):
    // show retry sentence with row-scoped replaceKey, never deviceOpenUnavailable, and keep the row.
    const transientResponses: Array<() => Promise<unknown>> = [
      () => Promise.resolve({ opened: false, reason: 'busy' }),
      () => Promise.resolve({ opened: false, reason: 'covered' }),
      () => Promise.resolve({ opened: false, reason: 'link_unavailable' }),
      () => Promise.resolve({ opened: false, reason: 'retry_later' }),
      () => Promise.resolve({ opened: false }),
      () => Promise.reject(new Error('forbidden')),
    ];
    for (const makeResponse of transientResponses) {
      mockShowToast.mockReset();
      callMock.mockImplementationOnce(makeResponse);
      fireEvent.click(viewButton);
      await waitFor(() =>
        expect(mockShowToast).toHaveBeenCalledWith(
          'vaults.requests.deviceOpenRetry',
          'warning',
          undefined,
          { replaceKey: 'device-open-request:dreq_rem_42' },
        ),
      );
      expect(onOpened).not.toHaveBeenCalled();
      expect(onNotPending).not.toHaveBeenCalled();
    }

    // not_pending: show handled/expired sentence with same replaceKey and remove the row.
    mockShowToast.mockReset();
    callMock.mockResolvedValueOnce({ opened: false, reason: 'not_pending' });
    fireEvent.click(viewButton);
    await waitFor(() =>
      expect(mockShowToast).toHaveBeenCalledWith(
        'vaults.requests.deviceOpenNotPending',
        'warning',
        undefined,
        { replaceKey: 'device-open-request:dreq_rem_42' },
      ),
    );
    expect(onNotPending).toHaveBeenCalledWith('dreq_rem_42');
    expect(onOpened).not.toHaveBeenCalled();

    // opened: true -> calls onOpened and shows no toast.
    mockShowToast.mockReset();
    callMock.mockResolvedValueOnce({ opened: true });
    fireEvent.click(viewButton);
    await waitFor(() => expect(onOpened).toHaveBeenCalledTimes(1));
    expect(mockShowToast).not.toHaveBeenCalled();
  } finally {
    if (prevNative === undefined) delete (window as unknown as { avibeNative?: unknown }).avibeNative;
    else (window as unknown as { avibeNative?: unknown }).avibeNative = prevNative;
  }
});
