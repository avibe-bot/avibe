import { createHash } from 'node:crypto';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { InstancePin, KnownPin } from '../lib/manifest-trust';
import type { PopupCommand, Snapshot } from '../lib/popup-state';

const account = vi.hoisted(() => ({ directory: vi.fn(), manifest: vi.fn(), assertion: vi.fn() }));
const channel = vi.hoisted(() => ({ beginRestore: vi.fn(), finishRestore: vi.fn(), existing: vi.fn(), adopt: vi.fn(), open: vi.fn() }));
vi.mock('../lib/account', () => ({ AccountClient: class { constructor() { return account; } }, ExpiredAccountError: class extends Error {} }));
vi.mock('../lib/channel', () => ({ BrowserChannel: channel }));
vi.mock('../lib/browser-group', () => ({ BrowserGroup: class {
  listen() {}
  async begin() { return 4; }
  async exists() { return true; }
  async list() { return []; }
  async activeTab() { return undefined; }
} }));

import { LinkController } from '../lib/link-controller';

const id = 'fixture-instance';
const origin = 'https://instance.fixture.test';
const original: InstancePin = { id, origin, bindingId: 'binding-a', keyVersion: 1, publicKey: 'old-key' };
const rotated = { ...original, keyVersion: 2, publicKey: 'new-key' };
const rebound = { ...rotated, bindingId: 'binding-b', keyVersion: 1 };
const session = { account: { id: 'account', email: 'owner@example.test' }, token: 'fixture', expiresAt: Number.MAX_SAFE_INTEGER };
const offer = { instanceId: id, instanceName: 'Fixture', origin, requestId: 'request', target: 'target', expiresAt: Date.now() / 1_000 + 60 };

function mockChannel(name: string) {
  const listen = vi.fn();
  return { id: name, close: vi.fn(() => listen.mock.lastCall?.[1]?.()), listen, send: vi.fn(), exchange: vi.fn(async (_message, expected) =>
    expected === 'link_challenge' ? { challenge: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' } : {}) };
}

function fixture(staged = false) {
  vi.resetAllMocks();
  account.assertion.mockResolvedValue('fixture-assertion');
  const old = mockChannel('old');
  const next = mockChannel('new');
  channel.existing.mockResolvedValue([{ pin: original, channelId: old.id }]);
  channel.adopt.mockReturnValue(old);
  channel.open.mockResolvedValue(next);
  const credential = Buffer.alloc(32, 81).toString('base64url');
  const scope = { pin: original, accountId: session.account.id,
    credentialDigest: createHash('sha256').update(Buffer.from(credential, 'base64url')).digest('base64url') };
  const consent = { scope, nonce: Buffer.alloc(32, 14).toString('base64url'), groupId: 4,
    tab: { id: 2, title: 'Example', url: 'https://page.fixture.test' } };
  const storage = {
    account: { session, links: { [id]: { bindingId: original.bindingId, credential } } as Record<string, unknown>,
      pins: { [id]: { pin: original, issued: 100, retired: [] } } as Record<string, KnownPin>,
      confirmed: true, expectsConsent: true },
    hold: (staged ? { pending: { ...consent, offer, clickedAt: Date.now() / 1000 } } :
      { handover: { ...consent, active: { ...offer, holdId: 'old-hold', startedAt: 0 }, waiting: false } }) as unknown,
  };
  const serve = (pin: InstancePin, issued: number) => {
    account.directory.mockResolvedValue([{ id, origin, available: true, linkable: true, relationship: 'owner', name: offer.instanceName }]);
    account.manifest.mockResolvedValue({ instances: new Map([[id, pin]]), issued });
  };
  serve(original, 100);
  const boot = () => {
    const onMessage = vi.fn();
    const onAlarm = vi.fn();
    const onInstalled = vi.fn();
    vi.stubGlobal('chrome', {
      storage: {
        local: { setAccessLevel: vi.fn(), get: async () => ({ avibeBrowserAccount: structuredClone(storage.account) }),
          set: async ({ avibeBrowserAccount }: { avibeBrowserAccount: typeof storage.account }) => { storage.account = structuredClone(avibeBrowserAccount); } },
        session: { get: async () => ({ encryptedBrowserConsent: structuredClone(storage.hold) }),
          set: async ({ encryptedBrowserConsent }: { encryptedBrowserConsent: unknown }) => { storage.hold = structuredClone(encryptedBrowserConsent); },
          remove: async () => { storage.hold = undefined; } },
      },
      runtime: { id: 'fixture', getURL: (path: string) => `chrome-extension://fixture/${path}`,
        onInstalled: { addListener: onInstalled }, getManifest: () => ({ version: '1.0.0' }),
        onMessage: { addListener: onMessage }, sendMessage: vi.fn().mockResolvedValue(undefined) },
      action: { setBadgeText: vi.fn().mockResolvedValue(undefined) },
      alarms: { create: vi.fn(), onAlarm: { addListener: onAlarm } },
    });
    const config = { origin, clientId: 'fixture', keyId: 'fixture', root: 'fixture', roots: { fixture: 'fixture' } };
    new LinkController(config, 'https://page.fixture.test').start();
    const send = (message: PopupCommand) => new Promise<unknown>((respond) => {
      onMessage.mock.calls[0]![0](message, { id: 'fixture', url: 'chrome-extension://fixture/popup.html' }, respond);
    });
    const snapshot = async () => await send({ type: 'snapshot', windowId: 1 }) as Snapshot;
    const refresh = () => { onAlarm.mock.calls[0]![0]({ name: 'avibe-browser-directory' }); return snapshot(); };
    const confirm = (confirmation: string) => send({ type: 'confirm-key', instanceId: id, confirmation });
    const updated = () => {
      onInstalled.mock.calls[0]![0]({ reason: 'update', previousVersion: '0.9.0' });
      return snapshot();
    };
    return { send, snapshot, refresh, confirm, updated };
  };
  return { serve, boot, old, next, storage };
}

afterEach(() => vi.unstubAllGlobals());

describe('instance identity confirmation through the background worker', () => {
  it.each([false, true])('requires fresh consent after browser-session evidence is lost (update %s)', async (updated) => {
    const f = fixture();
    f.storage.hold = undefined;
    const worker = f.boot();
    const view = await (updated ? worker.updated() : worker.snapshot());
    expect(view.active).toBeUndefined();
    expect(view.staged).toBeUndefined();
    expect(view.issue).toBe(updated ? 'extension-updated' : 'consent-lost');
    expect(f.old.send).toHaveBeenCalledWith({ type: 'hold.recover', state: 'none' });
    expect(f.old.send).not.toHaveBeenCalledWith(expect.objectContaining({ state: 'present' }));
  });

  it('keeps a same-key channel and its existing handover during a routine manifest refresh', async () => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    f.serve(original, 101);
    const view = await worker.refresh();
    expect(view.instances[0]).toMatchObject({ status: 'connected' });
    expect(view.active?.holdId).toBe('old-hold');
    expect(f.old.close).not.toHaveBeenCalled();
    expect(channel.open).not.toHaveBeenCalled();
  });

  it('reconnects with the saved credential and consent after a verified same-key version increase', async () => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    const nextPin = { ...original, keyVersion: 2 };
    f.serve(nextPin, 101);
    await worker.refresh();
    expect(f.old.close).toHaveBeenCalledOnce();
    expect(channel.open).toHaveBeenCalledExactlyOnceWith(nextPin);
    expect(f.next.exchange).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      type: 'authenticate', credential: Buffer.alloc(32, 81).toString('base64url'),
    }), 'ready');
    expect(f.next.send).toHaveBeenCalledWith(expect.objectContaining({
      type: 'hold.recover', state: 'present', hold_id: 'old-hold',
    }));
    const receive = f.next.listen.mock.calls[0]![0];
    receive({ type: 'hold.recovery', code: 'attached', hold_id: 'old-hold', waiting_for_user: false });
    expect(await worker.snapshot()).toMatchObject({ active: { holdId: 'old-hold' }, paused: false });
    f.serve(original, 102);
    await worker.refresh();
    expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'identity-failed' }], paused: true });
    expect(channel.open).toHaveBeenCalledTimes(1);
  });

  it('recovers a new handover on the same channel after taking back a pending recovery', async () => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    const receive = f.old.listen.mock.calls[0]![0];
    receive({ type: 'hold.recovery', code: 'pending', hold_id: 'old-hold' });
    expect(await worker.snapshot()).toMatchObject({ paused: true });
    await worker.send({ type: 'take-back', holdId: 'old-hold' });
    expect(f.old.exchange).toHaveBeenCalledWith(
      { type: 'hold.take_back', hold_id: 'old-hold', reason: 'taken_back',
        consent_nonce: Buffer.alloc(32, 14).toString('base64url') }, 'hold.ended', 1_500,
    );

    receive({ type: 'handover.offer', request_id: 'new-request', target: 'target', instance_name: 'Fixture',
      expires_at: Math.floor(offer.expiresAt) });
    const nextOffer = (await worker.snapshot()).offers[0]!;
    await worker.send({ type: 'decide', offer: nextOffer, windowId: 1,
      tab: { id: 2, title: 'Example', url: 'https://page.fixture.test' } });
    receive({ type: 'handover.result', code: 'accepted', request_id: 'new-request', hold_id: 'new-hold' });
    await worker.snapshot();
    expect(f.old.send).toHaveBeenCalledWith(expect.objectContaining({
      type: 'hold.recover', state: 'present', hold_id: 'new-hold',
    }));
    receive({ type: 'hold.recovery', code: 'attached', hold_id: 'new-hold', waiting_for_user: false });
    expect(await worker.snapshot()).toMatchObject({ active: { holdId: 'new-hold' }, paused: false });
    expect(f.old.close).not.toHaveBeenCalled();
  });

  it('ends a staged handover by exact request and lets the same channel accept the next offer', async () => {
    const f = fixture(true);
    // A different live instance cannot end the staged consent.
    const otherPin = { ...original, id: 'another-instance' };
    const other = mockChannel('other');
    f.storage.account.links[otherPin.id] = f.storage.account.links[id];
    channel.existing.mockResolvedValue([{ pin: original, channelId: f.old.id }, { pin: otherPin, channelId: other.id }]);
    channel.adopt.mockImplementation((channelId) => channelId === other.id ? other : f.old);
    account.directory.mockResolvedValue([original, otherPin].map(pin => ({ id: pin.id, origin, available: true,
      linkable: true, relationship: 'owner', name: offer.instanceName })));
    account.manifest.mockResolvedValue({ instances: new Map([[id, original], [otherPin.id, otherPin]]), issued: 101 });
    const worker = f.boot();
    expect((await worker.snapshot()).staged?.requestId).toBe(offer.requestId);
    expect(f.old.send).toHaveBeenCalledWith(expect.objectContaining({ type: 'hold.recover', request_id: offer.requestId }));
    const receive = f.old.listen.mock.lastCall![0];
    receive({ type: 'hold.recovery', code: 'pending', hold_id: 'old-hold' });
    receive({ type: 'hold.ended', hold_id: 'old-hold', request_id: 'other-request', reason: 'round_finished' });
    expect((await worker.snapshot()).staged?.requestId).toBe(offer.requestId);
    other.listen.mock.lastCall![0]({ type: 'hold.ended', hold_id: 'old-hold', request_id: offer.requestId });
    expect((await worker.snapshot()).staged?.requestId).toBe(offer.requestId);
    receive({ type: 'hold.ended', hold_id: 'old-hold', request_id: offer.requestId, reason: 'round_finished' });
    expect((await worker.snapshot()).staged).toBeUndefined();

    receive({ type: 'handover.offer', request_id: 'new-request', target: 'target', instance_name: 'Fixture',
      expires_at: Math.floor(offer.expiresAt) });
    const nextOffer = (await worker.snapshot()).offers[0]!;
    await worker.send({ type: 'decide', offer: nextOffer, windowId: 1,
      tab: { id: 2, title: 'Example', url: 'https://page.fixture.test' } });
    expect(f.old.send).toHaveBeenCalledWith(expect.objectContaining({
      type: 'handover.click', request_id: 'new-request', decision: 'accept',
    }));
    receive({ type: 'handover.result', code: 'accepted', request_id: 'new-request', hold_id: 'new-hold' });
    receive({ type: 'hold.recovery', code: 'attached', hold_id: 'new-hold', waiting_for_user: false });
    receive({ type: 'hold.ended', hold_id: 'old-hold', request_id: offer.requestId, reason: 'round_finished' });
    expect(await worker.snapshot()).toMatchObject({ active: { holdId: 'new-hold' }, paused: false });
    expect(f.old.close).not.toHaveBeenCalled();
  });

  it.each([rotated, rebound])('retires the old channel and hold until the displayed identity is confirmed', async (pin) => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    f.serve(pin, 101);
    const view = await worker.refresh();
    expect(view.instances[0]?.status).toBe('key-changed');
    expect(view.active).toBeUndefined();
    expect(f.storage.hold).toMatchObject({ handover: undefined, pending: undefined });
    expect(f.storage.account.pins[id]?.pin).toEqual(original);
    expect(f.storage.account.links).not.toHaveProperty(id);
    expect(f.old.close).toHaveBeenCalledOnce();
    expect(f.old.send).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'hold.take_back' }));

    const receive = f.old.listen.mock.calls[0]![0];
    receive({ type: 'handover.offer', request_id: 'late', target: 'target', instance_name: 'Fixture', expires_at: Math.floor(offer.expiresAt) });
    expect((await worker.snapshot()).offers).toEqual([]);
    await worker.send({ type: 'connect', confirmed: [{ id, origin, pin }] });
    expect(channel.open).not.toHaveBeenCalled();

    await worker.confirm(view.instances[0]!.confirmation!);
    expect(f.storage.account.pins[id]?.pin).toEqual(pin);
    expect(f.storage.account.pins[id]?.pending).toBeUndefined();
    expect(channel.open).toHaveBeenCalledExactlyOnceWith(pin);
    expect(f.next.exchange).toHaveBeenCalledWith({ type: 'link_challenge' }, 'link_challenge');
    expect((await worker.snapshot()).active).toBeUndefined();
  });

  it.each([original, rotated])('retries offline unlink only under the original pin', async (reachablePin) => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    channel.open.mockRejectedValueOnce(new Error('Browser route offline'));
    await worker.send({ type: 'disconnect', instanceId: id });
    expect((await worker.snapshot()).active).toBeUndefined();
    expect(f.storage.account.links).not.toHaveProperty(id);
    expect(f.storage.account).toMatchObject({ pendingRevokes: { [id]: { pin: original } } });
    channel.existing.mockResolvedValue([]);
    channel.open.mockClear();
    f.serve(reachablePin, 101);
    const nextWorker = f.boot();
    await nextWorker.snapshot();
    expect(f.storage.account).toMatchObject({ pendingRevokes: {} });
    expect(f.storage.account.links).not.toHaveProperty(id);
    if (reachablePin === original) {
      expect(f.next.exchange).toHaveBeenCalledWith(expect.objectContaining({ type: 'authenticate' }), 'ready');
      expect(f.next.exchange).toHaveBeenCalledWith({ type: 'link.revoke' }, 'link.revoked', 1_500);
      expect(f.next.send).not.toHaveBeenCalled();
    } else {
      expect(channel.open).not.toHaveBeenCalled();
      expect(f.next.exchange).not.toHaveBeenCalled();
    }
  });

  it('rejects declined, superseded and pre-restart confirmations and refuses rollback', async () => {
    const f = fixture();
    const worker = f.boot();
    f.serve(rotated, 101);
    const first = (await worker.refresh()).instances[0]!.confirmation!;
    await worker.send({ type: 'decline-key', instanceId: id, confirmation: first });
    await worker.confirm(first);
    const second = (await worker.snapshot()).instances[0]!.confirmation!;
    f.serve(rebound, 102);
    await worker.confirm(second);
    const third = (await worker.snapshot()).instances[0]!.confirmation!;
    const afterRestart = f.boot();
    await afterRestart.confirm(third);
    const restored = (await afterRestart.snapshot()).instances[0]!.confirmation!;
    expect(restored).not.toBe(third);
    f.serve(original, 103);
    await afterRestart.confirm(restored);
    expect((await afterRestart.snapshot()).instances[0]?.status).toBe('identity-failed');
    expect(channel.open).not.toHaveBeenCalled();
    expect(f.storage.account.pins[id]?.pending).toEqual(rebound);
  });

  it.each(['revoked', 'invalid signature'])('invalidates an open confirmation when the evidence is %s', async (reason) => {
    const f = fixture();
    const worker = f.boot();
    f.serve(rotated, 101);
    const view = await worker.refresh();
    if (reason === 'revoked') account.directory.mockResolvedValue([]);
    else account.manifest.mockRejectedValue(new Error('Invalid manifest signature'));
    await worker.confirm(view.instances[0]!.confirmation!);
    expect(channel.open).not.toHaveBeenCalled();
    expect(f.storage.account.pins[id]?.pin).toEqual(original);
  });
});
