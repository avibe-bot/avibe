import { expect, it, vi } from 'vitest';
import { attachWorkbenchDomainEventListeners } from './workbenchEventListeners';

it('mail.state.updated drops the reads under way before it tells the windows', () => {
  // A read that began before the event must not answer for it: the settings row would keep the old line.
  const listeners = new Map<string, (event: MessageEvent) => void>();
  const order: string[] = [];
  const dropped: string[] = [];
  const paths = ['/api/session', '/api/settings/experimental/mailbox', '/api/mail/checks'];
  attachWorkbenchDomainEventListeners({
    source: { addEventListener: (type: string, listener: (event: MessageEvent) => void) => listeners.set(type, listener) },
    transport: {
      clearReadCacheMatching: (matches: (path: string) => boolean) => {
        order.push('drop');
        dropped.push(...paths.filter(matches));
      },
    },
    parseEnvelope: () => ({}),
    dispatch: vi.fn(() => { order.push('dispatch'); }),
  } as unknown as Parameters<typeof attachWorkbenchDomainEventListeners>[0]);
  listeners.get('mail.state.updated')!({ data: '{}' } as MessageEvent);
  expect(order).toEqual(['drop', 'dispatch']);
  expect(dropped).toEqual(['/api/session', '/api/settings/experimental/mailbox']);
});
