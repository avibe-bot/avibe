import { describe, expect, it } from 'vitest';

import { hubSupplyBlocks, modelHubEnabledFromConfig } from './featureFlags';

describe('modelHubEnabledFromConfig', () => {
  it('uses the backend capability as the only enabled value', () => {
    const config = { capabilities: { model_hub: { enabled: true } } };

    expect(modelHubEnabledFromConfig(config)).toBe(true);
    expect(modelHubEnabledFromConfig(config)).toBe(config.capabilities.model_hub.enabled);
  });

  it.each([
    undefined,
    {},
    { capabilities: {} },
    { capabilities: { model_hub: {} } },
    { capabilities: { model_hub: { enabled: false } } },
    { capabilities: { model_hub: { enabled: 'true' } } },
  ])('fails closed for missing or malformed backend capability: %o', (config) => {
    expect(modelHubEnabledFromConfig(config)).toBe(false);
  });
});

describe('hubSupplyBlocks', () => {
  it('retains set_aside alongside the other closed block values and drops unknown ones', () => {
    const blocks = hubSupplyBlocks({
      agent_supply_blocks: {
        vibey: 'set_aside',
        claude: 'gateway_off',
        codex: 'no_source',
        opencode: 'unknown_future_block',
      },
    });
    expect([...blocks.entries()]).toEqual([
      ['vibey', 'set_aside'],
      ['claude', 'gateway_off'],
      ['codex', 'no_source'],
    ]);
  });
});
