import { afterEach, describe, expect, it, vi } from 'vitest';
import { BrowserGroup, fixtureTab } from '../lib/browser-group';
import { isPending, needsReconnectHeading, sameOffer, type Offer, type Snapshot } from '../lib/popup-state';

const origin = 'http://127.0.0.1:1234';
const tab = { id: 42, title: 'Fixture tab', url: `${origin}/invoice` } as chrome.tabs.Tab;
const offer: Offer = {
  requestId: 'request', instanceId: 'instance', instanceName: 'Home', origin: 'https://home.example.test',
  expiresAt: 200, chatTitle: 'Check the invoice', agentName: 'Avibe Agent',
};

it('uses the reconnect heading only when key confirmation is the sole idle status', () => {
  const state: Snapshot = {
    account: { email: 'owner@example.test' }, confirmedSetup: true, offers: [], tabs: [],
    instances: [{ id: 'home', kind: 'personal', name: 'Home', origin: offer.origin, status: 'key-changed' }],
  };
  expect(needsReconnectHeading(state)).toBe(true);
  const active = { ...offer, holdId: 'hold', startedAt: 150 };
  const current = { id: 'office', kind: 'organization', name: 'Office', origin: 'https://office.example.test', status: 'connected' } as const;
  for (const override of [
    { instances: [...state.instances, current] }, { instances: [] }, { confirmedSetup: false },
    { active }, { offers: [offer] }, { ended: { reason: 'taken-back', active } as const },
  ]) {
    expect(needsReconnectHeading({ ...state, ...override })).toBe(false);
  }
});

describe('popup handover', () => {
  it('exposes only a settled tab on the configured fixture origin', () => {
    expect(fixtureTab(tab, origin)).toEqual({ id: 42, title: 'Fixture tab', url: `${origin}/invoice` });
    for (const candidate of [{ ...tab, pendingUrl: `${origin}/next` }, { ...tab, url: 'http://127.0.0.1:9999/invoice' },
      { ...tab, url: 'https://example.test/invoice' }, { ...tab, url: 'chrome://extensions' }, { ...tab, id: undefined }]) {
      expect(fixtureTab(candidate, origin)).toBeUndefined();
    }
  });

  it('requires a fresh click if any part of a displayed request changed', () => {
    expect(sameOffer(offer, { ...offer })).toBe(true);
    for (const key of Object.keys(offer) as (keyof Offer)[]) {
      expect(sameOffer(offer, { ...offer, [key]: 'changed' })).toBe(false);
    }
  });

  it('expires at the instant shown in the request', () => {
    expect(isPending(offer, 199.5)).toBe(true);
    expect(isPending(offer, 200)).toBe(false);
    expect(isPending(offer, 201)).toBe(false);
  });
});


describe('tab group identity', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('recognizes the surviving group by ID across windows and fails closed when Chrome cannot find it', async () => {
    const get = vi.fn().mockResolvedValueOnce({ id: 7, windowId: 2 }).mockResolvedValueOnce({ id: 7, windowId: 12 })
      .mockRejectedValueOnce(new Error('Group unavailable'));
    vi.stubGlobal('chrome', { tabGroups: { get } });
    const group = new BrowserGroup(origin);
    await expect(group.exists(7)).resolves.toBe(true);
    await expect(group.exists(7)).resolves.toBe(true);
    await expect(group.exists(7)).resolves.toBe(false);
    expect(get.mock.calls).toEqual([[7], [7], [7]]);
  });
});
