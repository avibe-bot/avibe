import { afterEach, describe, expect, it, vi } from 'vitest';

import { blankBackendModel, candidateBackendModel } from '../components/settings/models/backendCatalog';
import type { AgentSupply, BackendModel } from '../components/settings/models/types';
import { ApiError, type ApiContextType } from '../context/ApiContext';
import {
  directTrialCatalogModels,
  fetchBackendFastModels,
  fetchBackendModels,
  fetchBackendPickerSummary,
  loadBackendModelsWithRefresh,
  modelOptionLabel,
  readHubBackendModels,
  supersedesHubAnswer,
} from './backendModels';
import { resolveEffortOptions } from './effortOptions';

/** No Model Hub record to read, which is what every pre-Hub server, unreadable
 *  answer, and disabled engine amounts to for a picker. */
const noHubCatalog = () => vi.fn().mockResolvedValue(null);

const model = (id: string, overrides: Partial<BackendModel> = {}): BackendModel => ({
  ...blankBackendModel(),
  id,
  ...overrides,
});

const hubAgent = (
  backend: AgentSupply['backend'],
  overrides: Partial<AgentSupply> = {},
): AgentSupply => ({
  backend,
  cli_present: true,
  mode: 'hub',
  menu_kind: backend === 'opencode' ? 'open' : 'fixed',
  sources: { order: [], eligibility: [] },
  routes: {},
  menu: null,
  builtin_models: ['legacy-a', 'legacy-b'],
  ...overrides,
});

describe('fetchBackendModels for OpenCode', () => {
  it('reads the public options catalog without borrowing the native Settings surface', async () => {
    const readOpencodeOptionsForModelPicker = vi.fn().mockResolvedValue({
      ok: true,
      data: {
        models: {
          providers: [
            { id: 'openrouter', models: { 'anthropic/claude-x': {} } },
            { id: 'custom', models: [{ id: 'hub-only' }] },
          ],
        },
        reasoning_options: {
          'custom/hub-only': [{ value: 'high', label: 'High' }],
        },
      },
    });
    const getOpencodeProviders = vi.fn();
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      readOpencodeOptionsForModelPicker,
      getOpencodeProviders,
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'opencode');

    expect(getOpencodeProviders).not.toHaveBeenCalled();
    expect(readOpencodeOptionsForModelPicker).toHaveBeenCalledOnce();
    expect(result.models).toEqual([
      'openrouter/anthropic/claude-x',
      'custom/hub-only',
    ]);
    expect(result.reasoningOptions).toEqual({
      'custom/hub-only': [{ value: 'high', label: 'High' }],
    });
  });

  it('preserves bare Hub ids when the primary catalog falls back to projected options', async () => {
    const readOpencodeOptionsForModelPicker = vi.fn().mockResolvedValue({
      ok: true,
      data: {
        models: {
          providers: [
            {
              id: 'avibe-openai',
              models: {
                'moonshotai/kimi-k2': {
                  vibe_remote: { model_hub_projected: true },
                },
              },
            },
            {
              id: 'avibe-anthropic',
              models: {
                'claude-opus-5': {
                  vibe_remote: { model_hub_projected: true },
                },
              },
            },
          ],
        },
        reasoning_options: {
          'moonshotai/kimi-k2': [{ value: 'high', label: 'High' }],
        },
        source: 'model hub projection (persisted)',
        live: false,
      },
    });
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      readOpencodeOptionsForModelPicker,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'opencode')).resolves.toEqual({
      models: ['moonshotai/kimi-k2', 'claude-opus-5'],
      reasoningOptions: {
        'moonshotai/kimi-k2': [{ value: 'high', label: 'High' }],
      },
      hubUnread: true,
    });
  });

  it('degrades to an empty catalog when the rank may not read the live options endpoint', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      readOpencodeOptionsForModelPicker: vi
        .fn()
        .mockRejectedValue(new ApiError('forbidden', 403, 'instance_access_forbidden')),
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'opencode')).resolves.toEqual({ models: [], hubUnread: true });
  });

  it('still propagates a failure that is not the expected refusal', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      readOpencodeOptionsForModelPicker: vi
        .fn()
        .mockRejectedValue(new ApiError('boom', 500, null)),
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'opencode')).rejects.toBeInstanceOf(ApiError);
  });
});

describe('fetchBackendModels in gateway mode', () => {
  it('projects Avibe models and effort metadata without a CLI fallback', async () => {
    const readModelHubAgentCatalogForModelPicker = vi.fn().mockResolvedValue(hubAgent('vibey', {
      cli_present: false,
      catalog_models: [model('local-model', { display_name: 'Local model', supports_reasoning: false })],
    }));
    const claudeModels = vi.fn();
    const codexModels = vi.fn();
    const readOpencodeOptionsForModelPicker = vi.fn();
    const api = { readModelHubAgentCatalogForModelPicker, claudeModels, codexModels, readOpencodeOptionsForModelPicker } as unknown as ApiContextType;
    expect(await fetchBackendModels(api, 'vibey')).toEqual({
      models: ['local-model'], modelLabels: { 'local-model': 'Local model' }, reasoningOptions: { 'local-model': [] }, effortMenus: {},
      fastModels: [],
      fastUnconfirmed: [],
    });
    expect(readModelHubAgentCatalogForModelPicker).toHaveBeenCalledWith('vibey');
    readModelHubAgentCatalogForModelPicker.mockResolvedValue(null);
    // No answer from Model Hub: the native list, marked as such.
    expect(await fetchBackendModels(api, 'vibey')).toEqual({ models: [], hubUnread: true });
    expect(claudeModels).not.toHaveBeenCalled();
    expect(codexModels).not.toHaveBeenCalled();
    expect(readOpencodeOptionsForModelPicker).not.toHaveBeenCalled();
  });

  it('does not use inherited Object properties as model labels', () => {
    expect(modelOptionLabel('constructor', {})).toBe('constructor');
  });

  it('offers exactly the models the Model Hub catalog holds', async () => {
    const claudeModels = vi.fn();
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('claude', {
          catalog_models: [
            // The backend's own selector: visible in the catalog, never a Route
            // key, so it is not a model anything can be pointed at.
            model('default', { locked: true, routeable: false }),
            model('alpha', {
              display_name: 'Alpha',
              supports_reasoning: true,
              reasoning_efforts: ['low', 'high'],
            }),
            // A fast turn on beta asks for its vendor's fast tier, and one on
            // gamma did too, but gamma's last fast response did not confirm it ran.
            { ...model('beta'), fast_mode: true, fast_mode_confirmed: true },
            { ...model('gamma'), fast_mode: true, fast_mode_confirmed: false },
          ],
        }),
      ),
      claudeModels,
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'claude');

    expect(claudeModels).not.toHaveBeenCalled();
    expect(result).toEqual({
      models: ['alpha', 'beta', 'gamma'],
      modelLabels: { alpha: 'Alpha' },
      reasoningOptions: {
        alpha: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }],
        // Present and empty: `beta` states it does not reason, and only a key
        // the catalog never wrote may fall back to the generic ladder.
        beta: [],
        gamma: [],
      },
      // No row states an effort menu, so nothing is left out or marked.
      effortMenus: {},
      fastModels: ['beta'],
      fastUnconfirmed: ['gamma'],
    });
  });

  it('MH-EFFORT-MENU-001: leaves out an effort every hop refuses and names the Sources that refuse one the others serve', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('vibey', {
          catalog_models: [
            {
              ...model('gpt-6-astra', { supports_reasoning: true, reasoning_efforts: ['low', 'high', 'xhigh', 'ultra'] }),
              // Model Hub's answer for this model now: `ultra` would fail on every
              // hop it routes to; `xhigh` fails only on one of them.
              effort_menu: { omitted: ['ultra'], not_on: { xhigh: ['src_relaygpt1'] } },
            },
            model('grok-4.6', { supports_reasoning: true, reasoning_efforts: ['low', 'high'] }),
          ],
        }),
      ),
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'vibey');

    expect(resolveEffortOptions('vibey', 'gpt-6-astra', result.reasoningOptions)).toEqual(['low', 'high', 'xhigh']);
    expect(result.effortMenus).toEqual({ 'gpt-6-astra': { omitted: ['ultra'], not_on: { xhigh: ['src_relaygpt1'] } } });
    // A model with no evidence is offered exactly what its row declares.
    expect(resolveEffortOptions('vibey', 'grok-4.6', result.reasoningOptions)).toEqual(['low', 'high']);
  });

  it('omits duplicate wire spellings from effort_menu.aliases while keeping distinct tiers and prototype-safe lookups', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('vibey', {
          catalog_models: [
            {
              ...model('gemini-4-carbon', { supports_reasoning: true, reasoning_efforts: ['low', 'medium', 'high', 'xhigh'] }),
              effort_menu: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
            },
            {
              ...model('gemini-4-flash', { supports_reasoning: true, reasoning_efforts: ['none', 'minimal', 'low', 'medium', 'high'] }),
              effort_menu: { omitted: [], not_on: {}, aliases: { none: 'minimal' } },
            },
            {
              ...model('gemini-4-neon', { supports_reasoning: true, reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'] }),
              effort_menu: { omitted: [], not_on: {}, aliases: { max: 'xhigh' } },
            },
            {
              ...model('gpt-6-astra', { supports_reasoning: true, reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'] }),
              effort_menu: { omitted: [], not_on: {}, aliases: { max: 'high' } },
            },
            {
              ...model('proto-safe', { supports_reasoning: true, reasoning_efforts: ['constructor', 'toString', 'high'] }),
              effort_menu: { omitted: [], not_on: {}, aliases: {} },
            },
          ],
        }),
      ),
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'vibey');

    expect(resolveEffortOptions('vibey', 'gemini-4-carbon', result.reasoningOptions)).toEqual(['low', 'medium', 'high']);
    expect(resolveEffortOptions('vibey', 'gemini-4-flash', result.reasoningOptions)).toEqual(['minimal', 'low', 'medium', 'high']);
    expect(resolveEffortOptions('vibey', 'gemini-4-neon', result.reasoningOptions)).toEqual(['low', 'medium', 'high', 'xhigh']);
    expect(resolveEffortOptions('vibey', 'gpt-6-astra', result.reasoningOptions)).toEqual(['low', 'medium', 'high', 'xhigh']);
    expect(resolveEffortOptions('vibey', 'proto-safe', result.reasoningOptions)).toEqual(['constructor', 'toString', 'high']);
    expect(result.effortMenus?.['gemini-4-carbon']).toEqual({ omitted: [], not_on: {}, aliases: { xhigh: 'high' } });
    expect(result.effortMenus?.['gemini-4-neon']).toEqual({ omitted: [], not_on: {}, aliases: { max: 'xhigh' } });
  });

  it('tells an unread Model Hub from a confirmed Direct answer, so a Hub answer is replaced only by an answer', async () => {
    const claudeModels = vi.fn().mockResolvedValue({ ok: true, models: ['sonnet'] });
    const read = vi.fn().mockResolvedValueOnce(null).mockResolvedValueOnce({ backend: 'claude', mode: 'direct' });
    const api = { readModelHubAgentCatalogForModelPicker: read, claudeModels } as unknown as ApiContextType;

    const unread = await fetchBackendModels(api, 'claude');
    const direct = await fetchBackendModels(api, 'claude');
    expect(unread.hubUnread).toBe(true);
    expect(direct.hubUnread).toBeUndefined();
    // A surface that had a Hub answer keeps it over an unread Hub, and takes a Direct one.
    expect(supersedesHubAnswer(unread, true)).toBe(false);
    expect(supersedesHubAnswer(direct, true)).toBe(true);
  });

  it('states "no efforts" for every routeable model the catalog says does not reason', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('codex', {
          catalog_models: [
            // Efforts left behind by an earlier fill: the row now says it does
            // not reason, and the runtime drops the variants for exactly that
            // reason, so the picker must not offer them either.
            model('off-with-leftovers', { supports_reasoning: false, reasoning_efforts: ['low', 'high'] }),
            // A model that reasons but names no ladder — "omit the parameter".
            model('on-without-efforts', { supports_reasoning: true, reasoning_efforts: [] }),
            // Unset stays unset: the row never denies reasoning, so its own
            // empty list is what the picker reports.
            model('unset', { supports_reasoning: null, reasoning_efforts: [] }),
          ],
        }),
      ),
      codexModels: vi.fn(),
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'codex');

    expect(result.reasoningOptions).toEqual({
      'off-with-leftovers': [],
      'on-without-efforts': [],
      unset: [],
    });
    // And the resolver reads those keys as an answer rather than a gap.
    for (const id of result.models) {
      expect(resolveEffortOptions('codex', id, result.reasoningOptions)).toEqual([]);
    }
  });

  it('keeps the efforts a picked candidate arrived with, all the way to the Route editor', async () => {
    // Built the way the picker builds it — a checkbox, no editor — so this is
    // the whole path from 「the server proposed these tiers」 to 「the Route
    // editor offers them」. A floor that answered `supports_reasoning: false`
    // on the row's behalf broke it here: the projection reads that as 「this
    // model does not reason」 and suppresses the very efforts the row was
    // created with, leaving a reasoning model with nothing to select.
    const picked = candidateBackendModel({
      id: 'glm-5.2',
      display_name: 'GLM 5.2',
      reasoning_efforts: ['low', 'high'],
      suppliers: [{ source_id: 'src_relay0001', source_name: 'relay.example', model_id: 'glm-5.2-air' }],
      origin: 'provider',
    });
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('codex', { catalog_models: [picked] }),
      ),
      codexModels: vi.fn(),
    } as unknown as ApiContextType;

    // The row states no capability at all: `null` leaves the backend's own
    // default in force, which is the only honest reading of a row nobody
    // opened.
    expect(picked.supports_reasoning).toBeNull();
    expect(picked.supports_tools).toBeNull();

    const result = await fetchBackendModels(api, 'codex');

    expect(resolveEffortOptions('codex', 'glm-5.2', result.reasoningOptions)).toEqual(['low', 'high']);
  });

  it('treats model ids as data rather than Object properties', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('codex', {
          catalog_models: [
            model('constructor', {
              display_name: 'Constructor',
              supports_reasoning: true,
              reasoning_efforts: ['high'],
            }),
            model('__proto__', { display_name: 'Prototype', reasoning_efforts: [] }),
          ],
        }),
      ),
      codexModels: vi.fn(),
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'codex');

    expect(result.models).toEqual(['constructor', '__proto__']);
    expect(result.modelLabels.constructor).toBe('Constructor');
    expect(result.modelLabels.__proto__).toBe('Prototype');
    expect(Object.prototype.hasOwnProperty.call(result.modelLabels, '__proto__')).toBe(true);
    expect(resolveEffortOptions('codex', 'constructor', result.reasoningOptions)).toEqual(['high']);
    expect(resolveEffortOptions('codex', '__proto__', result.reasoningOptions)).toEqual([]);
  });

  it('picks up a model the user just added and drops one they removed', async () => {
    const readModelHubAgentCatalogForModelPicker = vi
      .fn()
      .mockResolvedValueOnce(hubAgent('codex', { catalog_models: [model('kept'), model('removed')] }))
      .mockResolvedValueOnce(hubAgent('codex', { catalog_models: [model('kept'), model('added')] }));
    const api = {
      readModelHubAgentCatalogForModelPicker,
      codexModels: vi.fn(),
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'codex')).resolves.toMatchObject({
      models: ['kept', 'removed'],
    });
    await expect(fetchBackendModels(api, 'codex')).resolves.toMatchObject({
      models: ['kept', 'added'],
    });
  });

  it('excludes retained non-routeable Hub models without falling back to the native catalog', async () => {
    const claudeModels = vi.fn().mockResolvedValue({ ok: true, models: ['native-fallback'] });
    const read = vi
      .fn()
      .mockResolvedValueOnce(
        hubAgent('claude', {
          catalog_models: [
            model('gemini-3.8-flash-high', {
              display_name: 'Gemini 3.8 Flash High',
              locked: false,
              routeable: false,
              supports_reasoning: true,
              reasoning_efforts: ['low', 'high'],
            }),
            model('gemini-3.8-flash-tiered', {
              display_name: 'Gemini 3.8 Flash Tiered',
              locked: false,
              routeable: true,
              supports_reasoning: true,
              reasoning_efforts: ['low', 'high'],
            }),
          ],
        }),
      )
      .mockResolvedValueOnce(
        hubAgent('claude', {
          catalog_models: [
            model('gemini-3.8-flash-high', {
              display_name: 'Gemini 3.8 Flash High',
              locked: false,
              routeable: false,
            }),
          ],
        }),
      );
    const api = {
      readModelHubAgentCatalogForModelPicker: read,
      claudeModels,
    } as unknown as ApiContextType;

    const mixed = await fetchBackendModels(api, 'claude');
    expect(mixed.models).toEqual(['gemini-3.8-flash-tiered']);
    expect(mixed.modelLabels).toEqual({ 'gemini-3.8-flash-tiered': 'Gemini 3.8 Flash Tiered' });
    expect(Object.keys(mixed.reasoningOptions ?? {})).toEqual(['gemini-3.8-flash-tiered']);

    const allUnrouteable = await fetchBackendModels(api, 'claude');
    expect(allUnrouteable.models).toEqual([]);
    expect(allUnrouteable.modelLabels).toEqual({});
    expect(claudeModels).not.toHaveBeenCalled();
  });

  it('keeps an emptied catalog empty instead of reopening the backend list', async () => {
    const codexModels = vi.fn().mockResolvedValue({ ok: true, models: ['gpt-old'] });
    const api = {
      readModelHubAgentCatalogForModelPicker: vi
        .fn()
        .mockResolvedValue(hubAgent('codex', { catalog_models: [] })),
      codexModels,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'codex')).resolves.toEqual({
      models: [],
      modelLabels: {},
      reasoningOptions: {},
      effortMenus: {},
      fastModels: [],
      fastUnconfirmed: [],
    });
    expect(codexModels).not.toHaveBeenCalled();
  });

  it('never starts OpenCode to list models the catalog already names', async () => {
    const readOpencodeOptionsForModelPicker = vi.fn();
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        hubAgent('opencode', { catalog_models: [model('openrouter/anthropic/claude-x')] }),
      ),
      readOpencodeOptionsForModelPicker,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'opencode')).resolves.toMatchObject({
      models: ['openrouter/anthropic/claude-x'],
      // OpenCode has no shared default set to fall back to, so its per-model
      // answer has to arrive as an answer rather than as a missing key.
      reasoningOptions: { 'openrouter/anthropic/claude-x': [] },
    });
    expect(readOpencodeOptionsForModelPicker).not.toHaveBeenCalled();
  });
});

describe('fetchBackendModels outside gateway mode', () => {
  it('uses the backend own catalog in direct mode, whatever the Hub has stored', async () => {
    const claudeModels = vi.fn().mockResolvedValue({
      ok: true,
      models: ['native-a'],
      model_labels: { 'native-a': 'Native A' },
    });
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(
        // A direct backend reaches its provider itself, so this stored catalog
        // describes a gateway that is not in the path.
        hubAgent('claude', { mode: 'direct', routes: null, catalog_models: [model('hub-only')] }),
      ),
      claudeModels,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'claude')).resolves.toMatchObject({
      models: ['native-a'],
      modelLabels: { 'native-a': 'Native A' },
    });
    expect(claudeModels).toHaveBeenCalledOnce();
  });

  it('uses the backend own catalog while a server predating the Hub catalog answers', async () => {
    const claudeModels = vi.fn().mockResolvedValue({ ok: true, models: ['native-a'] });
    const api = {
      // Hub mode, and no `catalog_models` key at all — the rolling-upgrade
      // window, where a synthesized list would be this client's invention.
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(hubAgent('claude')),
      claudeModels,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'claude')).resolves.toMatchObject({ models: ['native-a'] });
    expect(claudeModels).toHaveBeenCalledOnce();
  });

  it('uses the backend own catalog when the Model Hub cannot be read at all', async () => {
    const claudeModels = vi.fn().mockResolvedValue({ ok: true, models: ['native-a'] });
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      claudeModels,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'claude')).resolves.toMatchObject({ models: ['native-a'] });
    expect(claudeModels).toHaveBeenCalledOnce();
  });

  it('refuses a record that describes a different backend', async () => {
    const codexModels = vi.fn().mockResolvedValue({ ok: true, models: ['gpt-native'] });
    const api = {
      readModelHubAgentCatalogForModelPicker: vi
        .fn()
        .mockResolvedValue(hubAgent('claude', { catalog_models: [model('alpha')] })),
      codexModels,
    } as unknown as ApiContextType;

    await expect(fetchBackendModels(api, 'codex')).resolves.toMatchObject({ models: ['gpt-native'] });
  });
});

describe('loadBackendModelsWithRefresh', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('delivers the immediate snapshot and silently refetches after refresh', async () => {
    vi.useFakeTimers();
    const codexModels = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        models: ['gpt-old'],
        catalog_refresh_pending: true,
      })
      .mockResolvedValueOnce({
        ok: true,
        models: ['gpt-old', 'gpt-new'],
        catalog_refresh_pending: false,
      });
    const api = {
      readModelHubAgentCatalogForModelPicker: noHubCatalog(),
      codexModels,
    } as unknown as ApiContextType;
    const snapshots: string[][] = [];

    const cancel = loadBackendModelsWithRefresh(api, 'codex', (result) => {
      snapshots.push(result.models);
    });

    await vi.advanceTimersByTimeAsync(0);
    expect(snapshots).toEqual([['gpt-old']]);

    await vi.advanceTimersByTimeAsync(3_500);
    expect(snapshots).toEqual([['gpt-old'], ['gpt-old', 'gpt-new']]);
    expect(codexModels).toHaveBeenCalledTimes(2);

    cancel();
  });

  it('settles on the persisted catalog without polling for a refresh it cannot have', async () => {
    vi.useFakeTimers();
    const readModelHubAgentCatalogForModelPicker = vi
      .fn()
      .mockResolvedValue(hubAgent('codex', { catalog_models: [model('kept')] }));
    const api = { readModelHubAgentCatalogForModelPicker } as unknown as ApiContextType;
    const snapshots: string[][] = [];

    const cancel = loadBackendModelsWithRefresh(api, 'codex', (result) => {
      snapshots.push(result.models);
    });

    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(3_500);

    // A stored list has no remote refresh pending behind it, so the loader has
    // nothing to wait for and asks once.
    expect(snapshots).toEqual([['kept']]);
    expect(readModelHubAgentCatalogForModelPicker).toHaveBeenCalledOnce();

    cancel();
  });
});

describe('direct assistant_trial catalog', () => {
  it('consumes a direct assistant_trial catalog with labels and per-model efforts without Hub or native probes', async () => {
    const claudeModels = vi.fn();
    const readOpencodeOptionsForModelPicker = vi.fn();
    const trialAgent = {
      backend: 'acp_kimi',
      mode: 'direct' as const,
      source: 'assistant_trial',
      catalog_models: [
        {
          id: 'kimi-k2',
          display_name: 'Kimi K2',
          reasoning_efforts: ['low', 'high'],
          routeable: true,
        },
        {
          id: 'kimi-fast',
          display_name: 'Kimi Fast',
          reasoning_efforts: [],
          routeable: true,
        },
        {
          id: 'constructor',
          display_name: 'Constructor Safe',
          reasoning_efforts: ['medium'],
          routeable: true,
        },
        {
          id: 'kimi-unrouteable',
          display_name: 'Hidden',
          reasoning_efforts: ['high'],
          routeable: false,
        },
      ],
    };
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(trialAgent),
      claudeModels,
      readOpencodeOptionsForModelPicker,
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'acp_kimi');

    expect(result.models).toEqual(['kimi-k2', 'kimi-fast', 'constructor']);
    expect(result.catalogSource).toBe('assistant_trial');
    expect(result.effortMenus).toBeUndefined();
    expect(result.fastModels).toBeUndefined();
    expect(result.fastUnconfirmed).toBeUndefined();
    expect(result.hubUnread).toBeUndefined();
    expect(modelOptionLabel('kimi-k2', result.modelLabels)).toBe('Kimi K2');
    expect(modelOptionLabel('constructor', result.modelLabels)).toBe('Constructor Safe');
    expect(modelOptionLabel('toString', result.modelLabels)).toBe('toString');
    expect(resolveEffortOptions('acp_kimi', 'kimi-k2', result.reasoningOptions)).toEqual(['low', 'high']);
    expect(resolveEffortOptions('acp_kimi', 'kimi-fast', result.reasoningOptions)).toEqual([]);
    expect(resolveEffortOptions('acp_kimi', null, result.reasoningOptions)).toEqual([]);
    expect(claudeModels).not.toHaveBeenCalled();
    expect(readOpencodeOptionsForModelPicker).not.toHaveBeenCalled();

    // Closed pickers read persisted display labels; Hub-only and fast-tier reads ignore direct trial catalogs.
    await expect(fetchBackendPickerSummary(api, 'acp_kimi')).resolves.toMatchObject({
      labels: {
        'kimi-k2': 'Kimi K2',
        'kimi-fast': 'Kimi Fast',
        constructor: 'Constructor Safe',
      },
    });
    await expect(fetchBackendFastModels(api, 'acp_kimi')).resolves.toEqual({ offered: [], unconfirmed: [] });
    await expect(readHubBackendModels(api, 'acp_kimi')).resolves.toBeNull();

    const unreadApi = { readModelHubAgentCatalogForModelPicker: noHubCatalog() } as unknown as ApiContextType;
    await expect(fetchBackendFastModels(unreadApi, 'vibey')).resolves.toBeNull();
  });

  it('treats an empty direct assistant_trial catalog as authoritative with no models or efforts', async () => {
    const api = {
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue({
        backend: 'acp_goose',
        mode: 'direct' as const,
        source: 'assistant_trial',
        catalog_models: [],
      }),
    } as unknown as ApiContextType;

    const result = await fetchBackendModels(api, 'acp_goose');

    expect(result.models).toEqual([]);
    expect(result.catalogSource).toBe('assistant_trial');
    expect(result.effortMenus).toBeUndefined();
    expect(result.hubUnread).toBeUndefined();
    expect(resolveEffortOptions('acp_goose', null, result.reasoningOptions)).toEqual([]);
    await expect(fetchBackendPickerSummary(api, 'acp_goose')).resolves.toMatchObject({ labels: {} });
  });

  it('ignores non-trial direct replies and backend mismatches', () => {
    expect(
      directTrialCatalogModels(
        {
          backend: 'acp_kimi',
          mode: 'direct',
          source: 'other',
          catalog_models: [{ id: 'x', display_name: 'X', reasoning_efforts: [], routeable: true }],
        },
        'acp_kimi',
      ),
    ).toBeNull();
    expect(
      directTrialCatalogModels(
        {
          backend: 'acp_other',
          mode: 'direct',
          source: 'assistant_trial',
          catalog_models: [{ id: 'x', display_name: 'X', reasoning_efforts: [], routeable: true }],
        },
        'acp_kimi',
      ),
    ).toBeNull();
    expect(
      directTrialCatalogModels(
        {
          backend: 'acp_kimi',
          mode: 'direct',
          source: 'assistant_trial',
          catalog_models: null,
        },
        'acp_kimi',
      ),
    ).toBeNull();
  });
});
