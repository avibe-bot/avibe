import { afterEach, describe, expect, it, vi } from 'vitest';
import { BrowserChannel } from '../lib/channel';
import { offscreenPage } from '../lib/channel-messages';
import type { Frame } from '../lib/secure-frame';

afterEach(() => vi.unstubAllGlobals());

describe('take-back replies on the live channel', () => {
  it.each(['hold_id', 'request_id', 'unknown'] as const)('keeps an unrelated end out of the %s exchange', async (identity) => {
    const listen = vi.fn();
    vi.stubGlobal('chrome', { runtime: {
      id: 'fixture', getURL: (page: string) => `chrome-extension://fixture/${page}`,
      onMessage: { addListener: listen }, sendMessage: vi.fn().mockResolvedValue(true),
    } });
    BrowserChannel.beginRestore();
    const channel = BrowserChannel.adopt('fixture-take-back')!;
    BrowserChannel.finishRestore();
    const onFrame = vi.fn();
    channel.listen(onFrame, vi.fn());
    const receive = (frame: Frame) => listen.mock.lastCall![0](
      { to: 'avibe-background', channelId: channel.id, event: { type: 'frame', frame } },
      { id: 'fixture', url: `chrome-extension://fixture/${offscreenPage}` },
    );
    const requested = identity === 'request_id' ? { request_id: 'new-request' } : { hold_id: 'new-hold' };
    const ack = identity === 'unknown' ? { type: 'hold.ended' } : { type: 'hold.ended', ...requested };
    try {
      const reply = channel.exchange({ type: 'hold.take_back', ...requested }, 'hold.ended');
      const old = { type: 'hold.ended', hold_id: 'old-hold', request_id: 'old-request' };
      receive(old);
      receive(ack);
      expect(onFrame).toHaveBeenCalledExactlyOnceWith(old);
      expect(await reply).toEqual(ack);
    } finally {
      channel.close();
    }
  });
});
