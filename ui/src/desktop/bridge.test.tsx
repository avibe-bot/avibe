// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { desktopEn as en } from '../i18n/desktop';
import { UnsavedChangesProvider } from '../context/UnsavedChangesProvider';
import { useUnsavedChanges } from '../context/useUnsavedChanges';
import { AccountApp } from './AccountApp';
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

it('treats stale_generation as a state refresh without surfacing an error, while real errors still show', async () => {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', state(2, 2));
  let refreshCount = 0;
  vi.stubGlobal('__TAURI_INTERNALS__', {
    invoke: vi.fn(async (_command, { request }: { request: DesktopClientRequest }) => {
      if (request.action.type === 'get_state') {
        return { version: 1, request_id: request.request_id, ok: true, state: state(2, 2) };
      }
      refreshCount += 1;
      if (refreshCount === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: state(3, 3), error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: false, state: state(3, 4), error: { code: 'request_failed' } };
    }),
  });
  function Probe() {
    const { state: value, error, send } = useAccountClient();
    return <>
      <p data-testid="gen">{value?.generation}</p>
      <p data-testid="err">{error ?? 'none'}</p>
      <button onClick={() => void send({ type: 'refresh_instances' })}>Refresh</button>
    </>;
  }
  render(<Probe />);
  await waitFor(() => expect(screen.getByTestId('gen').textContent).toBe('2'));
  fireEvent.click(screen.getByText('Refresh'));
  await waitFor(() => expect(screen.getByTestId('gen').textContent).toBe('3'));
  expect(screen.getByTestId('err').textContent).toBe('none');
  fireEvent.click(screen.getByText('Refresh'));
  await waitFor(() => expect(screen.getByTestId('err').textContent).toBe('request_failed'));
});

it('re-arms automatic return_home after sign-in when refused as stale_generation and shows no error', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const verifying: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
  };
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: null, gate: null, methods: [] },
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
  let returnHomeCalls = 0;
  const invoke = vi.fn(async (command: string, args: { request?: DesktopClientRequest }) => {
    if (command === 'desktop_account_recovery') return { state: 'unavailable' };
    if (command !== 'desktop_client_request') return { state: 'no_published_binding' };
    const request = args.request!;
    if (request.action.type === 'verify_otp') return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
    if (request.action.type === 'return_home') {
      returnHomeCalls += 1;
      if (returnHomeCalls === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: signedIn(4, 4), error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: true, state: signedIn(4, 5) };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: verifying };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
  await waitFor(() => {
    const returns = invoke.mock.calls.filter(([cmd, args]) => cmd === 'desktop_client_request' && args.request?.action.type === 'return_home');
    expect(returns).toHaveLength(2);
    expect(returns.map(([, args]) => args.request!.expected_generation)).toEqual([3, 4]);
  });
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
});

it('retires pending return_home retry when a user action starts before the stale reply arrives', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const verifying: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
  };
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: null, gate: null, methods: [] },
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
  let resolveFirstReturn!: (value: unknown) => void;
  let firstReturnId = '';
  const invoke = vi.fn(async (command: string, args: { request?: DesktopClientRequest }) => {
    if (command === 'desktop_account_recovery') return { state: 'unavailable' };
    if (command !== 'desktop_client_request') return { state: 'no_published_binding' };
    const request = args.request!;
    if (request.action.type === 'verify_otp') return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
    if (request.action.type === 'return_home') {
      firstReturnId = request.request_id;
      return new Promise((resolve) => { resolveFirstReturn = resolve; });
    }
    if (request.action.type === 'refresh_instances') return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 4) };
    return { version: 1, request_id: request.request_id, ok: true, state: verifying };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
  await waitFor(() => expect(resolveFirstReturn).toBeTypeOf('function'));
  fireEvent.click(await screen.findByRole('button', { name: en.desktopAccount.instancesTitle }));
  await waitFor(() => expect(invoke.mock.calls.some(([cmd, args]) => cmd === 'desktop_client_request' && args.request?.action.type === 'refresh_instances')).toBe(true));
  await act(async () => {
    resolveFirstReturn({ version: 1, request_id: firstReturnId, ok: false, state: signedIn(4, 5), error: { code: 'stale_generation' } });
  });
  const returns = invoke.mock.calls.filter(([cmd, args]) => cmd === 'desktop_client_request' && args.request?.action.type === 'return_home');
  expect(returns).toHaveLength(1);
});

it('re-arms automatic return_home when a newer broadcast overtakes the stale reply', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const verifying: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
  };
  const signedIn = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: null, gate: null, methods: [] },
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
  let resolveFirstReturn!: (value: unknown) => void;
  let firstReturnId = '';
  let returnHomeCalls = 0;
  const invoke = vi.fn(async (command: string, args: { request?: DesktopClientRequest }) => {
    if (command === 'desktop_account_recovery') return { state: 'unavailable' };
    if (command !== 'desktop_client_request') return { state: 'no_published_binding' };
    const request = args.request!;
    if (request.action.type === 'verify_otp') return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
    if (request.action.type === 'return_home') {
      returnHomeCalls += 1;
      if (returnHomeCalls === 1) {
        firstReturnId = request.request_id;
        return new Promise((resolve) => { resolveFirstReturn = resolve; });
      }
      return { version: 1, request_id: request.request_id, ok: true, state: signedIn(5, 6) };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: verifying };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
  await waitFor(() => expect(resolveFirstReturn).toBeTypeOf('function'));
  await act(async () => {
    window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: signedIn(5, 5) }));
    resolveFirstReturn({ version: 1, request_id: firstReturnId, ok: false, state: signedIn(4, 4), error: { code: 'stale_generation' } });
  });
  await waitFor(() => {
    const returns = invoke.mock.calls.filter(([cmd, args]) => cmd === 'desktop_client_request' && args.request?.action.type === 'return_home');
    expect(returns).toHaveLength(2);
    expect(returns.map(([, args]) => args.request!.expected_generation)).toEqual([3, 5]);
  });
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
});

it('drops a retired return_home re-arm once the newer generation is blocked, so a later generation does not leave the page', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const verifying: DesktopClientState = {
    ...state(2, 2),
    account: { status: 'verifying', identity: null, email: 'user@example.test', gate: null, methods: [] },
  };
  const signedIn = (generation: number, revision: number, switching = false): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: null, gate: null, methods: [] },
    connection: switching
      ? {
          status: 'switching',
          committed: { kind: 'local', name: '小麦的 Mac', instance_id: null },
          pending: { kind: 'remote', name: 'Studio', instance_id: 'inst-1', canonical_origin: 'https://studio.avibe.bot' },
        }
      : state(generation, revision).connection,
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', verifying);
  let resolveFirstReturn!: (value: unknown) => void;
  let firstReturnId = '';
  const invoke = vi.fn(async (command: string, args: { request?: DesktopClientRequest }) => {
    if (command === 'desktop_account_recovery') return { state: 'unavailable' };
    if (command !== 'desktop_client_request') return { state: 'no_published_binding' };
    const request = args.request!;
    if (request.action.type === 'verify_otp') return { version: 1, request_id: request.request_id, ok: true, state: signedIn(3, 3) };
    if (request.action.type === 'return_home') {
      firstReturnId = request.request_id;
      return new Promise((resolve) => { resolveFirstReturn = resolve; });
    }
    return { version: 1, request_id: request.request_id, ok: true, state: verifying };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
  await waitFor(() => expect(resolveFirstReturn).toBeTypeOf('function'));
  await act(async () => {
    window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: signedIn(5, 5, true) }));
    resolveFirstReturn({ version: 1, request_id: firstReturnId, ok: false, state: signedIn(4, 4), error: { code: 'stale_generation' } });
  });
  await act(async () => {
    window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail: signedIn(6, 6, false) }));
  });
  const returns = invoke.mock.calls.filter(([cmd, args]) => cmd === 'desktop_client_request' && args.request?.action.type === 'return_home');
  expect(returns).toHaveLength(1);
});

it('shows no instance-row error when select_instance is refused as stale_generation, while a real error still shows', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  const instancesState = (generation: number, revision: number): DesktopClientState => ({
    ...state(generation, revision),
    account: { status: 'signed_in', identity: { id: 'user-1', email: 'user@example.test' }, email: null, gate: null, methods: [] },
    catalog: {
      status: 'ready',
      instances: [{
        id: 'inst-1', name: 'Studio', host: 'studio.avibe.bot', url: 'https://studio.avibe.bot',
        relationship: 'owner', available: true,
      }],
    },
  });
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', instancesState(2, 2));
  let selectCalls = 0;
  const invoke = vi.fn(async (command: string, args: { request?: DesktopClientRequest }) => {
    if (command === 'desktop_account_recovery') return { state: 'unavailable' };
    if (command !== 'desktop_client_request') return { state: 'no_published_binding' };
    const request = args.request!;
    if (request.action.type === 'get_state') return { version: 1, request_id: request.request_id, ok: true, state: instancesState(2, 2) };
    if (request.action.type === 'select_instance') {
      selectCalls += 1;
      if (selectCalls === 1) {
        return { version: 1, request_id: request.request_id, ok: false, state: instancesState(3, 3), error: { code: 'stale_generation' } };
      }
      return { version: 1, request_id: request.request_id, ok: false, state: instancesState(3, 4), error: { code: 'request_failed' } };
    }
    return { version: 1, request_id: request.request_id, ok: true, state: instancesState(3, 4) };
  });
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  const studio = await screen.findByRole('button', { name: /Studio/ });
  fireEvent.click(studio);
  await waitFor(() => expect(selectCalls).toBe(1));
  await waitFor(() => expect((screen.getByRole('button', { name: /Studio/ }) as HTMLButtonElement).disabled).toBe(false));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: /Studio/ }));
  expect(await screen.findByText(en.desktopAccount.errors.request)).toBeTruthy();
});
