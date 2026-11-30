// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { UnsavedChangesProvider } from '../context/UnsavedChangesProvider';
import { useUnsavedChanges } from '../context/useUnsavedChanges';
import { desktopEn as en } from '../i18n/desktop';
import { AccountApp } from './AccountApp';
import { createDesktopSignInAdapter } from './signInAdapter';
import { DesktopClientPresentation } from './useDesktopClient';
import { useAccountClient } from './useAccountClient';
import { DESKTOP_CLIENT_STATE_EVENT, DESKTOP_PRESENT_EVENT, isNewerClientState, presentDesktopClient, type DesktopClientRequest, type DesktopClientState } from './bridge';

function state(generation = 2, revision = 2): DesktopClientState {
  return { version: 1, generation, revision,
    account: { status: 'signed_out', identity: null, email: null, gate: null, methods: [] },
    connection: { status: 'local', committed: { kind: 'local', name: '小麦的 Mac', instance_id: null }, pending: null },
    enrollment: { status: 'unpaired', instance_id: null, error_code: null },
    catalog: { status: 'idle', instances: [] }, local: { name: '小麦的 Mac', remote_access: 'off' },
    desktop: { version: '3.2.6', update: { phase: 'idle', latest: null, channel: 'stable', skippedVersion: null, interactive: false } },
    consent: null, remote_auxiliary: 'local' };
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); window.history.replaceState(null, '', '/'); });
it('AUTH-SETUP-177 ignores unsupported native presentation and consumes a declined unsaved-changes guard', () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  function Content() { useUnsavedChanges('Unsaved fixture'); return <DesktopClientPresentation />; }
  const router = createMemoryRouter([{ path: '/', element: <UnsavedChangesProvider><Content /></UnsavedChangesProvider> }]);
  render(<RouterProvider router={router} />);
  const bad = new CustomEvent(DESKTOP_PRESENT_EVENT, { cancelable: true, detail: { view: 'https://example.test' } });
  window.dispatchEvent(bad); expect(bad.defaultPrevented).toBe(false); expect(confirm).not.toHaveBeenCalled();
  const open = new CustomEvent(DESKTOP_PRESENT_EVENT, { cancelable: true, detail: { view: 'instances' } });
  window.dispatchEvent(open); expect(open.defaultPrevented).toBe(true); expect(confirm).toHaveBeenCalledWith('Unsaved fixture');
});
it('AUTH-SETUP-176 rejects an older native reply after a logout generation, and correlates get_state', async () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state());
  let resolve!: (value: unknown) => void;
  let request!: DesktopClientRequest;
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke: vi.fn((_command, args) => { request = args.request; return new Promise((done) => { resolve = done; }); }) });
  function Probe() { const { state: value } = useAccountClient(); return <p>{value?.generation}</p>; }
  render(<Probe />);
  await waitFor(() => expect(request.action.type).toBe('get_state'));
  expect(request.expected_generation).toBe(2);
  await act(async () => { window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: state(3, 3) })); });
  await act(async () => { resolve({ version: 1, request_id: request.request_id, ok: true, state: state(2, 100) }); });
  expect(screen.getByText('3')).toBeTruthy();
  expect(isNewerClientState(state(2, 100), state(3, 3))).toBe(false);
});

it('AUTH-SETUP-177 only enumerated presentation URLs leave the Workbench', () => {
  const assign = vi.fn();
  const nativeWindow = { top: null as unknown, __AVIBE_DESKTOP_CLIENT_VERSION__: 1, location: { assign } };
  nativeWindow.top = nativeWindow;
  vi.stubGlobal('window', nativeWindow);
  expect(presentDesktopClient('updates')).toBe(true);
  expect(assign).toHaveBeenCalledExactlyOnceWith('avibe://updates');
  assign.mockClear();
  expect(presentDesktopClient('updates', 'native/req 1')).toBe(true);
  expect(assign).toHaveBeenCalledExactlyOnceWith('avibe://desktop/updates?native_request=native%2Freq%201');
  assign.mockClear();
  expect(presentDesktopClient('sign-out')).toBe(true);
  expect(assign).toHaveBeenCalledExactlyOnceWith('avibe://desktop/sign-out');
  assign.mockClear();
  expect(presentDesktopClient('https://example.test' as never)).toBe(false);
  expect(assign).not.toHaveBeenCalled();
  nativeWindow.__AVIBE_DESKTOP_CLIENT_VERSION__ = 2;
  expect(presentDesktopClient('account')).toBe(false);
});

// A4: a query alone cannot authorize automatic logout; only a correlated
// get_state result may reach the account component, and a newer epoch retires it.
it('exposes only a current direct sign-out receipt and clears it on escape', async () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state());
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => ({
    version: 1, request_id: request.request_id, ok: true, state: state(),
    ...(request.action.type === 'get_state' ? { result: { type: 'sign_out_intent', intent_id: 'one-use', generation: 2 } } : {}),
  }));
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  function Probe() {
    const client = useAccountClient();
    const receipt = (client as typeof client & { signOutIntent?: { intent_id: string } | null }).signOutIntent;
    return <><p>{receipt?.intent_id ?? 'none'}</p><button onClick={() => void client.send({ type: 'cancel' })}>Escape</button></>;
  }
  render(<Probe />);
  await screen.findByText('one-use');
  await act(async () => { screen.getByText('Escape').click(); });
  expect(screen.getByText('none')).toBeTruthy();
  await act(async () => { window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: state(3, 3) })); });
  expect(screen.getByText('none')).toBeTruthy();
});

// A5: older producers omit the new display metadata. The actual account hook
// must normalize absence, then accept the native snapshot without inventing
// a relationship from the committed target or an OS hostname.
it('normalizes missing display proof and accepts the current native instance snapshot', async () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state());
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke: vi.fn(async (_command, { request }) => ({
    version: 1, request_id: request.request_id, ok: true, state: state(),
  })) });
  function Probe() {
    const { state: value } = useAccountClient();
    return <p>{String(value?.local.slug)} / {String(value?.current_instance?.relationship ?? value?.current_instance)}</p>;
  }
  render(<Probe />);
  await screen.findByText('null / null');
  const next = {
    ...state(2, 3),
    account: { ...state().account, status: 'signed_in', identity: { id: 'user', email: 'user@example.test' } },
    connection: {
      status: 'remote_connected',
      committed: { kind: 'remote', instance_id: 'shared-id', name: 'shared-slug', canonical_origin: 'https://shared.avibe.bot' },
      pending: null,
    },
    local: { ...state().local, slug: 'registered-slug' },
    current_instance: {
      id: 'shared-id', name: 'shared-slug', host: 'shared.avibe.bot', url: 'https://shared.avibe.bot',
      relationship: 'shared', owner_email: 'owner@example.test', available: true,
    },
  };
  await act(async () => { window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: next })); });
  expect(screen.getByText('registered-slug / shared')).toBeTruthy();
});

it('accepts newer state without setting a page error on stale_generation while preserving sign-in adapter error mapping', async () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state(2, 2));
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'verify_otp') {
      return { version: 1, request_id: request.request_id, ok: false, state: state(3, 3), error: { code: 'stale_generation' } };
    }
    if (request.action.type === 'refresh_instances') {
      return { version: 1, request_id: request.request_id, ok: false, state: state(3, 4), error: { code: 'request_failed' } };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: state(2, 2) };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  let client!: ReturnType<typeof useAccountClient>;
  function Probe() {
    client = useAccountClient();
    return <p>{client.state?.generation} / {client.error ?? 'none'}</p>;
  }
  render(<Probe />);
  await screen.findByText('2 / none');
  const adapter = createDesktopSignInAdapter(client.send, { providers: [], passkey: false });
  await act(async () => {
    await expect(adapter.verifyCode('user@example.test', '123456')).rejects.toMatchObject({ code: 'stale_session' });
  });
  expect(screen.getByText('3 / none')).toBeTruthy();
  await act(async () => { await client.send({ type: 'refresh_instances' }); });
  expect(screen.getByText('3 / request_failed')).toBeTruthy();
});

it.each(['ordinary-home', 'show-handoff'] as const)(
  're-arms automatic post-sign-in return_home once for %s after a native stale refusal', async (destination) => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  const verifying: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
  };
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
  });
  let returnHomeAttempts = 0;
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'verify_otp') {
      return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
    }
    if (request.action.type === 'return_home') {
      returnHomeAttempts += 1;
      if (returnHomeAttempts === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: signedIn(4, 4), error: { code: 'stale_generation' } };
      }
      // A native Show handoff consumes completion without advancing the Runtime
      // generation. The actual Account consumer must not re-arm it again.
      return { version: 1, request_id: request.request_id, ok: true,
        state: destination === 'show-handoff' ? signedIn(4, 4) : signedIn(5, 5) };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: verifying };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
  await waitFor(() => {
    const returnCalls = invoke.mock.calls
      .map(([, { request }]) => request as DesktopClientRequest)
      .filter((request) => request.action.type === 'return_home');
    expect(returnCalls.map((request) => request.expected_generation)).toEqual([3, 4]);
  });
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
});

it('mounting the actual sign-in form only refreshes methods and does not complete a Show handoff', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  const initial = state();
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => ({
    version: 1, request_id: request.request_id, ok: true, state: initial,
  }));
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', initial);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  await waitFor(() => expect(invoke.mock.calls.some(([, { request }]) =>
    request.action.type === 'refresh_sign_in_methods')).toBe(true));
  expect(invoke.mock.calls.every(([, { request }]) =>
    ['get_state', 'refresh_sign_in_methods'].includes(request.action.type))).toBe(true);
});

it.each(['signed-out', 'different-account'] as const)(
  'does not retry post-sign-in return_home when stale_generation carries a %s state',
  async (outcome) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    const verifying: DesktopClientState = {
      ...state(2, 2),
      account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
    };
    const signedIn: DesktopClientState = {
      ...state(3, 3),
      account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
    };
    const staleState: DesktopClientState = outcome === 'signed-out'
      ? state(4, 4)
      : {
          ...state(4, 4),
          account: { status: 'signed_in', identity: { id: 'user-2', email: 'other@example.test' }, email: 'other@example.test', gate: null, methods: [] },
        };
    const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
      if (request.action.type === 'verify_otp') {
        return { version: 1, request_id: request.request_id, ok: true, state: signedIn };
      }
      if (request.action.type === 'return_home') {
        return { version: 1, request_id: request.request_id, ok: false, state: staleState, error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: true, state: verifying };
    });
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
    vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
    const i18n = createInstance();
    await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
    await waitFor(() => {
      expect(invoke.mock.calls.filter(([, { request }]) => request.action.type === 'return_home')).toHaveLength(1);
    });
    await act(async () => { await Promise.resolve(); });
    expect(invoke.mock.calls.filter(([, { request }]) => request.action.type === 'return_home')).toHaveLength(1);
    expect(screen.queryByRole('alert')).toBeNull();
  },
);

it.each(['act', 'leave'] as const)(
  'cancels post-sign-in return_home re-arm when the user triggers %s while the first attempt is in flight',
  async (interrupt) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    const verifying: DesktopClientState = {
      ...state(2, 2),
      account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
    };
    const signedIn = (generation: number, revision: number): DesktopClientState => ({
      ...state(generation, revision),
      account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
    });
    let resolveReturnHome!: (value: unknown) => void;
    let returnHomeRequest!: DesktopClientRequest;
    const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
      if (request.action.type === 'verify_otp') {
        return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
      }
      if (request.action.type === 'return_home') {
        returnHomeRequest = request;
        return new Promise((resolve) => { resolveReturnHome = resolve; });
      }
      if (request.action.type === 'refresh_instances' || request.action.type === 'cancel') {
        return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 4) };
      }
      return { version: 1, request_id: request.request_id, ok: true, state: verifying };
    });
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
    vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
    const i18n = createInstance();
    await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
    await waitFor(() => expect(returnHomeRequest).toBeDefined());
    if (interrupt === 'act') {
      fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.instancesTitle }));
      await waitFor(() => {
        expect(invoke.mock.calls.some(([, { request }]) => request.action.type === 'refresh_instances')).toBe(true);
      });
    } else {
      fireEvent.keyDown(window, { key: 'Escape' });
      await waitFor(() => {
        expect(invoke.mock.calls.some(([, { request }]) => request.action.type === 'cancel')).toBe(true);
      });
    }
    await act(async () => {
      resolveReturnHome({
        version: 1, request_id: returnHomeRequest.request_id, ok: false,
        state: signedIn(4, 5), error: { code: 'stale_generation' },
      });
      await Promise.resolve();
    });
    expect(invoke.mock.calls.filter(([, { request }]) => request.action.type === 'return_home')).toHaveLength(1);
    expect(screen.queryByRole('alert')).toBeNull();
  },
);

it('shows neither page nor row error when select_instance is refused as stale_generation', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  const studio = {
    id: 'studio', name: 'Studio', host: 'studio.avibe.bot', url: 'https://studio.avibe.bot',
    relationship: 'owner' as const, owner_email: null, available: true,
  };
  const second = {
    id: 'office', name: 'Office', host: 'office.avibe.bot', url: 'https://office.avibe.bot',
    relationship: 'owner' as const, owner_email: null, available: true,
  };
  const initial: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
    catalog: { status: 'ready', instances: [studio] },
  };
  const next: DesktopClientState = {
    ...initial,
    generation: 3,
    revision: 3,
    catalog: { status: 'ready', instances: [studio, second] },
  };
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'select_instance') {
      return { version: 1, request_id: request.request_id, ok: false, state: next, error: { code: 'stale_generation' } };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: initial };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', initial);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: /Studio/ }));
  await screen.findByText('Office');
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
  expect(screen.queryByRole('button', { name: en.common.retry })).toBeNull();
  expect(invoke.mock.calls.filter(([, { request }]) => request.action.type === 'select_instance')).toHaveLength(1);
});

it('shows neither page nor consent error when decide_consent approve is refused as stale_generation', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  const shared = {
    id: 'shared-1', name: 'Shared Studio', host: 'shared.avibe.bot', url: 'https://shared.avibe.bot',
    relationship: 'shared' as const, owner_email: 'owner@example.test', available: true,
  };
  const initial: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
    catalog: { status: 'ready', instances: [shared] },
    consent: { instance_id: shared.id, instance_name: shared.name, host: shared.host, scope: 'profile' },
  };
  const next: DesktopClientState = {
    ...initial,
    generation: 3,
    revision: 3,
    consent: null,
  };
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'decide_consent') {
      return { version: 1, request_id: request.request_id, ok: false, state: next, error: { code: 'stale_generation' } };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: initial };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', initial);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.allow }));
  await waitFor(() => expect(screen.queryByRole('button', { name: en.desktopAccount.allow })).toBeNull());
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
  expect(screen.queryByRole('button', { name: en.common.retry })).toBeNull();
  expect(invoke.mock.calls.filter(([, { request }]) => request.action.type === 'decide_consent')).toHaveLength(1);
});

it('retries sign_out once quietly on stale_generation and keeps Retry available if a second attempt is also stale', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
  });
  let attempts = 0;
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'sign_out') {
      attempts += 1;
      if (attempts === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: signedIn(3, 3), error: { code: 'stale_generation' } };
      }
      if (attempts === 2) {
        return { version: 1, request_id: request.request_id, ok: false, state: signedIn(4, 4), error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: true, state: state(5, 5) };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: signedIn(2, 2) };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', signedIn(2, 2));
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: en.desktopClient.signOut }));
  const retryButton = await screen.findByRole('button', { name: en.common.retry });
  const signOutGenerations = () => invoke.mock.calls
    .map(([, { request }]) => request as DesktopClientRequest)
    .filter((request) => request.action.type === 'sign_out')
    .map((request) => request.expected_generation);
  expect(signOutGenerations()).toEqual([2, 3]);
  expect(screen.queryByRole('alert')).toBeNull();
  fireEvent.click(retryButton);
  await waitFor(() => expect(signOutGenerations()).toEqual([2, 3, 4]));
  expect(screen.queryByRole('alert')).toBeNull();
});

it('retries admitted sign_out intent once quietly when native refuses it as stale_generation', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=sign-out');
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: 'user@example.test', gate: null, methods: [] },
  });
  let attempts = 0;
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'get_state') {
      return {
        version: 1, request_id: request.request_id, ok: true, state: signedIn(2, 2),
        result: { type: 'sign_out_intent', intent_id: 'stale-intent-1', generation: 2 },
      };
    }
    if (request.action.type === 'sign_out') {
      attempts += 1;
      if (attempts === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: signedIn(3, 3), error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: true, state: state(4, 4) };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: signedIn(2, 2) };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', signedIn(2, 2));
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  await waitFor(() => {
    const calls = invoke.mock.calls
      .map(([, { request }]) => request as DesktopClientRequest)
      .filter((request) => request.action.type === 'sign_out');
    expect(calls.map((request) => ({
      gen: request.expected_generation,
      intent: request.action.type === 'sign_out' ? request.action.intent_id : undefined,
    }))).toEqual([
      { gen: 2, intent: 'stale-intent-1' },
      { gen: 3, intent: undefined },
    ]);
  });
  expect(screen.queryByRole('alert')).toBeNull();
});

it('explains that authenticator setup expired when finish_totp_enrollment is refused as stale_generation', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  const enrollState = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'second_factor_required', identity: null, email: 'user@example.test', gate: 'enroll', methods: [] },
  });
  let current = enrollState(2, 2);
  const invoke = vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
    if (request.action.type === 'begin_totp_enrollment') {
      current = enrollState(current.generation, current.revision + 1);
      return {
        version: 1, request_id: request.request_id, ok: true, state: current,
        result: {
          type: 'totp_enrollment',
          uri: 'otpauth://totp/Avibe:user@example.test?secret=JBSWY3DPEHPK3PXP',
          qrSvg: '',
          secret: 'JBSWY3DPEHPK3PXP',
        },
      };
    }
    if (request.action.type === 'finish_totp_enrollment') {
      current = enrollState(3, current.revision + 1);
      return { version: 1, request_id: request.request_id, ok: false, state: current, error: { code: 'stale_generation' } };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: current };
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', current);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.addAuthenticator }));
  await screen.findByText('JBSWY3DPEHPK3PXP');
  fireEvent.change(screen.getByLabelText(en.desktopAccount.authenticatorCode), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.finishFactor }));
  expect((await screen.findByRole('alert')).textContent).toBe(en.desktopAccount.errors.enrollReset);
  expect(screen.queryByText('JBSWY3DPEHPK3PXP')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.desktopAccount.addAuthenticator }));
  await screen.findByText('JBSWY3DPEHPK3PXP');
  expect(screen.queryByRole('alert')).toBeNull();
});
