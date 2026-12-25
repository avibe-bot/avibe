import { describe, expect, it, vi } from 'vitest';

import {
  AGENTS_TAB_ORDER,
  DEFAULT_AGENTS_TAB,
  agentsTabFromParam,
  readAgentsTab,
  resolveAgentsTab,
  writeAgentsTab,
} from './agentsViewMemory';

function memoryStorage(initial: Record<string, string> = {}) {
  const values: Record<string, string> = { ...initial };
  return {
    storage: {
      getItem: vi.fn((key: string) => values[key] ?? null),
      setItem: vi.fn((key: string, next: string) => {
        values[key] = next;
      }),
    },
    values: () => values,
  };
}

describe('agents view memory (P5 turn-over: bare /agents opens Intelligence)', () => {
  it('ignores legacy remembered tab storage so bare /agents never resumes an old tab', () => {
    const legacy = memoryStorage({ 'avibe.agents.tab.v1': 'running' });

    expect(readAgentsTab(legacy.storage)).toBe(DEFAULT_AGENTS_TAB);
    expect(resolveAgentsTab(null, legacy.storage)).toBe(DEFAULT_AGENTS_TAB);
    expect(resolveAgentsTab(undefined, legacy.storage)).toBe(DEFAULT_AGENTS_TAB);
    expect(resolveAgentsTab('', legacy.storage)).toBe(DEFAULT_AGENTS_TAB);
  });

  it('does not write tab memory on tab clicks', () => {
    const memory = memoryStorage();
    writeAgentsTab('running', memory.storage);
    expect(memory.storage.setItem).not.toHaveBeenCalled();
    expect(readAgentsTab(memory.storage)).toBe(DEFAULT_AGENTS_TAB);
  });

  it('reads an explicit ?tab= intent for every Agents sub-tab and returns null otherwise', () => {
    for (const tab of AGENTS_TAB_ORDER) {
      expect(agentsTabFromParam(tab)).toBe(tab);
      expect(resolveAgentsTab(tab)).toBe(tab);
    }
    for (const absent of [null, undefined, '', 'webhooks', 'Definitions']) {
      expect(agentsTabFromParam(absent)).toBeNull();
      expect(resolveAgentsTab(absent)).toBe(DEFAULT_AGENTS_TAB);
    }
  });
});
