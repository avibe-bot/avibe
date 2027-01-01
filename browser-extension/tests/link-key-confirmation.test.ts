import { createHash } from 'node:crypto';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { InstancePin, KnownPin } from '../lib/manifest-trust';
import type { PopupCommand, Snapshot } from '../lib/popup-state';
import { ChannelError } from '../lib/secure-frame';

const account = vi.hoisted(() => ({ signIn: vi.fn(), directory: vi.fn(), manifest: vi.fn(), assertion: vi.fn(), signOut: vi.fn() }));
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
const priorGeneration = createHash('sha256').update(Buffer.alloc(32, 81)).digest('base64url');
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
  channel.existing.mockResolvedValue([{ pin: original, channelId: old.id, generation: priorGeneration }]);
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
      confirmed: true, expectsConsent: true, pendingRevokes: {} as Record<string, {
        pin: InstancePin; accountId: string; secret: { bindingId: string; credential: string };
      }> },
    hold: (staged ? { pending: { ...consent, offer, clickedAt: Date.now() / 1000 } } :
      { handover: { ...consent, active: { ...offer, holdId: 'old-hold', startedAt: 0 }, waiting: false } }) as unknown,
  };
  let localWriteError = false;
  const serve = (pin: InstancePin, issued: number, { available = true, relationship = 'owner' } = {}) => {
    account.directory.mockResolvedValue([{ id, origin, available, linkable: true, relationship, name: offer.instanceName }]);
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
          set: async ({ avibeBrowserAccount }: { avibeBrowserAccount: typeof storage.account }) => {
            if (localWriteError) throw new Error('Synthetic local storage failure');
            storage.account = structuredClone(avibeBrowserAccount);
          } },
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
    new LinkController(config, {
      allowsInstanceOrigin: (candidate) => candidate === origin,
      localOnly: false, pageOrigin: 'https://page.fixture.test',
    }).start();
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
    const disconnect = async () => send({ type: 'disconnect', instanceId: id,
      generation: (await snapshot()).instances[0]!.disconnectGeneration! });
    return { send, snapshot, refresh, confirm, updated, disconnect };
  };
  return { serve, boot, old, next, storage, rejectLocalWrites: () => { localWriteError = true; } };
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

  it('says nothing of a tab when the sign-in window was closed, and the next sign-in goes through', async () => {
    const f = fixture();
    f.storage.hold = undefined;
    Object.assign(f.storage.account, { session: undefined, links: {}, pins: {}, confirmed: false, expectsConsent: false });
    channel.existing.mockResolvedValue([]);
    account.signIn.mockRejectedValueOnce(new Error('The user did not approve access.')).mockResolvedValueOnce(session);
    const worker = f.boot();
    await worker.send({ type: 'sign-in' });
    expect(await worker.snapshot()).toMatchObject({ issue: 'action-failed' });
    await worker.send({ type: 'sign-in' });
    expect((await worker.snapshot()).issue).toBeUndefined();
    expect(f.storage.account.session).toEqual(session);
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

  it('dials a new owner LAN address with the original grant without storing the address or dropping a healthy stream', async () => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    const pin = { ...original, lanCandidates: [{ host: '192.168.70.20', port: 49153, expires: session.expiresAt }] };
    f.serve(pin, 101, { available: false });
    const view = await worker.refresh();
    expect(view.instances[0]?.pin).not.toHaveProperty('lanCandidates');
    expect(f.storage.account.pins[id]?.pin).not.toHaveProperty('lanCandidates');
    expect(f.old.close).not.toHaveBeenCalled();
    f.old.close();
    const moved = { ...pin, lanCandidates: [{ ...pin.lanCandidates[0]!, host: '192.168.70.21' }] };
    f.serve(moved, 102, { available: false });
    await worker.refresh();
    expect(channel.open).toHaveBeenCalledExactlyOnceWith(moved);
    expect(f.next.send).toHaveBeenCalledWith(expect.objectContaining({ type: 'hold.recover', hold_id: 'old-hold' }));
    expect(JSON.stringify(f.storage.hold)).not.toContain('192.168.70.');
  });

  it('does not dial a signed LAN hint for a shared directory member', async () => {
    const f = fixture();
    channel.existing.mockResolvedValue([]);
    f.serve({ ...original, lanCandidates: [{ host: '192.168.70.20', port: 49153, expires: session.expiresAt }] },
      101, { available: false, relationship: 'shared' });
    const worker = f.boot();
    expect((await worker.snapshot()).instances[0]).toMatchObject({ status: 'unavailable' });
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

  it('says after a restart as well that the instance ended the link, until a person connects again', async () => {
    const f = fixture();
    let worker = f.boot();
    await worker.snapshot();
    f.next.exchange.mockRejectedValueOnce(new ChannelError('credential_retired'));
    f.old.close();
    await worker.refresh();
    await vi.waitFor(async () => expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'link-ended' }] }), { timeout: 3_000 });
    channel.existing.mockResolvedValue([]);
    worker = f.boot();
    expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'link-ended' }] });
    const [row] = (await worker.snapshot()).instances;
    f.next.exchange.mockResolvedValueOnce({ challenge: Buffer.alloc(32, 7).toString('base64url') });
    await worker.send({ type: 'connect', confirmed: [{ id: row!.id, origin: row!.origin, pin: row!.pin }] });
    expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'connected' }] });
    expect(f.storage.account).toMatchObject({ ended: [] });
  });

  it('says that it waits for a yes, keeps its link, and comes in by itself after it', async () => {
    vi.useFakeTimers();
    try {
      const f = fixture();
      const worker = f.boot();
      await worker.snapshot();
      const link = structuredClone(f.storage.account.links[id]);
      f.next.exchange.mockRejectedValueOnce(new ChannelError('new_device_waits'));
      f.old.close();
      await worker.snapshot();
      await vi.advanceTimersByTimeAsync(1_000);
      expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'waits' }] });
      expect(f.storage.account.links[id]).toEqual(link);
      await vi.advanceTimersByTimeAsync(29_000);
      expect(channel.open).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1_000);
      expect(channel.open).toHaveBeenCalledTimes(2);
      expect(await worker.snapshot()).toMatchObject({ instances: [{ status: 'connected' }] });
    } finally { vi.useRealTimers(); }
  });

  it.each(['authorization_unavailable', 'invalid_link'])(
    'handles %s on ordinary reconnect with a handover waiting for the user', async (code) => {
      vi.useFakeTimers();
      try {
        const f = fixture();
        const worker = f.boot();
        const link = structuredClone(f.storage.account.links[id]);
        expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
        f.old.listen.mock.lastCall![0]({ type: 'hold.waiting_for_user', hold_id: 'old-hold' });
        expect((await worker.snapshot()).waiting).toBe(true);
        f.next.exchange.mockRejectedValueOnce(new ChannelError(code));
        f.old.close();
        await worker.snapshot();
        await vi.advanceTimersByTimeAsync(1_000);
        expect(channel.open).toHaveBeenCalledExactlyOnceWith(original);

        const duringFailure = await worker.snapshot();
        expect(duringFailure.instances[0]!.status).toBe(code === 'invalid_link' ? 'link-ended' : 'identity-failed');
        if (code === 'invalid_link') {
          expect(duringFailure.active).toBeUndefined();
          expect(f.storage.account.links).not.toHaveProperty(id);
          await vi.advanceTimersByTimeAsync(1_000);
          expect(channel.open).toHaveBeenCalledTimes(1);
          return;
        }

        expect(duringFailure).toMatchObject({ active: { holdId: 'old-hold' }, waiting: true, paused: true });
        expect(f.storage.account.links[id]).toEqual(link);
        const upgraded = { ...original, keyVersion: 2 };
        f.serve(upgraded, 101);
        await vi.advanceTimersByTimeAsync(1_000);
        await worker.snapshot();
        expect(channel.open).toHaveBeenNthCalledWith(2, upgraded);
        expect(f.next.exchange.mock.calls).toEqual([
          [{ type: 'authenticate', credential: Buffer.alloc(32, 81).toString('base64url') }, 'ready'],
          [{ type: 'authenticate', credential: Buffer.alloc(32, 81).toString('base64url') }, 'ready'],
        ]);
        expect(f.next.send).toHaveBeenCalledWith(expect.objectContaining({
          type: 'hold.recover', state: 'present', hold_id: 'old-hold',
        }));
        f.next.listen.mock.lastCall![0]({ type: 'hold.recovery', code: 'attached', hold_id: 'old-hold', waiting_for_user: true });
        expect(await worker.snapshot()).toMatchObject({ active: { holdId: 'old-hold' }, waiting: true, paused: false });
      } finally {
        vi.useRealTimers();
      }
    },
  );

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
    expect(await worker.snapshot()).toMatchObject({ ended: { reason: 'taken-back' }, offers: [] });

    receive({ type: 'handover.offer', request_id: 'new-request', target: 'target', instance_name: 'Fixture',
      expires_at: Math.floor(offer.expiresAt) });
    const asked = await worker.snapshot();
    expect(asked.ended).toBeUndefined();
    const nextOffer = asked.offers[0]!;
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
    channel.existing.mockResolvedValue([{ pin: original, channelId: f.old.id, generation: priorGeneration }, { pin: otherPin, channelId: other.id, generation: priorGeneration }]);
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

  it.each([original, { ...original, keyVersion: 2 }, rotated, rebound])('retries only the approved identity after restart (%j)', async (reachablePin) => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    const oldConsent = structuredClone(f.storage.hold);
    channel.open.mockRejectedValueOnce(new Error('Browser route offline'));
    expect(await worker.disconnect()).toBe(true);
    expect((await worker.snapshot()).active).toBeUndefined();
    expect(f.storage.account.links).not.toHaveProperty(id);
    const [record] = Object.values(f.storage.account.pendingRevokes);
    expect(record!.pin).toEqual(original);

    // Prior versions stored these records by instance ID. Simulate a crash before session cleanup.
    f.storage.account.pendingRevokes = { [id]: record! };
    f.storage.hold = oldConsent;
    channel.existing.mockResolvedValue([{ pin: original, channelId: f.old.id, generation: priorGeneration }]);
    channel.open.mockClear();
    f.old.send.mockClear();
    f.serve(reachablePin, 101);
    const nextWorker = f.boot();
    expect((await nextWorker.snapshot()).active).toBeUndefined();
    expect(f.old.send).not.toHaveBeenCalled();
    expect(f.storage.account.links).not.toHaveProperty(id);
    if (reachablePin.publicKey === original.publicKey) {
      expect(channel.open).toHaveBeenCalledExactlyOnceWith(reachablePin, true);
      expect(f.next.exchange.mock.calls).toEqual([
        [{ type: 'authenticate', credential: record!.secret.credential }, 'ready'],
        [{ type: 'link.revoke' }, 'link.revoked', 1_500],
      ]);
      expect(f.next.send).not.toHaveBeenCalled();
      expect(f.storage.account.pendingRevokes).toEqual({});
    } else {
      expect(channel.open).not.toHaveBeenCalled();
      expect(f.next.exchange).not.toHaveBeenCalled();
      expect(f.storage.account.pendingRevokes).toEqual({ [id]: record });
    }
  });

  it.each(['invalid_link', 'authorization_unavailable', 'connection_closed'])(
    'retains intent after %s and clears it on a precise retired credential response', async (code) => {
    const f = fixture();
    const worker = f.boot();
    await worker.snapshot();
    f.next.exchange.mockRejectedValue(new ChannelError(code));
    expect(await worker.disconnect()).toBe(true);
    expect(Object.keys(f.storage.account.pendingRevokes)).toHaveLength(1);
    f.next.exchange.mockRejectedValue(new ChannelError('credential_retired'));
    await worker.refresh();
    expect(f.storage.account.pendingRevokes).toEqual({});
    expect(f.next.exchange.mock.calls.every(([frame]) => frame.type === 'authenticate')).toBe(true);
  });

  it('parks revocation through missing or rolled-back authority and while another account is signed in', async () => {
    const f = fixture();
    const worker = f.boot();
    await worker.snapshot();
    channel.open.mockRejectedValue(new Error('Route unavailable'));
    expect(await worker.disconnect()).toBe(true);
    const versionTwo = { ...original, keyVersion: 2 };
    f.serve(versionTwo, 101);
    await worker.refresh();
    expect(f.storage.account.pins[id]?.pin).toEqual(versionTwo);
    expect(Object.keys(f.storage.account.pendingRevokes)).toHaveLength(1);
    channel.open.mockClear();
    channel.open.mockResolvedValue(f.next);
    const assertWithheld = async (instance: ReturnType<typeof f.boot>) => {
      await instance.refresh();
      expect(channel.open).not.toHaveBeenCalled();
      expect(f.next.exchange).not.toHaveBeenCalled();
      expect(Object.keys(f.storage.account.pendingRevokes)).toHaveLength(1);
    };
    f.serve(original, 102);
    await assertWithheld(worker);
    f.serve(versionTwo, 103);
    account.directory.mockResolvedValue([]);
    await assertWithheld(worker);
    f.serve(versionTwo, 104);
    account.manifest.mockRejectedValue(new Error('Synthetic invalid manifest'));
    await assertWithheld(worker);
    f.serve(versionTwo, 105);
    await worker.send({ type: 'sign-out' });
    expect(Object.keys(f.storage.account.pendingRevokes)).toHaveLength(1);
    f.storage.account.session = { ...session, account: { ...session.account, id: 'other-account' } };
    await assertWithheld(f.boot());
    f.storage.account.session = session;
    await f.boot().snapshot();
    expect(channel.open).toHaveBeenCalledExactlyOnceWith(versionTwo, true);
    expect(f.storage.account.pendingRevokes).toEqual({});
  });

  it('requires a current generation and reports a failed local commit without unlinking', async () => {
    const f = fixture();
    const worker = f.boot();
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    expect(await worker.send({ type: 'disconnect', instanceId: id, generation: 'stale' })).toBe(false);
    f.rejectLocalWrites();
    expect(await worker.disconnect()).toBe(false);
    expect((await worker.snapshot()).active?.holdId).toBe('old-hold');
    expect(f.storage.account.links).toHaveProperty(id);
    expect(f.storage.account.pendingRevokes).toEqual({});
    expect(f.old.close).not.toHaveBeenCalled();
  });

  it('refuses a surviving transport whose authentication belongs to an older credential', async () => {
    const f = fixture();
    f.storage.account.links[id] = { bindingId: original.bindingId, credential: Buffer.alloc(32, 82).toString('base64url') };
    const worker = f.boot();
    expect((await worker.snapshot()).active).toBeUndefined();
    expect(f.old.close).toHaveBeenCalledOnce();
    expect(f.old.send).not.toHaveBeenCalled();
    expect(f.next.exchange).toHaveBeenCalledWith({ type: 'authenticate', credential: Buffer.alloc(32, 82).toString('base64url') }, 'ready');
  });

  it('allows a newly approved identity with a fresh link while the old revoke is parked', async () => {
    const f = fixture();
    const worker = f.boot();
    await worker.snapshot();
    channel.open.mockRejectedValueOnce(new Error('Route unavailable'));
    expect(await worker.disconnect()).toBe(true);
    const [old] = Object.values(f.storage.account.pendingRevokes);
    f.serve(rotated, 101);
    const confirmation = (await worker.refresh()).instances[0]!.confirmation!;
    await worker.confirm(confirmation);
    expect(f.next.exchange).not.toHaveBeenCalledWith({ type: 'authenticate', credential: old!.secret.credential }, 'ready');
    expect(f.next.exchange).toHaveBeenCalledWith({ type: 'link_challenge' }, 'link_challenge');
    expect(Object.values(f.storage.account.pendingRevokes)).toEqual([old]);
    expect(f.storage.account.links).toHaveProperty(id);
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
