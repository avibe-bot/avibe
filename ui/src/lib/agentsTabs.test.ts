import { describe, expect, it } from 'vitest';

import { AGENTS_TAB_ORDER, agentsTabFromParam } from './agentsTabs';

describe('the views beside 智能', () => {
  it('opens each by its name in the address, and none for anything else', () => {
    for (const tab of AGENTS_TAB_ORDER) expect(agentsTabFromParam(tab)).toBe(tab);
    for (const other of [null, undefined, '', 'webhooks', 'Definitions']) expect(agentsTabFromParam(other)).toBeNull();
  });
});
