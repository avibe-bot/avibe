import { afterEach, expect, it, vi } from 'vitest';
import type { ChannelCommand } from '../lib/channel-messages';
import { credentialGeneration } from '../lib/encoding';

vi.mock('../config', () => ({ browserRelease: null, encryptedFixture: true }));
afterEach(() => vi.unstubAllGlobals());

it('reaps a ready revocation transport when the next background worker lists its channels', async () => {
  const workers: FixtureWorker[] = [];
  class FixtureWorker {
    onmessage?: (event: unknown) => void;
    terminate = vi.fn();
    postMessage = vi.fn();
    constructor() { workers.push(this); }
  }
  const listen = vi.fn();
  vi.stubGlobal('Worker', FixtureWorker);
  vi.stubGlobal('chrome', { runtime: {
    id: 'fixture', getURL: (page: string) => `chrome-extension://fixture/${page}`,
    onMessage: { addListener: listen }, sendMessage: vi.fn().mockResolvedValue(true),
  } });
  await import('../entrypoints/offscreen/main');
  const request = (command: ChannelCommand | { type: 'list' }, channelId?: string) => new Promise<unknown>((respond) => {
    listen.mock.lastCall![0]({ to: 'avibe-offscreen', channelId, command },
      { id: 'fixture', url: 'chrome-extension://fixture/background.js' }, respond);
  });
  const pin = { id: 'fixture', origin: 'https://instance.fixture.test', bindingId: 'binding', publicKey: 'key', keyVersion: 2 };
  const credential = Buffer.alloc(32, 65).toString('base64url');
  await request({ type: 'open', pin, disposable: true }, 'revoke');
  await request({ type: 'open', pin }, 'normal');
  for (const [i, id] of ['revoke', 'normal'].entries()) {
    await request({ type: 'send', frame: { type: 'authenticate', credential } }, id);
    workers[i]!.onmessage!({ data: { type: 'frame', frame: { type: 'ready' } } });
  }
  expect(await request({ type: 'list' })).toEqual([{ channelId: 'normal', pin, generation: await credentialGeneration(credential) }]);
  expect(workers[0]!.terminate).toHaveBeenCalledOnce();
  expect(workers[1]!.terminate).not.toHaveBeenCalled();
});
