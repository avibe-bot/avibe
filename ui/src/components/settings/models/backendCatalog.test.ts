import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';

import { describe, expect, it, vi } from 'vitest';

import {
  applyBackendCatalogIntent,
  applyModelsDevMatch,
  applyModelsDevParameters,
  backendCatalogIntent,
  backendCatalogIntentApplied,
  blankBackendModel,
  candidateBackendModel,
  catalogModelIds,
  catalogModels,
  backendModelId,
  chosenCandidate,
  draftRowFor,
  draftWithId,
  heldRowFor,
  hintedCandidates,
  offeredCandidates,
  MODELS_DEV_FIELDS,
  clearModelsDevParameters,
  modelsDevBaseId,
  pickerGroups,
  readBackendCatalogBaseline,
  sameBackendModel,
  settleBackendCatalogRenames,
} from './backendCatalog';
import type {
  AgentSupply,
  BackendModel,
  BackendModelCandidates,
  ModelCandidate,
  ModelCandidateSupplier,
  ModelsDevMatch,
} from './types';

const model = (id: string, overrides: Partial<BackendModel> = {}): BackendModel => ({
  ...blankBackendModel(),
  id,
  ...overrides,
});

const agent: AgentSupply = {
  backend: 'claude',
  cli_present: true,
  mode: 'hub',
  menu_kind: 'fixed',
  sources: { order: [], eligibility: [] },
  builtin_models: ['legacy-a', 'legacy-b'],
  routes: {},
  menu: null,
};

const match: ModelsDevMatch = {
  provider_id: 'anthropic',
  provider_name: 'Anthropic',
  model_id: 'claude-sonnet-4-5',
  models_dev_id: 'anthropic/claude-sonnet-4-5',
  display_name: 'Claude Sonnet 4.5',
  context_window: 200000,
  max_output_tokens: 64000,
  input_modalities: ['text', 'image', 'pdf'],
  output_modalities: ['text'],
  supports_tools: true,
  supports_reasoning: true,
  reasoning_efforts: ['low', 'high'],
  native_protocol: 'anthropic',
};

describe('catalogModelIds', () => {
  it('enumerates routeable rows in catalog order', () => {
    const catalogued: AgentSupply = {
      ...agent,
      catalog_models: [
        model('second'),
        model('default', { locked: true, routeable: false }),
        model('first'),
      ],
    };

    expect(catalogModelIds(catalogued)).toEqual(['second', 'first']);
  });

  it('keeps a locked row routeable when the server says it names a route key', () => {
    const catalogued: AgentSupply = { ...agent, catalog_models: [model('pinned', { locked: true })] };

    expect(catalogModelIds(catalogued)).toEqual(['pinned']);
  });

  it('falls back to the legacy projection while the server predates the catalog', () => {
    expect(catalogModels(agent)).toBeNull();
    expect(catalogModelIds(agent)).toEqual(['legacy-a', 'legacy-b']);
    expect(catalogModelIds({ ...agent, menu_kind: 'open', builtin_models: null, menu: { view: 'featured', checked: ['x'] } }))
      .toEqual(['x']);
  });

  it('prefers an empty catalog over the legacy projection once the server sends one', () => {
    expect(catalogModelIds({ ...agent, catalog_models: [] })).toEqual([]);
  });
});

describe('applyModelsDevMatch', () => {
  it('names the row after the model that was picked and fills the rest from it', () => {
    const draft = model('half-typed-anthro', { locked: true, routeable: false });

    const filled = applyModelsDevMatch(draft, match, 'models_dev', 'codex');

    // Choosing a suggestion is choosing a model, not decorating one, so the row
    // carries that model's own id — the one a backend accepts, not the
    // models.dev catalog key.
    expect(filled.id).toBe(match.model_id);
    expect(filled.id).not.toBe(match.models_dev_id);
    // Asserted as the whole row rather than field by field: every field is
    // either answered by the match or left as the draft had it, so a field the
    // mirror gains fails here instead of quietly arriving unfilled.
    expect(filled).toEqual({
      ...draft,
      id: match.model_id,
      origin: 'models_dev',
      models_dev_id: match.models_dev_id,
      display_name: match.display_name,
      context_window: match.context_window,
      max_output_tokens: match.max_output_tokens,
      input_modalities: match.input_modalities,
      output_modalities: match.output_modalities,
      supports_tools: match.supports_tools,
      supports_reasoning: match.supports_reasoning,
      reasoning_efforts: match.reasoning_efforts,
    });
    // The server's own projections are not the match's to state.
    expect(filled.locked).toBe(true);
    expect(filled.routeable).toBe(false);
  });

  it('takes the origin from the caller so a re-fill never rewrites how the row was created', () => {
    expect(applyModelsDevMatch(model('m', { origin: 'manual' }), match, 'manual', 'codex').origin).toBe('manual');
    expect(applyModelsDevMatch(blankBackendModel(), match, 'models_dev', 'codex').origin).toBe('models_dev');
  });

  it('copies the match lists instead of aliasing them', () => {
    const filled = applyModelsDevMatch(model('m'), match, 'models_dev', 'codex');
    filled.reasoning_efforts.push('mutated');

    expect(match.reasoning_efforts).toEqual(['low', 'high']);
  });
});

describe('applyModelsDevParameters', () => {
  it('describes the row from the match and leaves its ID and its name alone', () => {
    const draft = model('relay/house-name', { display_name: 'House name', origin: 'provider', locked: true });

    const described = applyModelsDevParameters(draft, match, draft.origin, null);

    // Asserted as the whole row: everything the catalog decides arrives, and the
    // two things that say WHICH model this is — and how the row was created —
    // stay as they were. A saved row is passed no backend, so the API it is
    // answered on is not the catalog's to change either.
    expect(described).toEqual({
      ...draft,
      models_dev_id: match.models_dev_id,
      context_window: match.context_window,
      max_output_tokens: match.max_output_tokens,
      input_modalities: match.input_modalities,
      output_modalities: match.output_modalities,
      supports_tools: match.supports_tools,
      supports_reasoning: match.supports_reasoning,
      reasoning_efforts: match.reasoning_efforts,
    });
    expect('native_protocol' in described).toBe('native_protocol' in draft);
  });

  it('brings the API with the description only for an OpenCode row being added', () => {
    const answered = { ...match, native_protocol: 'anthropic' as const };
    expect(applyModelsDevParameters(blankBackendModel(), answered, 'models_dev', 'opencode').native_protocol).toBe('anthropic');
    expect('native_protocol' in applyModelsDevParameters(blankBackendModel(), answered, 'models_dev', 'codex')).toBe(false);
  });

  it('reads a catalog key, or a prefixed model ID, as the registered name', () => {
    expect(modelsDevBaseId('anthropic/claude-opus-4')).toBe('claude-opus-4');
    expect(modelsDevBaseId('claude-opus-4')).toBe('claude-opus-4');
  });
});

/**
 * Clearing a fill, asserted over every field the fill owns. `MODELS_DEV_FIELDS`
 * is the fixture, so a field added to `applyModelsDevMatch` alone fails the
 * first case instead of surviving 「Clear parameters」 unnoticed.
 */
describe('clearModelsDevParameters', () => {
  /** A match differing from the blank row in every field it fills, so 「the fill
   *  set this」 is never indistinguishable from 「it was already blank」. */
  const sentinel: ModelsDevMatch = {
    ...match,
    model_id: 'sentinel',
    display_name: 'Sentinel',
    context_window: 1,
    max_output_tokens: 2,
    input_modalities: ['image'],
    output_modalities: ['audio'],
    supports_tools: null,
    supports_reasoning: true,
    reasoning_efforts: ['sentinel'],
  };
  const fill = () => applyModelsDevMatch(blankBackendModel(), sentinel, 'models_dev', 'opencode');

  const same = (left: unknown, right: unknown): boolean =>
    Array.isArray(left) && Array.isArray(right)
      ? left.length === right.length && left.every((value, index) => value === right[index])
      : left === right;

  const changedFrom = (before: BackendModel, after: BackendModel): Set<string> =>
    new Set(Object.keys(after).filter((key) => !same(
      before[key as keyof BackendModel],
      after[key as keyof BackendModel],
    )));

  it('owns exactly the fields the fill writes', () => {
    // Both directions at once: the constant matches the applier, and the
    // sentinel really does move every one of them off the blank floor.
    expect(changedFrom(blankBackendModel(), fill())).toEqual(new Set([...MODELS_DEV_FIELDS, 'id']));
  });

  it('takes every parameter back to the blank form and keeps the id and the name', () => {
    // Under an id the user retyped, with their own edits on top of the fill:
    // clearing is 「start these from empty」, so the edits go with the fill.
    const edited: BackendModel = { ...fill(), id: 'sentinel-relay', context_window: 7, reasoning_efforts: ['mine'] };

    expect(clearModelsDevParameters(edited)).toEqual({ ...blankBackendModel(), id: 'sentinel-relay', display_name: 'Sentinel' });
  });
});

describe('the bare id chokepoint', () => {
  it('applies the same canonical spelling to OpenCode and Codex', () => {
    for (const id of ['glm-5.2', 'namespace/model', 'a/b/c']) {
      expect(backendModelId(` ${id} `)).toBe(id);
      expect(draftWithId(blankBackendModel(), id, 'opencode').id).toBe(id);
      expect(draftWithId(blankBackendModel(), id, 'codex').id).toBe(id);
    }
  });

  it('defaults only a typed OpenCode row to Responses', () => {
    const row = model('kept', { display_name: 'Kept', context_window: 200_000, origin: 'manual' });

    expect(draftWithId(row, 'glm-5.2', 'opencode')).toEqual({
      ...row,
      id: 'glm-5.2',
      native_protocol: 'openai_responses',
    });
    expect(draftWithId(row, 'glm-5.2', 'codex')).toEqual({ ...row, id: 'glm-5.2' });
  });

  it('takes both the bare id and native protocol from a models.dev match', () => {
    const filled = applyModelsDevMatch(
      blankBackendModel(),
      { ...match, model_id: 'glm-5.2', native_protocol: 'anthropic' },
      'models_dev',
      'opencode',
    );

    expect(filled.id).toBe('glm-5.2');
    expect(filled.native_protocol).toBe('anthropic');
  });
});

/**
 * What makes 「the only write」 true.
 *
 * The property above is about `draftWithId`; it says nothing about a producer
 * that sets `id` itself. That is the defect that shipped twice, so it is checked
 * mechanically rather than by review: outside the module that owns the rule,
 * `backendModelId` may be read for display but never assigned to an `id`. A
 * producer that reaches for the resolver directly is one that is about to write
 * a draft field without the write that carries the rule.
 */
const SRC_DIR = join(process.cwd(), 'src');
const OWNER = 'components/settings/models/backendCatalog.ts';

/**
 * Every module that ships, by path relative to the source root.
 *
 * Recursive, and tests excluded. Recursive because a producer one folder down is
 * exactly the one a flat read would miss, and a boundary test that can be
 * escaped by moving a file is a boundary in name only — which is why the walk
 * starts at the source root rather than at the Model Hub's own folder. A
 * producer in another folder is the same producer: setup's route step reached
 * past both chokepoints below from `components/onboarding`, and shipped a
 * defaulted protocol and an addition that promised nothing about its suppliers
 * while a Hub-scoped walk stayed green.
 */
const shippedModules = (): { name: string; source: string }[] => {
  const walk = (dir: string): string[] => readdirSync(dir, { withFileTypes: true }).flatMap((entry) => (
    entry.isDirectory() ? walk(join(dir, entry.name)) : [join(dir, entry.name)]
  ));
  return walk(SRC_DIR)
    .filter((path) => /\.tsx?$/.test(path) && !/\.test\.tsx?$/.test(path))
    .map((path) => ({ name: relative(SRC_DIR, path), source: readFileSync(path, 'utf8') }));
};

/** Whoever calls this, outside the module that owns the rule, is who breaks it. */
const callersOutsideOwner = (call: RegExp) => shippedModules()
  .filter((module) => module.name !== OWNER && call.test(module.source))
  .map((module) => module.name);

describe('the id chokepoint boundary', () => {
  /** `id:` or `id =` fed from the resolver, however the call is spelled or
   *  wrapped — the assignment is the part that matters, not the formatting. */
  const ASSIGNS_FROM_RESOLVER = /\bid\s*[:=]\s*[^;,\n]*\bbackendModelId\s*\(/;

  it('lets no module outside the resolver’s own write the id from it', () => {
    expect(callersOutsideOwner(ASSIGNS_FROM_RESOLVER)).toEqual([]);
  });
});

describe('candidateBackendModel', () => {
  const candidate: ModelCandidate = {
    id: 'glm-5.2',
    display_name: 'GLM 5.2',
    reasoning_efforts: ['low', 'high'],
    suppliers: [{ source_id: 'src_relay0001', source_name: 'relay.example', model_id: 'glm-5.2-air' }],
    origin: 'provider',
  };

  it('copies what the server proposed and states nothing else at all', () => {
    const drafted = candidateBackendModel(candidate);

    // `PUT` stores the request literally, so a context window nobody stated
    // would persist as if the user had. Whole-row equality is what says so: a
    // value the proposal grows is either answered here or still unstated.
    //
    // Written out rather than spread from `blankBackendModel()`, because THAT
    // is the row under test. Spreading the editor's floor here would assert
    // that a picked row inherits the editor's defaults, which is the defect: a
    // new manual default would flow into every picked row and this test would
    // approve it. A literal makes the row's own claims the subject, so a field
    // added to `BackendModel` has to be decided here before it can ship.
    expect(drafted).toEqual({
      id: candidate.id,
      display_name: candidate.display_name,
      origin: candidate.origin,
      reasoning_efforts: candidate.reasoning_efforts,
      models_dev_id: null,
      context_window: null,
      max_output_tokens: null,
      // No editor opened, so there was nobody to show a default to: the row
      // asserts no capability and no modality. `null` is not `false` — the
      // projection omits the capability and the backend's own default stands.
      input_modalities: [],
      output_modalities: [],
      supports_tools: null,
      supports_reasoning: null,
      locked: false,
      routeable: true,
    });
    // The editor's floor is a different row and stays that way: these four are
    // exactly what it adds, and none of them may reach a pick.
    expect(blankBackendModel()).toMatchObject({
      input_modalities: ['text'],
      output_modalities: ['text'],
      supports_tools: true,
      supports_reasoning: false,
    });
    // The suppliers the picker displayed travel as the write's
    // `expected_suppliers`; a catalog row names no Source at all.
    expect(Object.keys(drafted)).not.toContain('suppliers');
  });

  it('copies an exact models.dev description whole when the server states one', () => {
    const described: ModelCandidate = {
      ...candidate,
      models_dev_id: 'zhipuai/glm-5.2',
      context_window: 128_000,
      max_output_tokens: null,
      input_modalities: ['text', 'image'],
      output_modalities: ['text'],
      supports_tools: true,
      supports_reasoning: true,
    };

    // Stated by the server, so a pick carries it into the draft rather than
    // leaving the user to look it up in the editor.
    expect(candidateBackendModel(described)).toMatchObject({
      models_dev_id: 'zhipuai/glm-5.2',
      context_window: 128_000,
      max_output_tokens: null,
      input_modalities: ['text', 'image'],
      output_modalities: ['text'],
      supports_tools: true,
      supports_reasoning: true,
      origin: 'provider',
    });
  });

  it('copies the proposed efforts instead of aliasing them', () => {
    candidateBackendModel(candidate).reasoning_efforts.push('mutated');

    expect(candidate.reasoning_efforts).toEqual(['low', 'high']);
  });
});

/**
 * Which row an id names, stated over where a row can be, not over who asks.
 *
 * The defect this closes reached the user through two different doors — the
 * picker re-adding a removed model and the editor being seeded with its id — so
 * the property is about the stores, and every door inherits it by asking. The
 * proposal is held constant throughout: what decides the answer is where a row
 * already exists, never what the server said about it.
 */
describe('the row chokepoint', () => {
  const proposal: ModelCandidate = {
    id: 'glm-5.2',
    display_name: 'GLM 5.2',
    reasoning_efforts: ['low'],
    suppliers: [{ source_id: 'src_relay0001', source_name: 'relay.example', model_id: 'glm-5.2-air' }],
    origin: 'provider',
  };

  /** A row carrying what a proposal cannot restate: the fields the user stated
   *  themselves, which are exactly the ones the defect cleared. */
  const stated = (id: string) => model(id, {
    display_name: 'GLM 5.2 (mine)',
    context_window: 200_000,
    max_output_tokens: 64_000,
    input_modalities: ['text', 'image'],
    output_modalities: ['text'],
    supports_tools: true,
    models_dev_id: 'zhipuai/glm-5.2',
    origin: 'models_dev',
  });

  /** Every arrangement of the two stores, so 「wherever it exists」 is covered by
   *  construction rather than by the cases anyone thought to name. A store that
   *  holds an unrelated row is what says the answer comes from a match and not
   *  from a store being non-empty. */
  const HOLDING = [
    { where: 'the draft', held: [stated('glm-5.2')], saved: [] as BackendModel[] },
    { where: 'the baseline', held: [], saved: [stated('glm-5.2')] },
    { where: 'both', held: [stated('glm-5.2')], saved: [stated('glm-5.2')] },
    { where: 'the draft, beside other rows', held: [model('alpha'), stated('glm-5.2')], saved: [model('beta')] },
    { where: 'the baseline, beside other rows', held: [model('alpha')], saved: [model('beta'), stated('glm-5.2')] },
  ];

  it('answers with the row that already exists, wherever it exists', () => {
    for (const { where, held, saved } of HOLDING) {
      expect(heldRowFor(proposal.id, held, saved), where).toEqual(stated('glm-5.2'));
      expect(draftRowFor(chosenCandidate(proposal), held, saved), where).toEqual(stated('glm-5.2'));
    }
  });

  it('yields the baseline row when a removed saved model is re-added', () => {
    const saved = stated('glm-5.2');
    // 「Remove it, change my mind, re-add it」: the draft no longer holds the row,
    // the baseline still does, and `PUT`'s three-way merge reads any difference
    // as an edit — so anything short of deep equality persists as a clearing the
    // user never asked for.
    expect(draftRowFor(chosenCandidate(proposal), [], [saved])).toEqual(saved);
  });

  it('builds from the pick\'s own row, else the proposal, only when neither store holds the id', () => {
    expect(heldRowFor(proposal.id, [model('alpha')], [model('beta')])).toBeNull();
    expect(draftRowFor(chosenCandidate(proposal), [model('alpha')], [model('beta')])).toEqual(candidateBackendModel(proposal));
    // A catalog or typed pick carries the row it lands as — but never over the user's own.
    const own = { ...chosenCandidate(proposal), row: stated('glm-5.2') };
    expect(draftRowFor(own, [model('alpha')], [])).toEqual(stated('glm-5.2'));
    expect(draftRowFor({ ...own, row: model('glm-5.2') }, [], [stated('glm-5.2')])).toEqual(stated('glm-5.2'));
  });

  it('has nothing to hand back for the id a blank draft opens with', () => {
    // The editor's seed is the query the user typed, and it is empty when they
    // asked for a custom row without typing one. Nothing may match it, or that
    // door would open on whatever row the list happens to hold.
    expect(heldRowFor('', [stated('glm-5.2')], [stated('alpha')])).toBeNull();
  });
});

/**
 * What makes 「every door asks」 true.
 *
 * The property above is about the stores; it says nothing about a producer that
 * builds a row from a candidate itself, which is the defect that shipped three
 * times. So it is checked mechanically: outside the module that owns the rule,
 * nothing calls the builder at all — reaching for it is reaching past the only
 * function that can find the row the user already has.
 */
describe('the row chokepoint boundary', () => {
  const BUILDS_FROM_A_CANDIDATE = /\bcandidateBackendModel\s*\(/;

  it('lets no module outside the chokepoint’s own build a row from a candidate', () => {
    expect(callersOutsideOwner(BUILDS_FROM_A_CANDIDATE)).toEqual([]);
  });
});

describe('sameBackendModel', () => {
  it('ignores the server-derived projections', () => {
    expect(sameBackendModel(model('m'), model('m', { locked: true, routeable: false }))).toBe(true);
  });

  it('separates an unstated capability from a stated no', () => {
    // Treating them as equal would swallow the write that answers the question.
    expect(sameBackendModel(model('m', { supports_tools: null }), model('m', { supports_tools: false }))).toBe(false);
    expect(sameBackendModel(model('m', { supports_tools: null }), model('m', { supports_tools: null }))).toBe(true);
  });

  it('sees every field the user owns, including list order', () => {
    expect(sameBackendModel(model('m'), model('m', { display_name: 'M' }))).toBe(false);
    expect(sameBackendModel(model('m'), model('m', { context_window: 1 }))).toBe(false);
    expect(sameBackendModel(
      model('m', { reasoning_efforts: ['low', 'high'] }),
      model('m', { reasoning_efforts: ['high', 'low'] }),
    )).toBe(false);
  });
});

describe('backendCatalogIntent', () => {
  const baseline = [model('a'), model('b'), model('c')];

  it('records removals, upserts and the desired order as ids', () => {
    const intent = backendCatalogIntent(baseline, [model('c'), model('a', { display_name: 'A' }), model('d')]);

    expect([...intent.removed]).toEqual(['b']);
    expect(intent.upserts.map((entry) => entry.id)).toEqual(['a', 'd']);
    expect(intent.order).toEqual(['c', 'a', 'd']);
  });

  it('treats a pure reorder as no upsert at all', () => {
    const intent = backendCatalogIntent(baseline, [model('c'), model('b'), model('a')]);

    expect(intent.upserts).toEqual([]);
    expect(intent.order).toEqual(['c', 'b', 'a']);
  });
});

describe('applyBackendCatalogIntent', () => {
  it('replays edits onto a newer catalog and keeps a concurrent addition visible', () => {
    const intent = backendCatalogIntent([model('a'), model('b')], [model('b'), model('a', { display_name: 'A' })]);
    const rebased = applyBackendCatalogIntent([model('a'), model('b'), model('fresh')], intent);

    expect(rebased.map((entry) => entry.id)).toEqual(['b', 'a', 'fresh']);
    expect(rebased[1].display_name).toBe('A');
  });

  it('never removes or edits a locked row', () => {
    const current = [model('default', { locked: true, routeable: false }), model('a')];
    const intent = backendCatalogIntent(current, [model('default', { display_name: 'renamed' })]);
    const rebased = applyBackendCatalogIntent(current, intent);

    expect(rebased.map((entry) => entry.id)).toEqual(['default']);
    expect(rebased[0].display_name).toBeNull();
    expect(rebased[0].locked).toBe(true);
  });

  it('keeps the server projections when an edited row lands on a newer catalog', () => {
    const intent = backendCatalogIntent([model('a')], [model('a', { display_name: 'A', routeable: true })]);
    const rebased = applyBackendCatalogIntent([model('a', { routeable: false })], intent);

    expect(rebased[0].display_name).toBe('A');
    expect(rebased[0].routeable).toBe(false);
  });

  it('drops an ordered id the server no longer has', () => {
    const intent = backendCatalogIntent([model('a'), model('b')], [model('b'), model('a')]);

    expect(applyBackendCatalogIntent([model('b')], intent).map((entry) => entry.id)).toEqual(['b']);
  });
});

describe('settleBackendCatalogRenames', () => {
  // The draft renamed a to x and widened it; b is untouched.
  const draft = [model('x', { context_window: 2000 }), model('b')];
  const renames = new Map([['x', 'a']]);
  const settle = (current: BackendModel[]) => settleBackendCatalogRenames(current, draft, renames);

  it('keeps a rename the newer list still allows', () => {
    const settled = settle([model('a'), model('b'), model('c')]);

    expect(settled.draft).toEqual(draft);
    expect([...settled.renames]).toEqual([['x', 'a']]);
  });

  it('takes the row back to its saved ID when another editor took the new one', () => {
    const theirs = model('x', { display_name: 'Theirs' });
    const current = [model('a'), model('b'), theirs];
    const settled = settle(current);

    // The row keeps its other edit under the old ID, and is no rename any more.
    expect(settled.draft).toEqual([model('a', { context_window: 2000 }), model('b')]);
    expect(settled.renames.size).toBe(0);
    // Replayed, the other editor's model is neither removed nor written over.
    const replayed = applyBackendCatalogIntent(current, backendCatalogIntent([model('a'), model('b')], settled.draft));
    expect(replayed).toEqual([model('a', { context_window: 2000 }), model('b'), theirs]);
  });

  it('takes the row back when its model was removed elsewhere, so no new model appears under the new ID', () => {
    const settled = settle([model('b')]);

    expect(settled.draft.map((row) => row.id)).toEqual(['a', 'b']);
    expect(settled.renames.size).toBe(0);
  });

  it('adopts the server\'s row when the rename is already there', () => {
    const landed = model('x', { context_window: 2000 });
    const current = [landed, model('b')];
    const settled = settle(current);

    expect(settled.draft).toEqual(current);
    expect(settled.renames.size).toBe(0);
    expect(applyBackendCatalogIntent(current, backendCatalogIntent([model('a'), model('b')], settled.draft))).toEqual(current);
  });

  it('leaves a draft with no rename as it is', () => {
    const settled = settleBackendCatalogRenames([model('b')], draft, new Map());

    expect(settled.draft).toEqual(draft);
  });
});

describe('backendCatalogIntentApplied', () => {
  const intent = backendCatalogIntent([model('a'), model('b')], [model('b'), model('a', { display_name: 'A' })]);

  it('accepts a server catalog that already carries the removals and upserts', () => {
    expect(backendCatalogIntentApplied([model('b'), model('a', { display_name: 'A', locked: true })], intent)).toBe(true);
  });

  it('rejects a catalog that kept a removed row or lost an upsert', () => {
    const removal = backendCatalogIntent([model('a'), model('b')], [model('a')]);

    expect(backendCatalogIntentApplied([model('a'), model('b')], removal)).toBe(false);
    expect(backendCatalogIntentApplied([model('b'), model('a')], intent)).toBe(false);
  });

  it('rejects the old order after an inconclusive reorder-only save', () => {
    const reorder = backendCatalogIntent(
      [model('a'), model('b')],
      [model('b'), model('a')],
    );

    expect(backendCatalogIntentApplied([model('a'), model('b')], reorder)).toBe(false);
    expect(backendCatalogIntentApplied([model('b'), model('a')], reorder)).toBe(true);
  });
});

describe('readBackendCatalogBaseline', () => {
  it('reports the catalog and the agent it came from', async () => {
    const catalogued = { ...agent, catalog_models: [model('a')] };
    const api = { getAgentSources: vi.fn().mockResolvedValue(catalogued) };

    await expect(readBackendCatalogBaseline(api, 'claude')).resolves.toEqual({
      agent: catalogued,
      models: [model('a')],
    });
  });

  it('refuses a read that answered for another backend', async () => {
    // The one thing a baseline cannot survive: describing someone else's list.
    await expect(readBackendCatalogBaseline({ getAgentSources: vi.fn().mockResolvedValue(agent) }, 'codex'))
      .rejects.toThrow('Backend model catalog is unavailable');
  });

  it('refuses a direct-mode catalog that the runtime will not project', async () => {
    const direct = { ...agent, mode: 'direct' as const, routes: null, catalog_models: [model('a')] };

    await expect(readBackendCatalogBaseline({ getAgentSources: vi.fn().mockResolvedValue(direct) }, 'claude'))
      .rejects.toThrow('Backend model catalog is unavailable');
  });
});

describe('pickerGroups', () => {
  const offered = (id: string, overrides: Partial<ModelCandidate> = {}): ModelCandidate => ({
    id,
    display_name: null,
    reasoning_efforts: [],
    suppliers: [],
    origin: 'provider',
    ...overrides,
  });

  const read = (groups: Partial<BackendModelCandidates> = {}): BackendModelCandidates => ({
    builtin: groups.builtin ?? [],
    providers: groups.providers ?? [],
    in_list: groups.in_list ?? [],
  });

  it('files every id exactly once, whatever the response repeats', () => {
    // The property the picker's own copy depends on: a count beside a group
    // header, and an id under one of them. Neither survives a response whose
    // groups overlap, and only the client can hold the line — the read is three
    // lists, not a map.
    const groups = pickerGroups(read({
      builtin: [offered('shared'), offered('shared'), offered('gpt-6')],
      providers: [offered('shared'), offered('glm-5.2')],
      in_list: [
        offered('shared', { group_if_removed: 'providers' }),
        offered('kimi-k3'),
        offered('gpt-6', { group_if_removed: 'builtin' }),
      ],
    }), new Set(['kimi-k3']));

    const filed = [...groups.builtin, ...groups.providers, ...groups.listed].map((entry) => entry.id);
    expect(filed).toHaveLength(new Set(filed).size);
    expect(new Set(filed)).toEqual(new Set(['shared', 'gpt-6', 'glm-5.2', 'kimi-k3']));
  });

  it('takes membership from the draft rather than from the saved list', () => {
    // The read projects the SAVED menu; the list behind the dialog is a draft.
    // Reading `in_list` literally would call a row the user just removed
    // 「already in the list」 and offer a row they just added as if it were new.
    const response = read({
      builtin: [offered('gpt-6')],
      providers: [offered('glm-5.2')],
      in_list: [offered('kimi-k3', { group_if_removed: 'builtin' })],
    });

    const groups = pickerGroups(response, new Set(['glm-5.2']));

    // Added in the draft, so it is listed even though the server has not seen it.
    expect(groups.listed.map((entry) => entry.id)).toEqual(['glm-5.2']);
    // Removed in the draft, so it returns to the group that will serve it once
    // that removal saves.
    expect(groups.builtin.map((entry) => entry.id)).toEqual(['kimi-k3', 'gpt-6']);
    expect(groups.providers).toEqual([]);
  });

  it('files a draft-removed row by what supplies it now, never by the path that created it', () => {
    // Why `group_if_removed` exists at all (C4): `origin` records the creation
    // path and nothing else (C2), so a row added through a provider whose Source
    // was deleted months ago still reads `provider`. Filing by that would offer
    // it under 「From your providers」 and name a supplier that no longer exists.
    // So the group is a function of the server's own answer alone — and a row
    // that answer places nowhere is absent from the picker, with `Add custom
    // model…` as its way back, which costs the user far less than a row filed
    // under a supplier nothing can serve.
    const ORIGINS: ModelCandidate['origin'][] = ['builtin', 'models_dev', 'manual', 'provider'];
    const SUPPLIED: ModelCandidateSupplier[] = [{ source_id: 'src', source_name: 'Src', model_id: 'upstream' }];

    /** One row per shape the read can answer `group_if_removed` in, absence
     *  included, each paired with the group it must reach. Seeded over the
     *  field's closed domain rather than listed as cases: a value the server
     *  gains is one row here, and every origin below then covers it. Every row
     *  pairs the answer with a `suppliers` that would disagree with it, so a
     *  result can only have come from the answer itself — and the last two say
     *  an absent answer reads exactly as `null`, whatever else the row carries,
     *  because there is nothing else the client is entitled to read it from. */
    const FACTS: {
      what: string;
      supply: Partial<ModelCandidate>;
      group: 'builtin' | 'providers' | null;
    }[] = [
      { what: 'the server names the built-in snapshot', supply: { group_if_removed: 'builtin', suppliers: SUPPLIED }, group: 'builtin' },
      { what: 'the server names the providers', supply: { group_if_removed: 'providers', suppliers: [] }, group: 'providers' },
      { what: 'the server names nowhere', supply: { group_if_removed: null, suppliers: SUPPLIED }, group: null },
      { what: 'no answer, and a provider supplies it', supply: { suppliers: SUPPLIED }, group: null },
      { what: 'no answer, and nothing supplies it', supply: { suppliers: [] }, group: null },
    ];

    /** The one group a candidate reaches, and proof there is only one. */
    const groupOf = (candidate: ModelCandidate): 'builtin' | 'providers' | 'listed' | null => {
      const groups = pickerGroups(read({ in_list: [candidate] }), new Set());
      const reached = (['builtin', 'providers', 'listed'] as const).filter((name) => groups[name].length > 0);
      expect(reached.length).toBeLessThan(2);
      return reached[0] ?? null;
    };

    for (const fact of FACTS) {
      const reached = ORIGINS.map((origin) => groupOf(offered('kimi-k3', { ...fact.supply, origin })));
      // One group for one answer, whatever origin arrived with it…
      expect(new Set(reached).size, fact.what).toBe(1);
      // …and it is the group that answer names.
      expect(reached[0], fact.what).toBe(fact.group);
    }
  });
});

describe('offeredCandidates', () => {
  const candidate = (id: string, overrides: Partial<ModelCandidate> = {}): ModelCandidate => ({
    id,
    display_name: null,
    reasoning_efforts: [],
    suppliers: [],
    origin: 'provider',
    ...overrides,
  });

  const read = (groups: Partial<BackendModelCandidates> = {}): BackendModelCandidates => ({
    builtin: groups.builtin ?? [],
    providers: groups.providers ?? [],
    in_list: groups.in_list ?? [],
  });

  const supplier: ModelCandidateSupplier = { source_id: 'src_a', source_name: 'Primary relay', model_id: 'up' };

  it('offers every pickable id, whatever its suppliers say', () => {
    // The property: being offered and having suppliers are two different facts,
    // and only the first one this answers. A candidate the server serves with
    // nothing behind it yet is a row the user may add — its route starts empty —
    // so a supplier list can never be the reason an id is missing from here.
    const rows = [
      candidate('supplied', { suppliers: [supplier] }),
      candidate('unsupplied'),
      candidate('many', { suppliers: [supplier, { ...supplier, source_id: 'src_b' }] }),
    ];

    for (const group of ['builtin', 'providers'] as const) {
      const offered = offeredCandidates(read({ [group]: rows }));
      expect([...offered.keys()], group).toEqual(rows.map((row) => row.id));
      expect([...offered.values()], group).toEqual(rows);
    }
  });

  it('answers for the ids the picker would offer, and files each of them once', () => {
    // One answer, not two: the withdrawal decision here and the rows the picker
    // puts in front of the user are the same question, so 「offered」 is the
    // pickable groups in group order with the same first-wins dedupe — a
    // response that repeats an id across them cannot make it two offers.
    const arrival = read({
      builtin: [candidate('shared'), candidate('shared', { display_name: 'again' }), candidate('gpt-6')],
      providers: [candidate('shared'), candidate('glm-5.2')],
    });
    const groups = pickerGroups(arrival, new Set());

    expect([...offeredCandidates(arrival).keys()])
      .toEqual([...groups.builtin, ...groups.providers].map((entry) => entry.id));
  });

  it('never offers an id the saved menu already holds', () => {
    // `in_list` is not an offer, whatever it carries: it reports what the saved
    // menu holds, and a row already in the list is not one this dialog can offer
    // to add. `group_if_removed` says where such a row would RE-enter if it were
    // removed, which is a question about a removal nobody has made.
    const arrival = read({
      in_list: [candidate('kimi-k3', { group_if_removed: 'providers' }), candidate('gpt-6')],
      providers: [candidate('glm-5.2')],
    });

    expect([...offeredCandidates(arrival).keys()]).toEqual(['glm-5.2']);
  });

  it('drops an id the response left blank', () => {
    expect([...offeredCandidates(read({ providers: [candidate(''), candidate('glm-5.2')] })).keys()])
      .toEqual(['glm-5.2']);
  });
});

describe('hintedCandidates and fresh picker group', () => {
  const row = (id: string): ModelCandidate => ({
    id,
    display_name: id.toUpperCase(),
    reasoning_efforts: ['high'],
    suppliers: [{ source_id: 'src_a', source_name: 'Claude API', model_id: id }],
    origin: 'provider',
  });
  const read = (groups: Partial<BackendModelCandidates> = {}): BackendModelCandidates => ({
    builtin: groups.builtin ?? [],
    providers: groups.providers ?? [],
    in_list: groups.in_list ?? [],
    ...(groups.new_model_ids !== undefined ? { new_model_ids: groups.new_model_ids } : {}),
  });

  it('joins new_model_ids strictly against providers in order and drops unjoined ids', () => {
    const a = row('claude-opus-5-5');
    const b = row('gpt-6.1-terra');
    const joined = hintedCandidates(read({
      providers: [b, a],
      new_model_ids: ['claude-opus-5-5', 'missing-row', 'claude-opus-5-5', 'gpt-6.1-terra'],
    }));

    expect(joined).toEqual([a, b]);
  });

  it('files new_model_ids into fresh first and does not repeat them under providers', () => {
    const a = row('claude-opus-5-5');
    const b = row('gpt-6.1-terra');
    const c = row('gpt-5.5');
    const groups = pickerGroups(
      read({ providers: [a, b, c], new_model_ids: ['claude-opus-5-5', 'gpt-6.1-terra'] }),
      new Set(['gpt-6.1-terra']),
    );

    expect(groups.fresh.map((entry) => entry.id)).toEqual(['claude-opus-5-5']);
    expect(groups.providers.map((entry) => entry.id)).toEqual(['gpt-5.5']);
    expect(groups.listed.map((entry) => entry.id)).toEqual(['gpt-6.1-terra']);
  });
});

