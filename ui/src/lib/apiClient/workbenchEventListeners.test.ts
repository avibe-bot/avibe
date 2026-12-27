/* @vitest-environment jsdom */
import { describe, expect, it, vi } from 'vitest';

const localStoreMocks = vi.hoisted(() => ({
  applyLocalStoreBotsChanged: vi.fn(),
  applyLocalStoreSessionActivity: vi.fn(),
  recordLocalStoreStreamRow: vi.fn(),
}));

vi.mock('../localStore', () => localStoreMocks);

import { attachWorkbenchDomainEventListeners } from './workbenchEventListeners';
import type { WorkbenchEventEnvelope, WorkbenchEventHandlers } from './types';

function setup() {
  const source = new EventTarget();
  const clearedPredicates: Array<(path: string) => boolean> = [];
  const transport = {
    clearReadCacheMatching: vi.fn((pred: (path: string) => boolean) => {
      clearedPredicates.push(pred);
    }),
    clearSessionReadCache: vi.fn(),
  };
  const onBotsChanged = vi.fn();
  attachWorkbenchDomainEventListeners({
    source: source as unknown as EventSource,
    isActiveSource: () => true,
    transport: transport as never,
    clearSessionDraftCaches: vi.fn(),
    noteStreamFrame: vi.fn(),
    parseEnvelope: <T,>(raw: string) => JSON.parse(raw) as WorkbenchEventEnvelope<T>,
    dispatch: (run: (handlers: WorkbenchEventHandlers) => void) => run({ onBotsChanged }),
    applyAuthorizationChange: vi.fn(async () => undefined),
    onBridgeStatus: vi.fn(),
  });
  return { source, clearedPredicates, onBotsChanged };
}

describe('workbenchEventListeners bots.changed cache & localStore policy', () => {
  it('keeps cached session routes warm on order_only bots.changed, and clears them on real bot updates', () => {
    localStoreMocks.applyLocalStoreBotsChanged.mockClear();
    const { source, clearedPredicates, onBotsChanged } = setup();

    source.dispatchEvent(new MessageEvent('bots.changed', {
      data: JSON.stringify({ type: 'bots.changed', data: { handle: 'cso', order_only: true } }),
    }));
    expect(localStoreMocks.applyLocalStoreBotsChanged).not.toHaveBeenCalled();
    expect(onBotsChanged).toHaveBeenLastCalledWith({ handle: 'cso', order_only: true });
    expect(clearedPredicates[0]('/api/bots')).toBe(true);
    expect(clearedPredicates[0]('/api/sessions/topk7m2x9qf4c')).toBe(false);
    expect(clearedPredicates[0]('/api/agents')).toBe(false);

    source.dispatchEvent(new MessageEvent('bots.changed', {
      data: JSON.stringify({ type: 'bots.changed', data: { handle: 'cso' } }),
    }));
    expect(localStoreMocks.applyLocalStoreBotsChanged).toHaveBeenCalledExactlyOnceWith('cso');
    expect(clearedPredicates[1]('/api/bots')).toBe(true);
    expect(clearedPredicates[1]('/api/sessions/topk7m2x9qf4c')).toBe(true);
    expect(clearedPredicates[1]('/api/agents')).toBe(true);
  });
});
