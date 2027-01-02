// @vitest-environment jsdom
// When an app that serves the sandbox itself still offers the browser for a refused passkey step.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

type Handoff = typeof import('./vaultBrowserHandoff');
const cancelled = { code: 'passkey_cancelled' };

/** The page as it is after a load: what it held in memory is gone, what it stored is not. `passkeys` are
 *  those of the vault it then finds. */
async function load(passkeys: string[] = ['mac-key']): Promise<Handoff> {
  vi.resetModules();
  const { setActiveProtectedVaultRoot } = await import('./vaultPasskeys');
  setActiveProtectedVaultRoot(passkeys.length
    ? JSON.stringify({ v: 1, copies: passkeys.map((credential_id) => ({ kind: 'passkey', credential_id })) }) : null, 1);
  return import('./vaultBrowserHandoff');
}

function shell(pages?: string[]) {
  vi.stubGlobal('__AVIBE_DESKTOP_SHELL__', true);
  vi.stubGlobal('__AVIBE_DESKTOP_VAULT_PASSKEY__', true);
  if (pages) vi.stubGlobal('__AVIBE_DESKTOP_VAULT_PAGES__', pages);
}

beforeEach(() => { window.localStorage.clear(); });
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('a refused passkey step in an app that serves the sandbox itself', () => {
  it('offers the browser while no step has worked in this app', async () => {
    shell(['f'.repeat(64)]);
    const page = await load();
    expect(page.recordVaultPasskeyOutcome(cancelled)).toBe(false);
    expect(page.recordVaultPasskeyOutcome(cancelled)).toBe(true);
    expect(page.vaultPasskeyHandoff()).toBe('fallback');
  });

  it('never offers it again once one has, also after a restart', async () => {
    shell(['f'.repeat(64)]);
    (await load()).recordVaultPasskeyOutcome(null);
    const page = await load();
    for (const code of ['passkey_cancelled', 'passkey_cancelled', 'passkey_cancelled', 'authorization_popup_blocked', 'sandbox_error']) {
      expect(page.recordVaultPasskeyOutcome({ code }, true, true)).toBe(false);
    }
    expect(page.vaultPasskeyHandoff()).toBeNull();
  });

  it('knows a refusal that repeats from one cancel, until a step works again', async () => {
    shell(['f'.repeat(64)]);
    const page = await load();
    page.recordVaultPasskeyOutcome(null);
    page.recordVaultPasskeyOutcome(cancelled);
    expect(page.passkeyKeepsBeingRefused()).toBe(false);
    page.recordVaultPasskeyOutcome(cancelled);
    expect(page.passkeyKeepsBeingRefused()).toBe(true);
    page.recordVaultPasskeyOutcome(null);
    expect(page.passkeyKeepsBeingRefused()).toBe(false);
  });

  it.each([
    ['replaced by one that may live only in a browser', ['browser-key']],
    ['joined by a second one', ['mac-key', 'browser-key']],
    ['not known yet', []],
  ])('offers it again once the passkey is %s', async (_, passkeys) => {
    shell(['f'.repeat(64)]);
    (await load()).recordVaultPasskeyOutcome(null);
    const page = await load(passkeys);
    page.recordVaultPasskeyOutcome(cancelled);
    expect(page.recordVaultPasskeyOutcome(cancelled)).toBe(true);
  });

  it('tells a window the app refused from one a browser blocked', async () => {
    shell(['f'.repeat(64)]);
    const page = await load();
    expect(page.refusedWindowReason()).toBe('app_unavailable');
    page.recordVaultPasskeyOutcome({ code: 'authorization_popup_blocked' });
    expect(page.vaultPasskeyHandoff()).toBe('fallback');
    expect(page.refusedWindowReason()).toBe('popup_blocked');
    vi.unstubAllGlobals();
    expect((await load()).refusedWindowReason()).toBe('popup_blocked');
  });

  it('still offers it for a passkey without PRF, which this app cannot use', async () => {
    shell(['f'.repeat(64)]);
    const page = await load();
    page.recordVaultPasskeyOutcome(null);
    expect(page.recordVaultPasskeyOutcome({ code: 'passkey_prf_unavailable' })).toBe(true);
  });

  it('changes nothing in an app that loads the sandbox from the network', async () => {
    shell();
    const page = await load();
    page.recordVaultPasskeyOutcome(null);
    expect(window.localStorage.length).toBe(0);
    page.recordVaultPasskeyOutcome(cancelled);
    expect(page.recordVaultPasskeyOutcome(cancelled)).toBe(true);
  });

  it('offers it as before when nothing can be stored', async () => {
    shell(['f'.repeat(64)]);
    vi.stubGlobal('localStorage', { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); }, clear() {} });
    const page = await load();
    page.recordVaultPasskeyOutcome(null);
    page.recordVaultPasskeyOutcome(cancelled);
    expect(page.recordVaultPasskeyOutcome(cancelled)).toBe(true);
  });
});

// Such an app can ask the Mac whether it may use the sandbox's passkeys at all.
describe('an app that can ask the Mac about itself', () => {
  function asking(postMessage: () => Promise<unknown>) {
    shell(['f'.repeat(64)]);
    vi.stubGlobal('webkit', { messageHandlers: { avibeVaultPasskey: { postMessage } } });
  }

  it.each([
    ['confirmed', () => Promise.resolve('confirmed'), 'confirmed'],
    ['unconfirmed', () => Promise.resolve('unconfirmed'), 'unconfirmed'],
    ['a word this page does not know', () => Promise.resolve('yes'), 'unknown'],
    ['nothing', () => Promise.resolve(undefined), 'unknown'],
    ['a failure', () => Promise.reject(new Error('gone')), 'unknown'],
  ])('takes %s for what it is', async (_, postMessage, word) => {
    asking(postMessage);
    expect(await (await load()).macOnPasskeyFailure(cancelled)).toBe(word);
  });

  it.each([
    // [what ended the step, the client knows a refusal can look so, a window that never paired, asks]
    ['passkey_cancelled', false, false, true],
    ['sandbox_error', false, false, true],
    ['authorization_cancelled', true, false, true],
    ['authorization_window_closed', false, true, true],
    ['authorization_cancelled', false, false, false],
    ['authorization_window_closed', false, false, false],
    ['passkey_wrong_credential', false, false, false],
    ['context_expired', false, false, false],
    ['passkey_prf_unavailable', false, false, false],
  ])('asks after %s (%s, %s) only where the Mac may be the reason', async (code, mayBeFailure, neverPaired, asks) => {
    const ask = vi.fn(() => Promise.resolve('unconfirmed'));
    asking(ask);
    expect(await (await load()).macOnPasskeyFailure({ code }, mayBeFailure, neverPaired)).toBe(asks ? 'unconfirmed' : null);
    expect(ask).toHaveBeenCalledTimes(asks ? 1 : 0);
  });

  it('keeps every step in the app without the good word, and knows a refusal that repeats', async () => {
    asking(() => Promise.resolve('unknown'));
    const page = await load();
    for (const again of [false, true, true]) {
      expect(page.recordVaultPasskeyOutcome(cancelled, false, false, true)).toBe(false);
      expect(page.passkeyKeepsBeingRefused()).toBe(again);
    }
    expect(page.recordVaultPasskeyOutcome({ code: 'sandbox_error' }, false, true, true)).toBe(false);
    expect(page.vaultPasskeyHandoff()).toBeNull();
  });

  it('is not there in an older app, or in one that loads the sandbox from the network', async () => {
    shell(['f'.repeat(64)]);
    expect(await (await load()).macOnPasskeyFailure(cancelled)).toBeNull();
    vi.unstubAllGlobals();
    shell();
    vi.stubGlobal('webkit', { messageHandlers: { avibeVaultPasskey: { postMessage: () => Promise.resolve('confirmed') } } });
    expect(await (await load()).macOnPasskeyFailure(cancelled)).toBeNull();
  });
});
