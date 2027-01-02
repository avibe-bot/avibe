// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import i18next from 'i18next';

import { VaultSandboxClient, authorizationWindowFeatures, openVaultAuthorizationWindow, resetVaultSandboxClient } from './vaultSandboxClient';
import { sandboxMessage, stubBlankPopup, stubReleaseFetch } from './__fixtures__/vaultSandboxTransport';
import {
  VAULT_SANDBOX_EXPECTED_BUILD_HASH,
  VAULT_SANDBOX_IFRAME_URL,
  VAULT_SANDBOX_ORIGIN,
  VAULT_SANDBOX_VERSION,
} from './vaultSandboxManifest';
import type { VaultConfirmSurface } from './vaultConfirmSurface';
import type { PolicyDowngradeContext } from './vaultSigningPolicy';
import vectors from './__fixtures__/policy-downgrade-wire-vectors.json';

const visibleSurface: VaultConfirmSurface = {
  frame: {
    frameWidth: 440,
    frameHeight: 640,
    intersectionRatio: 1,
    visibleByIntersectionObserver: true,
    opacity: 1,
    pointerEvents: true,
  },
  sampledAt: 1_700_000_000_000,
};

type TestPendingRequest = {
  timer: number;
  resolve: (value: unknown) => void;
};

type TestVaultSandboxClient = {
  iframe: HTMLIFrameElement;
  backdrop: HTMLDivElement | null;
  pending: Map<string, TestPendingRequest>;
  readyPromise: Promise<unknown>;
  handshaken: boolean;
  modalVisible: boolean;
  interactiveRequests: Set<string>;
  surfaceRefreshTimer: number | null;
  setModalVisible: (visible: boolean) => void;
  startSurfaceRefresh: () => void;
  measureSurface: () => Promise<VaultConfirmSurface | null>;
  request: <T>(
    op: string,
    payload: unknown,
    options: { timeoutMs?: number; interactive?: boolean; authorizationWindow?: string },
  ) => Promise<T>;
};

afterEach(() => {
  resetVaultSandboxClient();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(document, 'elementFromPoint');
  document.body.replaceChildren();
});

describe('VaultSandboxClient interactive request surface', () => {
  it('attests the expanded frame geometry and observer visibility', async () => {
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);
    vi.spyOn(iframe, 'getBoundingClientRect').mockReturnValue({
      x: 100,
      y: 50,
      left: 100,
      top: 50,
      right: 540,
      bottom: 690,
      width: 440,
      height: 640,
      toJSON: () => ({}),
    } as DOMRect);
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(private readonly callback: IntersectionObserverCallback) {}
        observe(): void {
          this.callback(
            [{ intersectionRatio: 1, isVisible: false } as unknown as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          );
        }
        disconnect(): void {}
      },
    );

    const client = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(client, { iframe });
    const surface = await client.measureSurface();

    expect(surface?.frame).toMatchObject({
      frameWidth: 440,
      frameHeight: 640,
      intersectionRatio: 1,
      visibleByIntersectionObserver: false,
    });
  });

  it('expands the iframe before measuring and sending an interactive RPC', async () => {
    const iframe = document.createElement('iframe');
    iframe.style.width = '0';
    iframe.style.height = '0';
    iframe.style.visibility = 'hidden';
    iframe.style.pointerEvents = 'none';
    document.body.appendChild(iframe);

    const client = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(client, {
      iframe,
      backdrop: null,
      pending: new Map(),
      readyPromise: Promise.resolve({}),
      handshaken: true,
      modalVisible: false,
      interactiveRequests: new Set(),
      surfaceRefreshTimer: null,
    });
    vi.spyOn(client, 'startSurfaceRefresh').mockImplementation(() => undefined);
    const setModalVisible = vi.spyOn(client, 'setModalVisible');
    const measure = vi.spyOn(client, 'measureSurface').mockImplementation(async () => {
      expect(setModalVisible).toHaveBeenCalledWith(true);
      expect(client['modalVisible']).toBe(true);
      expect(iframe.style.visibility).toBe('visible');
      expect(iframe.style.pointerEvents).toBe('auto');
      return visibleSurface;
    });
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);

    const result = client.request<{ blindBoxes: unknown[] }>(
      'approveRelease',
      { items: [] },
      { interactive: true },
    );
    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));

    const [wire] = postMessage.mock.calls[0];
    expect(measure).toHaveBeenCalledOnce();
    expect(wire).toMatchObject({ op: 'approveRelease', surface: visibleSurface });
    const pending = client.pending.get((wire as { id: string }).id);
    expect(pending).toBeDefined();
    if (!pending) throw new Error('interactive request was not registered');
    window.clearTimeout(pending.timer);
    pending.resolve({ blindBoxes: [] });
    await expect(result).resolves.toEqual({ blindBoxes: [] });
  });

  // The approval click already opened the sandbox authorization window, so the sandbox skips its
  // launcher card. Expanding the frame here would bring back the duplicate review surface this
  // path removes, and dropping the window id would make the sandbox show that card again.
  it('keeps the frame collapsed and names the authorization window the parent opened', async () => {
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);

    const client = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(client, {
      iframe,
      backdrop: null,
      pending: new Map(),
      readyPromise: Promise.resolve({}),
      handshaken: true,
      modalVisible: false,
      interactiveRequests: new Set(),
      surfaceRefreshTimer: null,
    });
    const setModalVisible = vi.spyOn(client, 'setModalVisible');
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);

    stubReleaseFetch();
    stubBlankPopup();
    const authorization = openVaultAuthorizationWindow()!;
    const result = client.request<{ blindBoxes: unknown[] }>(
      'approveRelease',
      { items: [] },
      { interactive: true, authorizationWindow: authorization.id },
    );
    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));

    const [wire] = postMessage.mock.calls[0];
    expect(wire).toMatchObject({ op: 'approveRelease', authorizationWindow: authorization.id });
    expect(wire).not.toHaveProperty('surface');
    expect(setModalVisible).not.toHaveBeenCalled();
    expect(iframe.style.visibility).not.toBe('visible');
    // A fallback launcher still gets a surface attestation once the sandbox asks for its slot.
    const requestId = (wire as { id: string }).id;
    expect(client.interactiveRequests.has(requestId)).toBe(true);
    const pending = client.pending.get(requestId);
    if (!pending) throw new Error('interactive request was not registered');
    window.clearTimeout(pending.timer);
    pending.resolve({ blindBoxes: [] });
    await expect(result).resolves.toEqual({ blindBoxes: [] });
  });

  it('collapses the modal when interactive surface measurement fails before send', async () => {
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);

    const client = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(client, {
      iframe,
      backdrop: null,
      pending: new Map(),
      readyPromise: Promise.resolve({}),
      handshaken: true,
      modalVisible: false,
      interactiveRequests: new Set(),
      surfaceRefreshTimer: null,
    });
    vi.spyOn(client, 'startSurfaceRefresh').mockImplementation(() => undefined);
    vi.spyOn(client, 'measureSurface').mockRejectedValue(new Error('visibility API failed'));
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);

    await expect(
      client.request('approveRelease', { items: [] }, { interactive: true }),
    ).rejects.toThrow('visibility API failed');

    expect(postMessage).not.toHaveBeenCalled();
    expect(client.interactiveRequests.size).toBe(0);
    expect(client.pending.size).toBe(0);
    expect(client.modalVisible).toBe(false);
    expect(client.backdrop).toBeNull();
    expect(iframe.style.visibility).toBe('hidden');
    expect(iframe.style.pointerEvents).toBe('none');
  });
});

// A sandbox release that cannot create Ed25519 keys ignores the curve and seals a secp256k1 key.
// Saving that as a Solana key would pin a key that cannot sign what it claims, so the client
// accepts only an Ed25519 record naming the key it reported, and asks for one only when told to.
describe('VaultSandboxClient Solana keypair seal', () => {
  const ed25519Key = 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a';
  const sealed = (recordMeta: Record<string, unknown>, publicKey: string) => ({
    envelope: { ciphertext: 'c', nonce: 'n', wrap_meta: JSON.stringify({ v: 1, scheme: 'machine-aesgcm-v1', record_meta: recordMeta }) },
    establishingVmk: false,
    publicKey,
    addresses: { solana: 'FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z' },
  });
  const client = (result: unknown) => {
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    const request = vi.spyOn(instance, 'request').mockResolvedValue(result as never);
    return { instance: instance as unknown as VaultSandboxClient, request };
  };

  it('asks for an Ed25519 key and returns the record it names', async () => {
    const result = sealed({ kind: 'keypair', curve: 'ed25519', public_key: ed25519Key }, ed25519Key);
    const { instance, request } = client(result);
    await expect(instance.seal({ name: 'SOL_KEY', kind: 'keypair', curve: 'ed25519', wrapMeta: 'vmk' })).resolves.toEqual(result);
    expect(request.mock.calls[0][0]).toBe('seal');
    expect(request.mock.calls[0][1]).toEqual({ name: 'SOL_KEY', kind: 'keypair', curve: 'ed25519', wrapMeta: 'vmk' });
  });

  it('sends a secp256k1 keypair request without a curve, as before', async () => {
    const { instance, request } = client(sealed({ kind: 'keypair', public_key: `02${'11'.repeat(32)}` }, `02${'11'.repeat(32)}`));
    await instance.seal({ name: 'ETH_KEY', kind: 'keypair', wrapMeta: 'vmk' });
    expect(request.mock.calls[0][1]).toEqual({ name: 'ETH_KEY', kind: 'keypair', wrapMeta: 'vmk' });
  });

  it.each([
    ['a secp256k1 record', { kind: 'keypair', public_key: `02${'11'.repeat(32)}` }, `02${'11'.repeat(32)}`],
    ['an Ed25519 record for another key', { kind: 'keypair', curve: 'ed25519', public_key: '22'.repeat(32) }, ed25519Key],
    ['an Ed25519 record with an uppercase key', { kind: 'keypair', curve: 'ed25519', public_key: ed25519Key.toUpperCase() }, ed25519Key.toUpperCase()],
  ])('refuses %s when an Ed25519 key was asked for', async (_label, recordMeta, publicKey) => {
    const { instance } = client(sealed(recordMeta, publicKey));
    await expect(instance.seal({ name: 'SOL_KEY', kind: 'keypair', curve: 'ed25519' })).rejects.toMatchObject({ code: 'sandbox_curve_unsupported' });
  });
});

describe('VaultSandboxClient signing-policy downgrade (contract v1.1 §B)', () => {
  const context = vectors.vectors[0].context as unknown as PolicyDowngradeContext;
  const assertion = {
    id: 'AQID',
    rawId: 'AQID',
    type: 'public-key',
    response: { clientDataJSON: 'e30=', authenticatorData: 'AAAA', signature: 'MEUCIQ==', userHandle: null },
  };
  const client = (operations: string[], result?: unknown) => {
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    instance.readyPromise = Promise.resolve({ type: 'ready', capabilities: { operations } });
    const request = vi.spyOn(instance, 'request').mockResolvedValue(result as never);
    return { instance: instance as unknown as VaultSandboxClient, request };
  };
  const withPolicy = ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease', 'authorizeSigningPolicyDowngrade'];

  it('sends exactly {context} on an interactive request with the parent-opened window and returns the checked result', async () => {
    const { instance, request } = client(withPolicy, { challengeId: context.challengeId, assertion });
    await expect(instance.authorizeSigningPolicyDowngrade({ context }, 'win1')).resolves.toEqual({ challengeId: context.challengeId, assertion });
    expect(request).toHaveBeenCalledExactlyOnceWith('authorizeSigningPolicyDowngrade', { context }, expect.objectContaining({
      interactive: true, authorizationWindow: 'win1', timeoutMs: 5 * 60_000,
    }));
    expect(Object.keys(request.mock.calls[0][1] as object)).toEqual(['context']);
  });

  it('is unavailable on a build without the operation, and tries no other RPC', async () => {
    const { instance, request } = client(withPolicy.slice(0, -1));
    await expect(instance.supports('authorizeSigningPolicyDowngrade')).resolves.toBe(false);
    await expect(instance.authorizeSigningPolicyDowngrade({ context })).rejects.toMatchObject({ code: 'policy_downgrade_unavailable' });
    expect(request).not.toHaveBeenCalled();
  });

  it.each([
    ['a boolean', true],
    ['another challenge', { challengeId: 'vop_other', assertion }],
    ['an extra field', { challengeId: context.challengeId, assertion, ok: true }],
    ['no assertion', { challengeId: context.challengeId }],
    ['an assertion with extra fields', { challengeId: context.challengeId, assertion: { ...assertion, clientExtensionResults: {} } }],
    ['a non public-key credential', { challengeId: context.challengeId, assertion: { ...assertion, type: 'password' } }],
    ['a URL-safe rawId', { challengeId: context.challengeId, assertion: { ...assertion, rawId: 'AQ_-' } }],
    ['a missing signature', { challengeId: context.challengeId, assertion: { ...assertion, response: { ...assertion.response, signature: '' } } }],
    ['an extra response field', { challengeId: context.challengeId, assertion: { ...assertion, response: { ...assertion.response, prf: 'x' } } }],
  ])('refuses %s as the sandbox result', async (_label, result) => {
    const { instance } = client(withPolicy, result);
    await expect(instance.authorizeSigningPolicyDowngrade({ context })).rejects.toMatchObject({ code: 'policy_result_invalid' });
  });

  it('keeps an older pinned build usable for its own operations (the op is not globally required)', async () => {
    const { instance, request } = client(withPolicy.slice(0, -1), { completed: true });
    await expect(instance.reveal({ material: { name: 'A', envelope: {} as never }, context: {} as never })).resolves.toEqual({ completed: true });
    expect(request.mock.calls[0][0]).toBe('reveal');
  });
});

describe('VaultSandboxClient protected seed-phrase wallet (contract rev0.7 §4)', () => {
  const sealed = {
    envelope: { ciphertext: 'Y2lwaGVy', nonce: 'bm9uY2U=', wrap_meta: '{"v":1}' },
    accounts: Array.from({ length: 20 }, (_v, account) => ({
      account, evm: `02${'1'.repeat(64)}`, bitcoin: `03${'2'.repeat(64)}`, bitcoin_p2pkh: `02${'3'.repeat(64)}`, bitcoin_p2wpkh: `03${'4'.repeat(64)}`, solana: '5'.repeat(64),
    })),
    expectedAccount0: { eth: '0xAbC', btc_legacy: '1Abc', btc_segwit: 'bc1qabc', btc_taproot: 'bc1pabc', solana: 'Sol' },
    establishingVmk: false,
  };
  const client = (operations: string[], result?: unknown) => {
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    instance.readyPromise = Promise.resolve({ type: 'ready', capabilities: { operations } });
    const request = vi.spyOn(instance, 'request').mockResolvedValue(result as never);
    return { instance: instance as unknown as VaultSandboxClient, request };
  };
  const withHd = ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease', 'sealHdWallet'];

  it('sends exactly {name, mode, wrapMeta}, the window id in the envelope, and returns the checked result', async () => {
    const { instance, request } = client(withHd, sealed);
    await expect(instance.sealHdWallet({ name: 'COLD', mode: 'import', wrapMeta: '{"v":1}' }, 'win1')).resolves.toEqual(sealed);
    expect(request).toHaveBeenCalledExactlyOnceWith('sealHdWallet', { name: 'COLD', mode: 'import', wrapMeta: '{"v":1}' }, {
      timeoutMs: 2_105_000, interactive: true, authorizationWindow: 'win1',
    });
  });

  it('is unavailable on a build without the operation, and tries nothing else', async () => {
    const { instance, request } = client(withHd.slice(0, -1));
    await expect(instance.sealHdWallet({ name: 'COLD', mode: 'create', wrapMeta: '{}' }, 'win1')).rejects.toMatchObject({ code: 'protected_hd_unavailable' });
    expect(request).not.toHaveBeenCalled();
  });

  it.each([
    ['the internal popup kind', { ...sealed, kind: 'sealed-hd-wallet' }],
    ['a short table', { ...sealed, accounts: sealed.accounts.slice(1) }],
    ['a missing setup flag', { envelope: sealed.envelope, accounts: sealed.accounts, expectedAccount0: sealed.expectedAccount0 }],
  ])('refuses %s', async (_label, result) => {
    const { instance } = client(withHd, result);
    await expect(instance.sealHdWallet({ name: 'COLD', mode: 'create', wrapMeta: '{}' }, 'win1')).rejects.toMatchObject({ code: 'protected_hd_result_invalid' });
  });
});

// A desktop shell that runs passkey steps itself must not trap the user there: when a step fails
// in the app for any reason other than the user cancelling, the page moves to the browser
// hand-off. The client is where every passkey-bearing step ends, so it is where that is decided;
// a new code the sandbox adds counts as a failure unless it is known to mean otherwise.
describe('VaultSandboxClient in a desktop shell that runs passkey steps', () => {
  type Shell = 'browser' | 'desktop' | 'in-app';
  const failure = (code: string) => ({ code });

  async function freshPage(shell: Shell) {
    // The hand-off is page-lifetime state; each case starts from a new page.
    vi.resetModules();
    const client = await import('./vaultSandboxClient');
    const handoff = await import('./vaultBrowserHandoff');
    const diagnostics = vi.spyOn(await import('./apiFetch'), 'apiFetch')
      .mockResolvedValue(new Response(null, { status: 204 }));
    if (shell !== 'browser') Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    if (shell === 'in-app') Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__', { configurable: true, value: true });
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);
    const instance = Object.create(client.VaultSandboxClient.prototype) as TestVaultSandboxClient & {
      pending: Map<string, TestPendingRequest & { reject: (error: Error) => void }>;
    };
    Object.assign(instance, {
      iframe, backdrop: null, pending: new Map(), readyPromise: Promise.resolve({}), handshaken: true,
      modalVisible: false, interactiveRequests: new Set(), surfaceRefreshTimer: null,
    });
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);
    // One sandbox step, answered as the sandbox would: `null` succeeds, a code fails.
    const step = async (
      op: string,
      outcome: { code: string } | null,
      options: { authorizationWindow?: string } = {},
      beforeAnswer?: () => void,
      request = () => instance.request(op, {}, options),
    ) => {
      const calls = postMessage.mock.calls.length;
      const result = request();
      await vi.waitFor(() => expect(postMessage.mock.calls.length).toBe(calls + 1));
      beforeAnswer?.();
      const pending = instance.pending.get((postMessage.mock.calls[calls][0] as { id: string }).id)!;
      window.clearTimeout(pending.timer);
      const error = outcome ? new client.VaultSandboxError(outcome.code, 'sandbox failure') : null;
      if (error) pending.reject(error);
      else pending.resolve({});
      await result.catch(() => undefined);
      return error;
    };
    // A sandbox window this page opened from the click, as approvals, signatures and reveals do.
    const reserveWindow = () => {
      stubReleaseFetch();
      const popup = stubBlankPopup();
      return { id: client.openVaultAuthorizationWindow()!.id, popup };
    };
    return { step, instance, postMessage, client, reserveWindow, diagnostics, handoff: handoff.vaultPasskeyHandoff, isFallback: handoff.isVaultPasskeyFallback };
  }

  afterEach(() => {
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
  });

  it.each([
    ['the window could not be opened', 'approveRelease', 'authorization_popup_blocked'],
    ['the setup window could not be opened', 'setup', 'setup_popup_blocked'],
    ['the passkey gave no PRF', 'unlock', 'passkey_prf_unavailable'],
    ['the ceremony errored', 'sign', 'sign_failed'],
    ['the window never answered', 'reveal', 'authorization_window_timeout'],
    ['a code this Avibe does not know', 'seal', 'some_future_failure'],
  ])('moves to the browser when %s', async (_label, op, code) => {
    const page = await freshPage('in-app');
    expect(page.handoff()).toBeNull();
    await page.step(op, failure(code));
    expect(page.handoff()).toBe('fallback');
  });

  it.each([
    ['the user closed the sandbox window', 'authorization_cancelled'],
    ['the user closed the window before confirming', 'authorization_window_closed'],
    ['the attempt was superseded', 'sandbox_reset'],
    ['the request expired, as it would in a browser', 'context_expired'],
    ['the request was invalid, as it would be in a browser', 'invalid_context'],
    ['this Avibe and the sandbox disagree, as they would in a browser', 'sandbox_integrity_failed'],
    ['the device is offline, as it would be in a browser', 'sandbox_offline'],
    ['the vault has no passkey, as in a browser', 'passkey_not_configured'],
    ['the wrong passkey was presented', 'passkey_wrong_credential'],
    ['user verification did not finish', 'passkey_uv_missing'],
    ['the passkey PRF output mismatched', 'passkey_prf_mismatch'],
  ])('stays in the app when %s', async (_label, code) => {
    const page = await freshPage('in-app');
    await page.step('approveRelease', failure(code));
    expect(page.handoff()).toBeNull();
  });

  // A system refusal before any passkey sheet reaches the sandbox as a cancel.
  it('respects one passkey cancel and offers the browser after a second in a row', async () => {
    const page = await freshPage('in-app');
    await page.step('unlock', failure('passkey_cancelled'));
    expect(page.handoff()).toBeNull();
    await page.step('unlock', failure('passkey_cancelled'));
    expect(page.handoff()).toBe('fallback');
  });

  // Where the app serves the sandbox itself and a passkey has worked in it, the browser is no way out:
  // every failure stays here and says what helps here, never nothing.
  describe('in an app that serves the sandbox, where the passkey has worked', () => {
    async function workedPage() {
      vi.stubGlobal('__AVIBE_DESKTOP_VAULT_PAGES__', [VAULT_SANDBOX_EXPECTED_BUILD_HASH]);
      window.localStorage.clear();
      const page = await freshPage('in-app');
      const { setActiveProtectedVaultRoot } = await import('./vaultPasskeys');
      setActiveProtectedVaultRoot(JSON.stringify({ v: 1, copies: [{ kind: 'passkey', credential_id: 'mac-key' }] }), 1);
      await page.step('unlock', null);
      const fail = async (op: string, code: string, options: { authorizationWindow?: string } = {}) => {
        let seen: unknown;
        await page.step(op, failure(code), options, undefined, () => {
          const result = page.instance.request(op, {}, options);
          result.catch((error: { code?: unknown }) => { seen = error.code; });
          return result;
        });
        expect(page.handoff()).toBeNull();
        return seen;
      };
      return { ...page, fail };
    }
    afterEach(() => { window.localStorage.clear(); });

    it.each([
      ['unlock', 'passkey_cancelled'],
      // The seed-phrase window reports a refusal as its own cancel.
      ['sealHdWallet', 'authorization_cancelled'],
    ])('calls a repeated refusal of %s what it is', async (op, code) => {
      const page = await workedPage();
      expect(await page.fail(op, code)).toBe(code);
      expect(await page.fail(op, code)).toBe('passkey_refused_in_app');
      expect(await page.fail(op, code)).toBe('passkey_refused_in_app');
    });

    it.each(['authorization_popup_blocked', 'setup_popup_blocked'])('says that the app did not open the window on %s', async (code) => {
      const page = await workedPage();
      expect(await page.fail('authorizeStandardReveal', code)).toBe('sandbox_app_unavailable');
    });

    it('says so for a window that never paired, and closes it', async () => {
      const page = await workedPage();
      const { id, popup } = page.reserveWindow();
      expect(await page.fail('approveRelease', 'authorization_window_closed', { authorizationWindow: id })).toBe('sandbox_app_unavailable');
      expect(popup.close).toHaveBeenCalled();
    });

    it('leaves a window the user closed a cancel', async () => {
      const page = await workedPage();
      expect(await page.fail('approveRelease', 'authorization_window_closed')).toBe('authorization_window_closed');
    });
  });

  // The app asks the Mac, without a window, whether it may use the sandbox's passkeys at all.
  describe('in an app that asks the Mac before it offers the browser', () => {
    async function askingPage(...words: string[]) {
      vi.stubGlobal('__AVIBE_DESKTOP_VAULT_PAGES__', [VAULT_SANDBOX_EXPECTED_BUILD_HASH]);
      const ask = vi.fn(() => Promise.resolve(words.length > 1 ? words.shift() : words[0]));
      vi.stubGlobal('webkit', { messageHandlers: { avibeVaultPasskey: { postMessage: ask } } });
      window.localStorage.clear();
      const page = await freshPage('in-app');
      const fail = async (code: string, op = 'unlock') => {
        let seen: unknown;
        await page.step(op, failure(code), {}, undefined, () => {
          const result = page.instance.request(op, {}, {});
          result.catch((error: { code?: unknown }) => { seen = error.code; });
          return result;
        });
        return seen;
      };
      return { ...page, fail, ask };
    }
    afterEach(() => { window.localStorage.clear(); });

    it('says at once that the Mac has not confirmed the app, and never offers the browser', async () => {
      const page = await askingPage('unconfirmed');
      for (const code of ['passkey_cancelled', 'passkey_cancelled', 'sandbox_error', 'passkey_cancelled']) {
        expect(await page.fail(code)).toBe('passkey_app_unconfirmed');
        expect(page.handoff()).toBeNull();
      }
      expect(await page.fail('authorization_cancelled', 'sealHdWallet')).toBe('passkey_app_unconfirmed');
      expect(page.handoff()).toBeNull();
    });

    it('does not count what the Mac refused as cancels of the user', async () => {
      const page = await askingPage('unconfirmed', 'unconfirmed', 'confirmed');
      await page.fail('passkey_cancelled');
      await page.fail('passkey_cancelled');
      expect(await page.fail('passkey_cancelled')).toBe('passkey_cancelled');
      expect(page.handoff()).toBeNull();
    });

    it('offers the browser after a second cancel once the Mac has confirmed the app', async () => {
      const page = await askingPage('confirmed');
      expect(await page.fail('passkey_cancelled')).toBe('passkey_cancelled');
      expect(page.handoff()).toBeNull();
      await page.fail('passkey_cancelled');
      expect(page.handoff()).toBe('fallback');
    });

    it('stays in the app when the Mac gives no answer it knows', async () => {
      const page = await askingPage('unknown');
      expect(await page.fail('passkey_cancelled')).toBe('passkey_cancelled');
      expect(await page.fail('passkey_cancelled')).toBe('passkey_refused_in_app');
      expect(await page.fail('sandbox_error')).toBe('sandbox_error');
      expect(page.handoff()).toBeNull();
    });

    it('calls a window that did not open what it is, whatever the Mac says', async () => {
      const page = await askingPage('unconfirmed');
      expect(await page.fail('authorization_popup_blocked')).toBe('sandbox_app_unavailable');
      expect(page.handoff()).toBeNull();
    });

    it('still offers it at once for a passkey without PRF, without a question', async () => {
      const page = await askingPage('unknown');
      await page.fail('passkey_prf_unavailable');
      expect(page.handoff()).toBe('fallback');
      expect(page.ask).not.toHaveBeenCalled();
    });
  });

  it('reports one allowlisted event when a protected static seal switches to the browser', async () => {
    const page = await freshPage('in-app');
    const attempt = () => (page.instance as unknown as VaultSandboxClient)
      .seal({ kind: 'static', name: 'fixture-name', value: 'fixture-value' });
    const handoffCalls = () => page.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/desktop-passkey-handoff');
    const unlockDiagCalls = () => page.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
    await page.step('seal', failure('passkey_cancelled'), {}, undefined, attempt);
    expect(handoffCalls()).toHaveLength(0);
    expect(unlockDiagCalls()).toHaveLength(1);
    expect(JSON.parse(String(unlockDiagCalls()[0][1]?.body))).toMatchObject({
      flow: 'seal',
      outcome_code: 'passkey_cancelled',
    });
    await page.step('seal', failure('passkey_cancelled'), {}, undefined, attempt);
    await expect(attempt()).rejects.toMatchObject({ code: 'sandbox_browser_required' });
    expect(handoffCalls()).toHaveLength(1);
    expect(handoffCalls()[0]).toEqual([
      '/api/vault/desktop-passkey-handoff',
      expect.objectContaining({
        body: JSON.stringify({ operation: 'static_seal', stage: 'reply', code: 'passkey_cancelled' }),
      }),
    ]);
    expect(unlockDiagCalls()).toHaveLength(2);
  });

  it('reports popup and passkey failures with accurate flow on all protected ops (not setup or replacement create)', async () => {
    const webPage = await freshPage('browser');
    const cases: Array<[string, string, string]> = [
      ['unlock', 'passkey_cancelled', 'unlock'],
      ['approveRelease', 'approve_release_failed', 'approve_release'],
      ['approveRelease', 'passkey_cancelled', 'approve_release'],
      ['reveal', 'reveal_failed', 'reveal'],
      ['sign', 'sign_failed', 'sign'],
      ['sign', 'authorization_failed', 'sign'],
      ['seal', 'seal_failed', 'seal'],
      ['sealHdWallet', 'authorization_window_closed', 'hd_wallet'],
      ['authorizeSigningPolicyDowngrade', 'policy_authorization_failed', 'policy'],
      ['authorizeStandardReveal', 'standard_reveal_authorization_failed', 'standard_reveal'],
      ['authorizeStandardUpgrade', 'standard_upgrade_authorization_failed', 'standard_upgrade'],
      ['authorizeStandardUpgradeKey', 'authorization_cancelled', 'standard_upgrade'],
      ['verifyStandardUpgradeKey', 'authorization_window_timeout', 'standard_upgrade'],
      ['authorizePasskeyRotate', 'passkey_rotate_failed', 'passkey_change'],
      ['verifyReplacementPasskey', 'passkey_prf_mismatch', 'passkey_change'],
    ];
    for (const [op, code] of cases) {
      await webPage.step(op, failure(code));
    }
    await webPage.step('setup', failure('passkey_cancelled'));
    await webPage.step('setup', failure('passkey_prf_unavailable'));
    await webPage.step('createReplacementPasskey', failure('passkey_cancelled'));
    await webPage.step('createReplacementPasskey', failure('passkey_rotate_failed'));

    const webDiagCalls = webPage.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
    expect(webDiagCalls).toHaveLength(cases.length);
    for (const [index, [, code, flow]] of cases.entries()) {
      expect(JSON.parse(String(webDiagCalls[index][1]?.body))).toMatchObject({
        flow,
        outcome_code: code,
        source_surface: 'web',
      });
    }
  });

  it('parses and forwards closed WebAuthn diagnostics from JSON-RPC sandbox errors while stripping unknown keys', async () => {
    const webPage = await freshPage('browser');
    stubReleaseFetch();
    const build = { buildHash: VAULT_SANDBOX_EXPECTED_BUILD_HASH, sandboxVersion: VAULT_SANDBOX_VERSION };
    const ready = {
      channel: 'avibe.vault.crypto',
      version: 2,
      type: 'ready',
      build,
      capabilities: { operations: ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease'] },
    };
    const accepted = { accepted: true, channel: 'avibe.vault.crypto', version: 2, sandboxOrigin: VAULT_SANDBOX_ORIGIN, build };
    const clientPromise = webPage.client.VaultSandboxClient.create();
    await vi.waitFor(() => expect(document.querySelectorAll('iframe').length).toBeGreaterThanOrEqual(2));
    const iframes = document.querySelectorAll('iframe');
    const iframe = iframes[iframes.length - 1] as HTMLIFrameElement;
    vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation((message) => {
      if (message.op === 'handshake') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto', version: 2, id: message.id, ok: true, result: accepted,
        }));
      } else if (message.op === 'approveRelease') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto',
          version: 2,
          id: message.id,
          ok: false,
          error: {
            code: 'passkey_prf_mismatch',
            message: 'PRF output mismatch',
            diagnostics: {
              auth_flags: { up: true, uv: true, be: true, bs: true, extra: 'ignored' },
              factor_match: 'matched',
              copy_index: 1,
              prf_output: 'deadbeef',
            },
          },
        }));
      }
    });
    sandboxMessage(iframe, ready);
    const liveClient = await clientPromise;
    const req = liveClient.approveRelease({ items: [] });
    await expect(req).rejects.toMatchObject({
      code: 'passkey_prf_mismatch',
      diagnostics: {
        auth_flags: { up: true, uv: true, be: true, bs: true },
        factor_match: 'matched',
        copy_index: 1,
      },
    });
    const diagCalls = webPage.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
    expect(diagCalls).toHaveLength(1);
    const body = JSON.parse(String(diagCalls[0][1]?.body));
    expect(body).toMatchObject({
      flow: 'approve_release',
      outcome_code: 'passkey_prf_mismatch',
      auth_flags: { up: true, uv: true, be: true, bs: true },
      factor_match: 'matched',
      copy_index: 1,
    });
    expect(body).not.toHaveProperty('prf_output');
    liveClient.destroy();
  });

  it('preserves boolean madePasskey across postMessage RPC error serialization', async () => {
    const webPage = await freshPage('browser');
    stubReleaseFetch();
    const build = { buildHash: VAULT_SANDBOX_EXPECTED_BUILD_HASH, sandboxVersion: VAULT_SANDBOX_VERSION };
    const ready = {
      channel: 'avibe.vault.crypto',
      version: 2,
      type: 'ready',
      build,
      capabilities: { operations: ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease'] },
    };
    const accepted = { accepted: true, channel: 'avibe.vault.crypto', version: 2, sandboxOrigin: VAULT_SANDBOX_ORIGIN, build };
    const clientPromise = webPage.client.VaultSandboxClient.create();
    await vi.waitFor(() => expect(document.querySelectorAll('iframe').length).toBeGreaterThanOrEqual(2));
    const iframes = document.querySelectorAll('iframe');
    const iframe = iframes[iframes.length - 1] as HTMLIFrameElement;
    vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation((message) => {
      if (message.op === 'handshake') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto', version: 2, id: message.id, ok: true, result: accepted,
        }));
      } else if (message.op === 'unlock') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto',
          version: 2,
          id: message.id,
          ok: false,
          error: {
            code: 'passkey_rotate_expired',
            message: 'passkey rotation expired',
            retryable: true,
            madePasskey: true,
          },
        }));
      }
    });
    sandboxMessage(iframe, ready);
    const liveClient = await clientPromise;
    await expect(liveClient.unlock({ wrapMeta: '{"v":1,"copies":[]}' })).rejects.toMatchObject({
      code: 'passkey_rotate_expired',
      retryable: true,
      madePasskey: true,
    });
    liveClient.destroy();
  });

  it('preserves driftedCopyIndices and sanitized driftedDiagnostics on VaultSandboxError and logs every diagnostic to vault_audit', async () => {
    const webPage = await freshPage('browser');
    stubReleaseFetch();
    const build = { buildHash: VAULT_SANDBOX_EXPECTED_BUILD_HASH, sandboxVersion: VAULT_SANDBOX_VERSION };
    const ready = {
      channel: 'avibe.vault.crypto',
      version: 2,
      type: 'ready',
      build,
      capabilities: { operations: ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease'] },
    };
    const accepted = { accepted: true, channel: 'avibe.vault.crypto', version: 2, sandboxOrigin: VAULT_SANDBOX_ORIGIN, build };
    const clientPromise = webPage.client.VaultSandboxClient.create();
    await vi.waitFor(() => expect(document.querySelectorAll('iframe').length).toBeGreaterThanOrEqual(2));
    const iframes = document.querySelectorAll('iframe');
    const iframe = iframes[iframes.length - 1] as HTMLIFrameElement;
    vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation((message) => {
      if (message.op === 'handshake') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto', version: 2, id: message.id, ok: true, result: accepted,
        }));
      } else if (message.op === 'approveRelease') {
        queueMicrotask(() => sandboxMessage(iframe, {
          channel: 'avibe.vault.crypto',
          version: 2,
          id: message.id,
          ok: false,
          error: {
            code: 'passkey_prf_mismatch',
            message: 'both passkeys failed',
            driftedCopyIndices: [0, 1],
            driftedDiagnostics: [
              { factor_match: 'matched', copy_index: 0, auth_flags: { up: true, uv: true, be: true, bs: true }, prf_output: 'secret' },
              { factor_match: 'matched', copy_index: 1, auth_flags: { up: true, uv: true, be: true, bs: true } },
            ],
          },
        }));
      }
    });
    sandboxMessage(iframe, ready);
    const liveClient = await clientPromise;
    await expect(liveClient.approveRelease({ items: [] })).rejects.toMatchObject({
      code: 'passkey_prf_mismatch',
      driftedCopyIndices: [0, 1],
      driftedDiagnostics: [
        { factor_match: 'matched', copy_index: 0, auth_flags: { up: true, uv: true, be: true, bs: true } },
        { factor_match: 'matched', copy_index: 1, auth_flags: { up: true, uv: true, be: true, bs: true } },
      ],
    });
    await vi.waitFor(() => {
      const diagCalls = webPage.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
      expect(diagCalls).toHaveLength(2);
    });
    const bodies = webPage.diagnostics.mock.calls
      .filter(([url]) => url === '/api/vault/passkey-diagnostics')
      .map(([, init]) => JSON.parse(String(init?.body)));
    expect(bodies.map((b) => b.copy_index)).toEqual([0, 1]);
    expect(bodies[0]).not.toHaveProperty('prf_output');
    liveClient.destroy();
  });

  it.each(['browser', 'desktop'] as const)('does not report failures from %s', async (shell) => {
    const page = await freshPage(shell);
    await page.step('setup', failure('setup_failed'));
    await page.step('setup', failure('setup_window_closed'));
    expect(page.diagnostics).not.toHaveBeenCalled();
  });

  it('records a closed Desktop setup window once and lets setup retry in the app', async () => {
    const page = await freshPage('in-app');
    await page.step('setup', failure('setup_window_closed'));
    expect(page.handoff()).toBeNull();
    expect(page.diagnostics).toHaveBeenCalledExactlyOnceWith(
      '/api/vault/desktop-passkey-handoff',
      expect.objectContaining({
        body: JSON.stringify({ operation: 'setup', stage: 'present', code: 'setup_window_closed' }),
      }),
    );
    await page.step('setup', null);
    expect(page.diagnostics).toHaveBeenCalledTimes(1);
  });

  it('reports a refused approval window to both diagnostics and desktop handoff without dispatching an approval request', async () => {
    const page = await freshPage('in-app');
    stubReleaseFetch();
    vi.spyOn(window, 'open').mockReturnValue(null);
    expect(page.client.openVaultAuthorizationWindow()).toBeNull();
    expect(page.postMessage).not.toHaveBeenCalled();
    const handoffCalls = page.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/desktop-passkey-handoff');
    const diagCalls = page.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
    expect(handoffCalls).toHaveLength(1);
    expect(handoffCalls[0]).toEqual([
      '/api/vault/desktop-passkey-handoff',
      expect.objectContaining({
        body: JSON.stringify({ operation: 'approval', stage: 'window_open', code: 'authorization_popup_blocked' }),
      }),
    ]);
    expect(diagCalls).toHaveLength(1);
    expect(JSON.parse(String(diagCalls[0][1]?.body))).toMatchObject({
      flow: 'approval',
      outcome_code: 'authorization_popup_blocked',
    });
  });

  it('reports a blocked authorization window on web with an explicit flow and no desktop handoff', async () => {
    const webPage = await freshPage('browser');
    stubReleaseFetch();
    vi.spyOn(window, 'open').mockReturnValue(null);
    expect(webPage.client.openVaultAuthorizationWindow('reveal')).toBeNull();
    expect(webPage.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/desktop-passkey-handoff')).toHaveLength(0);
    const webDiagCalls = webPage.diagnostics.mock.calls.filter(([url]) => url === '/api/vault/passkey-diagnostics');
    expect(webDiagCalls).toHaveLength(1);
    expect(JSON.parse(String(webDiagCalls[0][1]?.body))).toMatchObject({
      flow: 'reveal',
      outcome_code: 'authorization_popup_blocked',
      source_surface: 'web',
    });
  });

  // The protected seed-phrase window reports a refused passkey as its own cancel, so there that
  // cancel follows the same rule; elsewhere closing the window is only ever the user's choice.
  it('counts the seed-phrase window cancel like a passkey cancel', async () => {
    const page = await freshPage('in-app');
    await page.step('sealHdWallet', failure('authorization_cancelled'));
    expect(page.handoff()).toBeNull();
    await page.step('sealHdWallet', failure('authorization_cancelled'));
    expect(page.handoff()).toBe('fallback');
  });

  // A reserved window that is still open when the sandbox iframe reports `authorization_window_closed`
  // never paired (never a user cancel): close the lingering popup and switch to the browser on the
  // 1st occurrence instead of waiting for two stalls.
  it('closes the lingering popup and moves to the browser on the first open-window pairing timeout', async () => {
    const page = await freshPage('in-app');
    const reserved = page.reserveWindow();
    await page.step('approveRelease', failure('authorization_window_closed'), { authorizationWindow: reserved.id });
    expect(reserved.popup.close).toHaveBeenCalledTimes(1);
    expect(reserved.popup.closed).toBe(true);
    expect(page.handoff()).toBe('fallback');
  });

  it('never counts cancelling in an approval window as a refusal', async () => {
    const page = await freshPage('in-app');
    await page.step('approveRelease', failure('authorization_cancelled'), { authorizationWindow: page.reserveWindow().id });
    await page.step('approveRelease', failure('authorization_cancelled'), { authorizationWindow: page.reserveWindow().id });
    expect(page.handoff()).toBeNull();
  });

  // Without a window this page reserved, a closed window is the sandbox's own: only the user closes it.
  it('never counts closing a window the sandbox opened itself', async () => {
    const page = await freshPage('in-app');
    await page.step('approveRelease', failure('authorization_window_closed'));
    await page.step('approveRelease', failure('authorization_window_closed'));
    expect(page.handoff()).toBeNull();
  });

  it('starts counting cancels again after a passkey step succeeds', async () => {
    const page = await freshPage('in-app');
    await page.step('unlock', failure('passkey_cancelled'));
    await page.step('unlock', null);
    await page.step('reveal', failure('passkey_cancelled'));
    expect(page.handoff()).toBeNull();
  });

  it('ignores steps that never ask for the passkey', async () => {
    const page = await freshPage('in-app');
    await page.step('status', failure('sandbox_error'));
    expect(page.handoff()).toBeNull();
  });

  it.each([
    ['a desktop shell without the capability', 'desktop' as const, 'desktop'],
    ['a browser', 'browser' as const, null],
  ])('changes nothing in %s', async (_label, shell, expected) => {
    const page = await freshPage(shell);
    expect(page.handoff()).toBe(expected);
    await page.step('approveRelease', failure('authorization_popup_blocked'));
    expect(page.handoff()).toBe(expected);
  });

  // Only the attempt that moved the page reports it; its surface then shows the hand-off note.
  it('names the failure that moved the page, and refuses later steps without asking the sandbox', async () => {
    const page = await freshPage('in-app');
    const moved = await page.step('approveRelease', failure('authorization_popup_blocked'));
    expect(page.isFallback(moved)).toBe(true);
    expect(page.isFallback(new Error('grant refused'))).toBe(false);
    const posted = page.postMessage.mock.calls.length;
    const refused = page.instance.request('unlock', {}, {});
    await expect(refused).rejects.toMatchObject({ code: 'sandbox_browser_required' });
    expect(page.isFallback(await refused.catch((error: unknown) => error))).toBe(true);
    expect(page.postMessage.mock.calls.length).toBe(posted);
  });

  it('moves to the browser when the app does not open the sandbox window', async () => {
    const page = await freshPage('in-app');
    stubReleaseFetch();
    vi.spyOn(window, 'open').mockReturnValue(null);
    expect(page.client.openVaultAuthorizationWindow()).toBeNull();
    expect(page.handoff()).toBe('fallback');
  });

  // A reserved window that already reads closed was closed by the user, or declined by the app
  // while it was not in front (A2's contract). Trying again works, so it is only ever a cancel.
  it('never counts a reserved window that reads closed', async () => {
    const page = await freshPage('in-app');
    for (const op of ['approveRelease', 'sign']) {
      const reserved = page.reserveWindow();
      await page.step(op, failure('authorization_window_closed'), { authorizationWindow: reserved.id }, () => { reserved.popup.closed = true; });
    }
    expect(page.handoff()).toBeNull();
  });
});

// An approval or turn-off whose reserved window closed (the user closed it, or the app declined to
// show it) ends a few seconds later instead of after the frame's 30-second pairing timeout. Neither
// shows anything or waits on the user once its window has confirmed. A reveal does (the value is on
// screen until the user is done), and a signature's context is the request's own, so neither of
// those ever ends early.
describe('VaultSandboxClient request whose reserved window closed', () => {
  async function pending(op: string) {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(instance, {
      iframe, backdrop: null, pending: new Map(), readyPromise: Promise.resolve({}), handshaken: true,
      modalVisible: false, interactiveRequests: new Set(), surfaceRefreshTimer: null,
    });
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);
    stubReleaseFetch();
    const popup = stubBlankPopup();
    const authorization = openVaultAuthorizationWindow()!;
    const settled = vi.fn();
    // The interactive deadline the client gives these steps.
    const result = instance.request(op, {}, { interactive: true, authorizationWindow: authorization.id, timeoutMs: 5 * 60_000 });
    result.then((value) => settled({ value }), (error: unknown) => settled({ error }));
    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const id = (postMessage.mock.calls[0][0] as { id: string }).id;
    vi.spyOn(instance, 'startSurfaceRefresh').mockImplementation(() => undefined);
    // The sandbox's own events, as it posts them to this page.
    const sandboxEvent = (event: 'ui.show' | 'ui.hide') =>
      (instance as unknown as { handleEvent: (message: { event: string }) => void }).handleEvent({ event });
    return { instance, popup, settled, sandboxEvent, answer: (value: unknown) => instance.pending.get(id)?.resolve(value) };
  }

  afterEach(() => {
    vi.useRealTimers();
  });

  it('ends an approval soon after its window closed, and drops an answer that comes later', async () => {
    const step = await pending('approveRelease');
    step.popup.closed = true;
    await vi.advanceTimersByTimeAsync(2_000);
    expect(step.settled).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(2_000);
    expect(step.settled).toHaveBeenCalledWith({ error: expect.objectContaining({ code: 'authorization_window_closed' }) });
    expect(step.instance.pending.size).toBe(0);
    step.answer({ blindBoxes: [{}] });
    await vi.advanceTimersByTimeAsync(0);
    expect(step.settled).toHaveBeenCalledTimes(1);
  });

  // The sandbox window closes itself after a confirmed approval, just before its answer arrives.
  it('keeps the answer of an approval whose window closed itself', async () => {
    const step = await pending('approveRelease');
    step.popup.closed = true;
    await vi.advanceTimersByTimeAsync(1_000);
    step.answer({ blindBoxes: [{}] });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(step.settled).toHaveBeenCalledTimes(1);
    expect(step.settled).toHaveBeenCalledWith({ value: { blindBoxes: [{}] } });
  });

  // A frame that asks for its slot after the window closed (an approval that must confirm again
  // after the vault locked mid-step) is waiting on the user, so the step is not over.
  it('never ends an approval while the frame shows something', async () => {
    const step = await pending('approveRelease');
    step.popup.closed = true;
    step.sandboxEvent('ui.show');
    await vi.advanceTimersByTimeAsync(10_000);
    expect(step.settled).not.toHaveBeenCalled();
    expect(step.instance.modalVisible).toBe(true);
  });

  // The sandbox's own order for a reveal it shows in this page's frame: the window confirms and
  // closes itself, the frame shows the value, and the answer comes after the user's Done.
  it('never ends a reveal whose value is on screen in the frame', async () => {
    const step = await pending('reveal');
    step.popup.closed = true;
    step.sandboxEvent('ui.show');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(step.settled).not.toHaveBeenCalled();
    expect(step.instance.modalVisible).toBe(true);
    step.sandboxEvent('ui.hide');
    step.answer({ completed: true });
    await vi.advanceTimersByTimeAsync(0);
    expect(step.settled).toHaveBeenCalledWith({ value: { completed: true } });
  });

  // A sandbox that shows the value in the secure window itself keeps that window open while it is
  // shown and answers after the user closes it, with nothing in the frame.
  it('never ends a reveal whose value is on screen in its window, nor after the user closed it', async () => {
    const step = await pending('reveal');
    await vi.advanceTimersByTimeAsync(60_000);
    step.popup.closed = true;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(step.settled).not.toHaveBeenCalled();
    step.answer({ completed: true });
    await vi.advanceTimersByTimeAsync(0);
    expect(step.settled).toHaveBeenCalledWith({ value: { completed: true } });
  });

  it('never ends a signature early', async () => {
    const step = await pending('sign');
    step.popup.closed = true;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(step.settled).not.toHaveBeenCalled();
    step.answer({ signature: 'sig' });
    await vi.advanceTimersByTimeAsync(0);
    expect(step.settled).toHaveBeenCalledWith({ value: { signature: 'sig' } });
  });
});

describe('the secure window opens at a fixed size, centered over the Avibe window', () => {
  it('computes the same size every time and centers it on the opener', () => {
    vi.stubGlobal('screenX', 100);
    vi.stubGlobal('screenY', 50);
    vi.stubGlobal('outerWidth', 1440);
    vi.stubGlobal('outerHeight', 900);
    expect(authorizationWindowFeatures()).toBe('popup,width=520,height=760,left=560,top=120');
    // Never off the left or top edge, even from a small window.
    vi.stubGlobal('screenX', 0);
    vi.stubGlobal('screenY', 0);
    vi.stubGlobal('outerWidth', 400);
    vi.stubGlobal('outerHeight', 500);
    expect(authorizationWindowFeatures()).toBe('popup,width=520,height=760,left=0,top=0');
    // A display left of the primary one has negative coordinates: the window stays on it.
    vi.stubGlobal('screen', { availLeft: -1440, availTop: 0, availWidth: 1440, availHeight: 900 });
    vi.stubGlobal('screenX', -1440);
    vi.stubGlobal('screenY', 0);
    vi.stubGlobal('outerWidth', 1440);
    vi.stubGlobal('outerHeight', 900);
    expect(authorizationWindowFeatures()).toBe('popup,width=520,height=760,left=-980,top=70');
    // Kept within that screen, not pushed off its right edge.
    vi.stubGlobal('screenX', -400);
    expect(authorizationWindowFeatures()).toBe('popup,width=520,height=760,left=-520,top=70');
    vi.unstubAllGlobals();
  });
});

describe('VaultSandboxClient authorizeStandardReveal', () => {
  const context = {
    v: 1 as const,
    purpose: 'vault-standard-reveal' as const,
    challengeId: 'stdrev_123456',
    origin: 'https://sandbox.avibe.bot',
    rpId: 'sandbox.avibe.bot',
    nonce: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    expiresAt: '2026-12-12T06:00:00.000Z',
    recipientPublicKeySha256: '0'.repeat(64),
    target: { secretId: 'sec_1', name: 'PHONE_PROXY_PASSWORD', fields: ['value'] },
    factors: [{ factorId: 'fac_1', credentialId: 'Y3JlZA==' }],
  };
  const validResult = {
    challengeId: 'stdrev_123456',
    assertion: {
      id: 'Y3JlZA',
      rawId: 'Y3JlZA==',
      type: 'public-key' as const,
      response: {
        clientDataJSON: 'Y2xpZW50',
        authenticatorData: 'YXV0aA==',
        signature: 'c2ln',
        userHandle: null,
      },
    },
  };
  const client = (operations: string[], result?: unknown) => {
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    instance.readyPromise = Promise.resolve({ type: 'ready', capabilities: { operations } });
    const request = vi.spyOn(instance, 'request').mockResolvedValue(result as never);
    return { instance: instance as unknown as VaultSandboxClient, request };
  };

  it('sends {context} with the authorization window id and returns the checked assertion', async () => {
    const { instance, request } = client(['status', 'authorizeStandardReveal'], validResult);
    await expect(instance.authorizeStandardReveal({ context }, 'win-std')).resolves.toEqual(validResult);
    expect(request).toHaveBeenCalledExactlyOnceWith(
      'authorizeStandardReveal',
      { context },
      { timeoutMs: 300_000, interactive: true, authorizationWindow: 'win-std' },
    );
  });

  it('fails with standard_reveal_unavailable when the build does not advertise the op', async () => {
    const { instance, request } = client(['status', 'unlock']);
    await expect(instance.authorizeStandardReveal({ context }, 'win-std')).rejects.toMatchObject({
      code: 'standard_reveal_unavailable',
    });
    expect(request).not.toHaveBeenCalled();
  });

  it('rejects a malformed assertion payload with standard_reveal_result_invalid', async () => {
    const { instance } = client(['status', 'authorizeStandardReveal'], { challengeId: 'stdrev_123456' });
    await expect(instance.authorizeStandardReveal({ context }, 'win-std')).rejects.toMatchObject({
      code: 'standard_reveal_result_invalid',
    });
  });

  it('serializes failover passkeyKeys as strict uiContext.keys ONLY when sandbox advertises resolvePasskeyRotateExpired (omitting null createdAt and omitting uiContext on older pins)', async () => {
    const passkeyKeys = [
      { providerId: 'apple_passwords', createdAt: null },
      { providerId: '1password', createdAt: '2026-12-27T00:00:00Z' },
    ];
    const expectedUiContext = {
      keys: [
        { providerId: 'apple_passwords' },
        { providerId: '1password', createdAt: '2026-12-27T00:00:00Z' },
      ],
    };

    // Newer sandbox (#72): advertises resolvePasskeyRotateExpired -> attaches strict uiContext.keys.
    const newer = client(
      ['status', 'unlock', 'approveRelease', 'reveal', 'sign', 'resolvePasskeyRotateExpired'],
      { state: 'unlocked', blindBoxes: [], completed: true, signature: '0x12' },
    );

    await newer.instance.unlock({ wrapMeta: '{"v":1,"copies":[]}', passkeyKeys });
    expect(newer.request.mock.calls[0]?.[0]).toBe('unlock');
    expect(newer.request.mock.calls[0]?.[1]).toMatchObject({ uiContext: expectedUiContext });
    expect(newer.request.mock.calls[0]?.[1]).not.toHaveProperty('passkeyKeys');

    await newer.instance.approveRelease({ items: [], passkeyKeys }, 'win-1');
    expect(newer.request.mock.calls[1]?.[0]).toBe('approveRelease');
    expect(newer.request.mock.calls[1]?.[1]).toEqual({ items: [], uiContext: expectedUiContext });

    await newer.instance.reveal({ items: [], defaultFieldLabel: 'Secret', passkeyKeys }, 'win-2');
    expect(newer.request.mock.calls[2]?.[0]).toBe('reveal');
    expect(newer.request.mock.calls[2]?.[1]).toEqual({
      items: [],
      defaultFieldLabel: 'Secret',
      uiContext: expectedUiContext,
    });

    await newer.instance.sign(
      {
        material: { name: 'KEY', envelope: { ciphertext: 'c', nonce: 'n', wrap_meta: '{}' } },
        scheme: 'secp256k1',
        signingContext: {},
        context: {} as never,
        passkeyKeys,
      },
      'win-3',
    );
    expect(newer.request.mock.calls[3]?.[0]).toBe('sign');
    expect(newer.request.mock.calls[3]?.[1]).toMatchObject({ uiContext: expectedUiContext });
    expect(newer.request.mock.calls[3]?.[1]).not.toHaveProperty('passkeyKeys');

    // Older / rolled-back sandbox (06c70f76): lacks resolvePasskeyRotateExpired -> OMITS uiContext
    // completely so strict signRequest/revealRequest never reject unknown fields.
    const older = client(
      ['status', 'unlock', 'approveRelease', 'reveal', 'sign'],
      { state: 'unlocked', blindBoxes: [], completed: true, signature: '0x12' },
    );
    await older.instance.unlock({ wrapMeta: '{"v":1,"copies":[]}', passkeyKeys });
    await older.instance.approveRelease({ items: [], passkeyKeys }, 'win-1');
    await older.instance.reveal({ items: [], defaultFieldLabel: 'Secret', passkeyKeys }, 'win-2');
    await older.instance.sign(
      {
        material: { name: 'KEY', envelope: { ciphertext: 'c', nonce: 'n', wrap_meta: '{}' } },
        scheme: 'secp256k1',
        signingContext: {},
        context: {} as never,
        passkeyKeys,
      },
      'win-3',
    );
    for (const call of older.request.mock.calls) {
      expect(call[1]).not.toHaveProperty('uiContext');
      expect(call[1]).not.toHaveProperty('passkeyKeys');
    }

    // Strips unknown/untrusted fields from `driftedDiagnostics` on successful failover responses.
    const diagClient = client(
      ['status', 'approveRelease', 'resolvePasskeyRotateExpired'],
      {
        blindBoxes: [],
        copyIndex: 1,
        driftedCopyIndices: [0],
        driftedDiagnostics: [
          {
            factor_match: 'matched',
            copy_index: 0,
            auth_flags: { up: true, uv: true, be: true, bs: true, raw_secret: 'drop-me' },
            prf_output: 'deadbeef',
          },
        ],
      },
    );
    const res = await diagClient.instance.approveRelease({ items: [] }, 'win-diag');
    expect(res.copyIndex).toBe(1);
    expect(res.driftedDiagnostics).toEqual([
      {
        factor_match: 'matched',
        copy_index: 0,
        auth_flags: { up: true, uv: true, be: true, bs: true },
      },
    ]);
  });

  it('forwards existingAaguid on passkeyRotate RPCs ONLY when defined and validates confirmUnverifiedStore as boolean', async () => {
    const rotateOps = [
      'status',
      'authorizePasskeyRotate',
      'createReplacementPasskey',
      'verifyReplacementPasskey',
      'cancelPasskeyRotate',
    ];
    const rotateContext = {
      v: 1 as const,
      purpose: 'vault-passkey-rotate-authorize' as const,
      rotationId: 'rot_1',
      challengeId: 'chg_1',
      nonce: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
      expiresAt: '2026-12-29T06:00:00.000Z',
      rpId: 'sandbox.avibe.bot',
      origin: 'https://sandbox.avibe.bot',
      vaultHost: 'localhost',
      protectedCount: 1,
      oldRootSha256: '0'.repeat(64),
      factors: [{ factorId: 'fac_1', credentialId: 'Y3JlZA==' }],
    };
    const validAuthz = {
      rotationId: 'rot_1',
      challengeId: 'chg_1',
      assertion: validResult.assertion,
    };
    const validCreate = {
      rotationId: 'rot_1',
      newWrapMeta: '{"v":1,"copies":[]}',
      registration: {
        challenge_id: 'reg_1',
        credential: { id: 'cred', rawId: 'Y3JlZA==', type: 'public-key' as const, response: {} },
      },
      tag1: 'a'.repeat(64),
      confirmUnverifiedStore: true,
    };

    // 1. Legacy 1-key rotation (existingAaguid omitted): ZERO extra fields sent to pinned 06c70f76!
    const legacyAuthz = client(rotateOps, validAuthz);
    await legacyAuthz.instance.authorizePasskeyRotate({ context: rotateContext, wrapMeta: '{"v":1}' }, 'win-1');
    expect(legacyAuthz.request.mock.calls[0]?.[1]).toEqual({ context: rotateContext, wrapMeta: '{"v":1}' });
    expect(legacyAuthz.request.mock.calls[0]?.[1]).not.toHaveProperty('existingAaguid');

    const legacyCreate = client(rotateOps, validCreate);
    const created = await legacyCreate.instance.createReplacementPasskey({
      rotationId: 'rot_1',
      serverNonce: 'srv_1',
      vaultUserHandle: 'vh_1',
      authzRegistrationOptions: { challenge_id: 'reg_1' },
    });
    expect(created).toMatchObject({ confirmUnverifiedStore: true });
    expect(legacyCreate.request.mock.calls[0]?.[1]).not.toHaveProperty('existingAaguid');

    // 2. Explicit 2-key mode with uppercase/whitespace existingAaguid: normalized to lowercase canonical UUID.
    const twoKeyAuthz = client(rotateOps, validAuthz);
    await twoKeyAuthz.instance.authorizePasskeyRotate(
      {
        context: rotateContext,
        wrapMeta: '{"v":1}',
        existingProviderId: 'apple_passwords',
        existingAaguid: '  FBFC3007-154E-4ECC-8C0B-6E020557D7BD ',
      },
      'win-2',
    );
    expect(twoKeyAuthz.request.mock.calls[0]?.[1]).toEqual({
      context: rotateContext,
      wrapMeta: '{"v":1}',
      existingProviderId: 'apple_passwords',
      existingAaguid: 'fbfc3007-154e-4ecc-8c0b-6e020557d7bd',
    });

    // 3. Null, empty, or malformed existingAaguid is omitted (never sent as null/garbage to sandbox).
    for (const badAaguid of [null, '', '  ', 'not-a-uuid']) {
      const sanitizedAuthz = client(rotateOps, validAuthz);
      await sanitizedAuthz.instance.authorizePasskeyRotate(
        {
          context: rotateContext,
          wrapMeta: '{"v":1}',
          existingProviderId: null,
          existingAaguid: badAaguid,
        },
        'win-3',
      );
      expect(sanitizedAuthz.request.mock.calls[0]?.[1]).toEqual({
        context: rotateContext,
        wrapMeta: '{"v":1}',
        existingProviderId: null,
      });
      expect(sanitizedAuthz.request.mock.calls[0]?.[1]).not.toHaveProperty('existingAaguid');

      const sanitizedCreate = client(rotateOps, validCreate);
      await sanitizedCreate.instance.createReplacementPasskey({
        rotationId: 'rot_1',
        serverNonce: 'srv_1',
        vaultUserHandle: 'vh_1',
        authzRegistrationOptions: { challenge_id: 'reg_1' },
        existingProviderId: null,
        existingAaguid: badAaguid,
      });
      expect(sanitizedCreate.request.mock.calls[0]?.[1]).toEqual({
        rotationId: 'rot_1',
        serverNonce: 'srv_1',
        vaultUserHandle: 'vh_1',
        authzRegistrationOptions: { challenge_id: 'reg_1' },
        existingProviderId: null,
      });
      expect(sanitizedCreate.request.mock.calls[0]?.[1]).not.toHaveProperty('existingAaguid');
    }

    // 4. Rejects non-boolean confirmUnverifiedStore from sandbox.
    const badCreate = client(rotateOps, { ...validCreate, confirmUnverifiedStore: 'true' });
    await expect(
      badCreate.instance.createReplacementPasskey({
        rotationId: 'rot_1',
        serverNonce: 'srv_1',
        vaultUserHandle: 'vh_1',
        authzRegistrationOptions: { challenge_id: 'reg_1' },
      }),
    ).rejects.toMatchObject({ code: 'passkey_rotate_result_invalid' });
  });
});

// Built vault-sandbox forbids any query string on its versioned document URL. Cold reloads reuse
// the still-open popup by hopping through `about:blank` to unload Sandbox #1, then navigating to
// the clean fragment-only sandbox URL for Sandbox #2.
describe('VaultAuthorizationWindow cold reload via about:blank', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  function setupSandbox2Client() {
    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(instance, {
      iframe,
      backdrop: null,
      pending: new Map(),
      readyPromise: Promise.resolve({}),
      handshaken: true,
      modalVisible: false,
      interactiveRequests: new Set(),
      surfaceRefreshTimer: null,
    });
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);
    return { instance, postMessage };
  }

  function makeCrossOriginPopup() {
    let crossOrigin = false;
    let currentHref = 'about:blank';
    let blankReadyState: DocumentReadyState = 'complete';
    const blankDoc = document.implementation.createHTMLDocument('');
    Object.defineProperty(blankDoc, 'readyState', {
      configurable: true,
      get: () => blankReadyState,
    });
    const securityError = (): never => {
      throw new DOMException('Blocked a frame with origin from accessing a cross-origin frame.', 'SecurityError');
    };
    const replace = vi.fn((nextUrl: string) => {
      if (nextUrl.startsWith(VAULT_SANDBOX_ORIGIN)) {
        crossOrigin = true;
        currentHref = nextUrl;
      }
    });
    const location = {
      get href(): string {
        if (crossOrigin) securityError();
        return currentHref;
      },
      replace,
    };
    const popup = {
      closed: false,
      location,
      get document(): Document {
        if (crossOrigin) securityError();
        return blankDoc;
      },
      close: vi.fn(function () { popup.closed = true; }),
    };
    vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    return {
      popup,
      blankDoc,
      replace,
      commitSameOriginAboutBlank(readyState: DocumentReadyState = 'complete') {
        crossOrigin = false;
        currentHref = 'about:blank';
        blankReadyState = readyState;
      },
    };
  }

  function assertCleanSandboxUrl(rawUrl: string, expectedId: string): void {
    const url = new URL(rawUrl);
    expect(url.origin + url.pathname).toBe(VAULT_SANDBOX_IFRAME_URL);
    expect(url.search).toBe('');
    const hashParams = new URLSearchParams(url.hash.slice(1));
    expect(hashParams.get('mode')).toBe('authorize');
    expect(hashParams.get('id')).toBe(expectedId);
  }

  it('hops through about:blank on fast same-origin commit and navigates with fragment-only URL (no query string)', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    vi.spyOn(i18next, 't').mockReturnValue('Loading secure window...' as never);
    stubReleaseFetch();
    const { popup, blankDoc, replace, commitSameOriginAboutBlank } = makeCrossOriginPopup();

    const firstWindow = openVaultAuthorizationWindow()!;
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    assertCleanSandboxUrl(replace.mock.calls[0][0], firstWindow.id);
    blankDoc.body.replaceChildren();
    blankDoc.title = '';

    const reloadSameWindow = firstWindow.detachForColdReload?.();
    expect(reloadSameWindow).toBeTypeOf('function');
    resetVaultSandboxClient();
    expect(popup.closed).toBe(false);

    replace.mockClear();
    const reloaded = reloadSameWindow!()!;
    expect(reloaded).not.toBeNull();
    // Immediately hops to about:blank first; does not navigate to Sandbox #2 while still cross-origin.
    expect(replace).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');

    const { instance, postMessage } = setupSandbox2Client();
    const pending = instance.request<{ verified: boolean }>(
      'verifyReplacementPasskey',
      {},
      { interactive: true, authorizationWindow: reloaded.id },
    );
    await vi.advanceTimersByTimeAsync(15);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // Same-origin about:blank while still loading does not resolve prematurely.
    commitSameOriginAboutBlank('loading');
    await vi.advanceTimersByTimeAsync(15);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // Browser finishes committing same-origin about:blank well before the 2000ms opaque fallback.
    commitSameOriginAboutBlank('complete');
    await vi.advanceTimersByTimeAsync(15);
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(2));

    expect(blankDoc.body.querySelector('p')?.textContent).toBe('Loading secure window...');
    expect(blankDoc.title).toBe('Loading secure window...');
    expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');
    assertCleanSandboxUrl(replace.mock.calls[1][0], reloaded.id);

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const [wire] = postMessage.mock.calls[0];
    expect(wire).toMatchObject({ op: 'verifyReplacementPasskey', authorizationWindow: reloaded.id });
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ verified: true });
    await expect(pending).resolves.toEqual({ verified: true });
    reloaded.close();
  });

  it('falls back after the bounded timer when about:blank stays opaque/cross-origin and still navigates without query params', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    stubReleaseFetch();
    const { replace } = makeCrossOriginPopup();

    const firstWindow = openVaultAuthorizationWindow()!;
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));

    const reloadSameWindow = firstWindow.detachForColdReload!()!;
    resetVaultSandboxClient();
    replace.mockClear();

    const reloaded = reloadSameWindow()!;
    expect(replace).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');

    const { instance, postMessage } = setupSandbox2Client();
    const pending = instance.request<{ verified: boolean }>(
      'verifyReplacementPasskey',
      {},
      { interactive: true, authorizationWindow: reloaded.id },
    );

    // Still waiting past the old 250ms cap and right before the 2000ms opaque-origin fallback.
    await vi.advanceTimersByTimeAsync(250);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1_650);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // At 2000ms the bounded fallback resolves and navigates to clean fragment-only sandbox URL.
    await vi.advanceTimersByTimeAsync(100);
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(2));
    expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');
    assertCleanSandboxUrl(replace.mock.calls[1][0], reloaded.id);

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const [wire] = postMessage.mock.calls[0];
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ verified: true });
    await expect(pending).resolves.toEqual({ verified: true });
    reloaded.close();
  });

  it('resolves immediately on a slow same-origin about:blank commit at 800ms without waiting for 2000ms', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    vi.spyOn(i18next, 't').mockReturnValue('Loading secure window...' as never);
    stubReleaseFetch();
    const { blankDoc, replace, commitSameOriginAboutBlank } = makeCrossOriginPopup();

    const firstWindow = openVaultAuthorizationWindow()!;
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    blankDoc.body.replaceChildren();
    blankDoc.title = '';

    const reloadSameWindow = firstWindow.detachForColdReload!()!;
    resetVaultSandboxClient();
    replace.mockClear();

    const reloaded = reloadSameWindow()!;
    expect(replace).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');

    const { instance, postMessage } = setupSandbox2Client();
    const pending = instance.request<{ verified: boolean }>(
      'verifyReplacementPasskey',
      {},
      { interactive: true, authorizationWindow: reloaded.id },
    );

    // Still cross-origin past the old 250ms cap up to 785ms.
    await vi.advanceTimersByTimeAsync(785);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // Same-origin about:blank commits at ~800ms -> navigates immediately without waiting for 2000ms.
    commitSameOriginAboutBlank('complete');
    await vi.advanceTimersByTimeAsync(15);
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(2));
    expect(blankDoc.body.querySelector('p')?.textContent).toBe('Loading secure window...');
    expect(blankDoc.title).toBe('Loading secure window...');
    assertCleanSandboxUrl(replace.mock.calls[1][0], reloaded.id);

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const [wire] = postMessage.mock.calls[0];
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ verified: true });
    await expect(pending).resolves.toEqual({ verified: true });
    reloaded.close();
  });

  it('keeps waiting past 2000ms when same-origin about:blank is still loading and resolves once readyState completes', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    vi.spyOn(i18next, 't').mockReturnValue('Loading secure window...' as never);
    stubReleaseFetch();
    const { blankDoc, replace, commitSameOriginAboutBlank } = makeCrossOriginPopup();

    const firstWindow = openVaultAuthorizationWindow()!;
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    blankDoc.body.replaceChildren();
    blankDoc.title = '';

    const reloadSameWindow = firstWindow.detachForColdReload!()!;
    resetVaultSandboxClient();
    replace.mockClear();

    const reloaded = reloadSameWindow()!;
    const { instance, postMessage } = setupSandbox2Client();
    const pending = instance.request<{ verified: boolean }>(
      'verifyReplacementPasskey',
      {},
      { interactive: true, authorizationWindow: reloaded.id },
    );

    // Same-origin about:blank starts loading before 2000ms and is still loading at 2000ms.
    await vi.advanceTimersByTimeAsync(1_500);
    commitSameOriginAboutBlank('loading');
    await vi.advanceTimersByTimeAsync(500);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // Still loading at 2485ms -> does not jump early.
    await vi.advanceTimersByTimeAsync(485);
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // Finishes loading at 2500ms -> renders loading placeholder and navigates to Sandbox #2.
    commitSameOriginAboutBlank('complete');
    await vi.advanceTimersByTimeAsync(15);
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(2));
    expect(blankDoc.body.querySelector('p')?.textContent).toBe('Loading secure window...');
    assertCleanSandboxUrl(replace.mock.calls[1][0], reloaded.id);

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const [wire] = postMessage.mock.calls[0];
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ verified: true });
    await expect(pending).resolves.toEqual({ verified: true });
    reloaded.close();
  });

  it('bounds an indefinite same-origin about:blank loading state at the 5000ms ceiling', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    stubReleaseFetch();
    const { replace, commitSameOriginAboutBlank } = makeCrossOriginPopup();

    const firstWindow = openVaultAuthorizationWindow()!;
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));

    const reloadSameWindow = firstWindow.detachForColdReload!()!;
    resetVaultSandboxClient();
    replace.mockClear();

    const reloaded = reloadSameWindow()!;
    const { instance, postMessage } = setupSandbox2Client();
    const pending = instance.request<{ verified: boolean }>(
      'verifyReplacementPasskey',
      {},
      { interactive: true, authorizationWindow: reloaded.id },
    );

    await vi.advanceTimersByTimeAsync(1_500);
    commitSameOriginAboutBlank('loading');
    await vi.advanceTimersByTimeAsync(3_450); // 4950ms elapsed
    expect(replace).toHaveBeenCalledTimes(1);
    expect(postMessage).not.toHaveBeenCalled();

    // At 5000ms the bounded loading ceiling resolves and navigates to clean fragment-only sandbox URL.
    await vi.advanceTimersByTimeAsync(50);
    await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(2));
    assertCleanSandboxUrl(replace.mock.calls[1][0], reloaded.id);

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    const [wire] = postMessage.mock.calls[0];
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ verified: true });
    await expect(pending).resolves.toEqual({ verified: true });
    reloaded.close();
  });

  it.each([
    ['initial cross-origin wait', 'reset'],
    ['initial cross-origin wait', 'popup-close'],
    ['initial cross-origin wait', 'handle-close'],
    ['extended loading wait past 2000ms', 'reset'],
    ['extended loading wait past 2000ms', 'popup-close'],
    ['extended loading wait past 2000ms', 'handle-close'],
  ] as const)(
    'rejects cleanly with sandbox_reset and never navigates to sandbox during %s on %s',
    async (phase, mode) => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      stubReleaseFetch();
      const { popup, replace, commitSameOriginAboutBlank } = makeCrossOriginPopup();

      const firstWindow = openVaultAuthorizationWindow()!;
      await vi.waitFor(() => expect(replace).toHaveBeenCalledTimes(1));

      const reloadSameWindow = firstWindow.detachForColdReload!()!;
      resetVaultSandboxClient();
      replace.mockClear();

      const reloaded = reloadSameWindow()!;
      expect(replace).toHaveBeenCalledTimes(1);
      expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');

      const { instance, postMessage } = setupSandbox2Client();
      const pending = instance.request(
        'verifyReplacementPasskey',
        {},
        { interactive: true, authorizationWindow: reloaded.id },
      );
      const rejection = expect(pending).rejects.toMatchObject({ code: 'sandbox_reset' });

      if (phase === 'initial cross-origin wait') {
        await vi.advanceTimersByTimeAsync(15);
      } else {
        await vi.advanceTimersByTimeAsync(1_500);
        commitSameOriginAboutBlank('loading');
        await vi.advanceTimersByTimeAsync(1_000); // 2500ms elapsed, past 2000ms fallback
      }
      expect(replace).toHaveBeenCalledTimes(1);

      if (mode === 'reset') resetVaultSandboxClient();
      if (mode === 'popup-close') popup.closed = true;
      if (mode === 'handle-close') reloaded.close();

      await vi.advanceTimersByTimeAsync(300);
      await rejection;

      expect(replace).toHaveBeenCalledTimes(1);
      expect(replace).toHaveBeenNthCalledWith(1, 'about:blank');
      expect(postMessage).not.toHaveBeenCalled();
      expect(popup.closed).toBe(true);
    },
  );
});

describe('VaultSandboxClient slow browser popup navigation', () => {
  afterEach(() => {
    vi.useRealTimers();
    resetVaultSandboxClient();
  });

  it('allows an ordinary browser popup that takes 12s to leave about:blank and pair to succeed cleanly without closing at 10s', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
    stubReleaseFetch();

    let crossOrigin = false;
    const replace = vi.fn();
    const popup = {
      closed: false,
      location: {
        replace,
        get href(): string {
          if (crossOrigin) throw new DOMException('Blocked cross-origin frame', 'SecurityError');
          return 'about:blank';
        },
      },
      close: vi.fn(function () {
        popup.closed = true;
      }),
    };
    vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);

    const iframe = document.createElement('iframe');
    document.body.appendChild(iframe);
    const instance = Object.create(VaultSandboxClient.prototype) as TestVaultSandboxClient;
    Object.assign(instance, {
      iframe,
      backdrop: null,
      pending: new Map(),
      readyPromise: Promise.resolve({}),
      handshaken: true,
      modalVisible: false,
      interactiveRequests: new Set(),
      surfaceRefreshTimer: null,
    });
    const postMessage = vi.spyOn(iframe.contentWindow!, 'postMessage').mockImplementation(() => undefined);

    const authorization = openVaultAuthorizationWindow('passkey_change')!;
    const settled = vi.fn();
    const pending = instance.request(
      'authorizePasskeyRotate',
      {},
      { interactive: true, authorizationWindow: authorization.id, timeoutMs: 5 * 60_000 },
    );
    pending.then((value) => settled({ value }), (error: unknown) => settled({ error }));

    await vi.waitFor(() => expect(postMessage).toHaveBeenCalledTimes(1));
    expect(replace).toHaveBeenCalledTimes(1);

    // Popup remains on same-origin about:blank for 12s on a slow connection: must NOT close or reject at 10s.
    await vi.advanceTimersByTimeAsync(12_000);
    expect(popup.closed).toBe(false);
    expect(popup.close).not.toHaveBeenCalled();
    expect(settled).not.toHaveBeenCalled();

    // At 12s the popup finally leaves about:blank, pairs cross-origin, and completes the ceremony.
    crossOrigin = true;
    const [wire] = postMessage.mock.calls[0];
    const req = instance.pending.get((wire as { id: string }).id)!;
    window.clearTimeout(req.timer);
    req.resolve({ ok: true });
    await vi.advanceTimersByTimeAsync(0);
    expect(settled).toHaveBeenCalledWith({ value: { ok: true } });

    authorization.close();
    iframe.remove();
  });
});
