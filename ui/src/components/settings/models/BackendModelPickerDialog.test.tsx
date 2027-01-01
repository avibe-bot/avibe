// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { pressOutside } from '@/lib/testing/pressOutside';
import type { ChosenCandidate } from './backendCatalog';
import { BackendModelPickerDialog } from './BackendModelPickerDialog';
import { modelsApi } from './modelsApi';
import type { BackendModelCandidates, ModelCandidate, ModelsDevMatch } from './types';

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
  ...(groups.new_model_ids !== undefined ? { new_model_ids: groups.new_model_ids } : {}),
});

const answers = (groups: Partial<BackendModelCandidates> = {}) =>
  vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue(read(groups));

const renderPicker = (overrides: Partial<React.ComponentProps<typeof BackendModelPickerDialog>> = {}) => {
  // A search also asks the model catalog; a test that does not answer it hears nothing.
  if (!vi.isMockFunction(modelsApi.searchModelsDev)) vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
  const onCancel = vi.fn();
  const onAdd = vi.fn();
  const onCustom = vi.fn();
  render(
    <I18nextProvider i18n={i18n}>
      <BackendModelPickerDialog
        open
        backend="claude"
        listedIds={new Set()}
        onCancel={onCancel}
        onAdd={onAdd}
        onCustom={onCustom}
        {...overrides}
      />
    </I18nextProvider>,
  );
  return { onCancel, onAdd, onCustom };
};

const group = (name: string) => within(screen.getByRole('group', { name }));
const BUILT_IN = 'Claude Code built-in';
const PROVIDERS = 'From your providers';
const LISTED = 'Already in the list';
const search = () => screen.getByLabelText('Search models or providers');
// The confirmation, whether it is counting picks or naming the action it would
// perform. `Add custom model…` is a different offer and must not answer to this.
const confirm = () => screen.getByRole('button', { name: /^Add (models|\d+ models?)$/ }) as HTMLButtonElement;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('BackendModelPickerDialog', () => {
  it('stays open on a click outside, keeping the search and the ticked rows', async () => {
    const user = userEvent.setup();
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue(
      read({ builtin: [candidate('gpt-6', { origin: 'builtin' }), candidate('gpt-6-mini', { origin: 'builtin' })] }),
    );
    vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
    const { onCancel } = renderPicker();
    await user.click(await screen.findByRole('checkbox', { name: 'gpt-6' }));
    await user.type(search(), 'gpt');

    await pressOutside();

    expect(onCancel).not.toHaveBeenCalled();
    expect((search() as HTMLInputElement).value).toBe('gpt');
    expect(screen.getByRole('checkbox', { name: 'gpt-6' }).getAttribute('aria-checked')).toBe('true');
  });

  it('keeps the visible dialog unready until the candidate read completes', async () => {
    const user = userEvent.setup();
    let finishRead!: (value: BackendModelCandidates) => void;
    const pendingRead = new Promise<BackendModelCandidates>((resolve) => { finishRead = resolve; });
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockReturnValue(pendingRead);
    const { onAdd } = renderPicker();

    expect(screen.getByRole('heading', { name: 'Add Claude Code models' })).toBeTruthy();
    expect(confirm().textContent).toBe('Add models');
    expect(confirm().disabled).toBe(true);
    expect((search() as HTMLInputElement).disabled).toBe(true);
    expect(screen.queryByRole('group')).toBeNull();
    expect(screen.queryByText('Neither your providers nor the model catalog has this model.')).toBeNull();
    await user.type(search(), 'ignored while loading');
    expect((search() as HTMLInputElement).value).toBe('');

    await act(async () => {
      finishRead(read({ builtin: [candidate('gpt-6', { origin: 'builtin' })] }));
    });

    expect(group(BUILT_IN).getByRole('checkbox', { name: 'gpt-6' })).toBeTruthy();
    expect((search() as HTMLInputElement).disabled).toBe(false);
    expect(confirm().textContent).toBe('Add models');
    expect(confirm().disabled).toBe(true);
    expect(onAdd).not.toHaveBeenCalled();
  });

  it('shows each group as the server served it, and every row as what it can say', async () => {
    answers({
      builtin: [candidate('gpt-6', { origin: 'builtin' }), candidate('gpt-6-mini', { origin: 'builtin' })],
      providers: [candidate('glm-5.2', {
        display_name: 'GLM 5.2',
        suppliers: [
          { source_id: 'src_a', source_name: 'Primary relay', model_id: 'glm-5.2-air' },
          { source_id: 'src_b', source_name: 'Backup relay', model_id: 'glm-5.2' },
        ],
      })],
    });
    renderPicker();

    expect(await screen.findByRole('heading', { name: 'Add Claude Code models' })).toBeTruthy();
    await screen.findByRole('group', { name: BUILT_IN });
    // A built-in row has nothing but an id, so the id is its label rather than a
    // sub-line under an empty one.
    expect(group(BUILT_IN).getAllByRole('checkbox').map((row) => row.textContent))
      .toEqual(['gpt-6', 'gpt-6-mini']);
    expect(group(BUILT_IN).getByText('2')).toBeTruthy();
    // Two providers list the model, so it sits under each of them, in the order
    // the server named them; the fold's heading says who serves it, so the row
    // itself only names the model.
    expect(group(PROVIDERS).getAllByRole('group').map((fold) => fold.getAttribute('aria-label')))
      .toEqual(['Primary relay', 'Backup relay']);
    for (const provider of ['Primary relay', 'Backup relay']) {
      expect(group(provider).getByRole('checkbox').textContent).toBe('GLM 5.2glm-5.2');
    }
    expect(screen.queryByRole('group', { name: LISTED })).toBeNull();
  });

  const supplier = (id: string, name: string, model: string) => ({ source_id: id, source_name: name, model_id: model });
  const fold = (name: string) => screen.getByRole('button', { name: new RegExp(`^${name}`) });

  it('keeps one provider as a plain list, each row naming who serves it', async () => {
    answers({ providers: [candidate('glm-5.2', { display_name: 'GLM 5.2', suppliers: [supplier('src_a', 'Primary relay', 'glm-5.2-air')] })] });
    renderPicker();
    await screen.findByRole('group', { name: PROVIDERS });
    expect(group(PROVIDERS).queryByRole('group')).toBeNull();
    expect(group(PROVIDERS).getByRole('checkbox').textContent).toBe('GLM 5.2glm-5.2Primary relay');
  });

  it('ticks a model once however many providers list it, and counts it under each', async () => {
    const user = userEvent.setup();
    answers({
      providers: [
        candidate('glm-5.2', { suppliers: [supplier('src_a', 'Primary relay', 'glm-5.2'), supplier('src_b', 'Backup relay', 'glm-5.2')] }),
        candidate('glm-5.2-air', { suppliers: [supplier('src_b', 'Backup relay', 'glm-5.2-air')] }),
        // No provider is named for this one: it keeps its place in the list, after the folds.
        candidate('glm-orphan'),
      ],
    });
    const { onAdd } = renderPicker();
    await screen.findByRole('group', { name: 'Primary relay' });
    expect(group(PROVIDERS).getByRole('checkbox', { name: 'glm-orphan' })).toBeTruthy();
    await user.click(group('Backup relay').getByRole('checkbox', { name: 'glm-5.2' }));
    expect(group('Primary relay').getByRole('checkbox', { name: 'glm-5.2' }).getAttribute('aria-checked')).toBe('true');
    expect(fold('Primary relay').textContent).toContain('1 selected');
    expect(fold('Backup relay').textContent).toContain('1 selected');
    await user.click(confirm());
    expect(onAdd.mock.calls[0][0].map((pick: ChosenCandidate) => pick.candidate.id)).toEqual(['glm-5.2']);
  });

  it('folds a long inventory to one line per provider, and a search reaches inside the folds', async () => {
    const user = userEvent.setup();
    const many = (prefix: string, count: number, source: ReturnType<typeof supplier>) =>
      Array.from({ length: count }, (_, index) => candidate(`${prefix}-${index + 1}`, { suppliers: [{ ...source, model_id: `${prefix}-${index + 1}` }] }));
    answers({ providers: [...many('alpha', 7, supplier('src_a', 'Primary relay', '')), ...many('beta', 7, supplier('src_b', 'Backup relay', ''))] });
    renderPicker();
    await screen.findByRole('group', { name: 'Primary relay' });
    // Fourteen models: every provider starts folded, with its count on the line.
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
    expect(fold('Primary relay').getAttribute('aria-expanded')).toBe('false');
    expect(fold('Primary relay').textContent).toContain('7');
    await user.click(fold('Backup relay'));
    expect(group('Backup relay').getAllByRole('checkbox')).toHaveLength(7);
    // A search opens the provider that has the answer and leaves out the one that has none.
    await user.type(search(), 'alpha-3');
    expect(screen.getAllByRole('checkbox').map((row) => row.textContent)).toEqual(['alpha-3']);
    expect(screen.queryByRole('group', { name: 'Backup relay' })).toBeNull();
    expect(fold('Primary relay').getAttribute('aria-expanded')).toBe('true');
  });

  it('opens, on a re-ask, every fold that holds a pick to look at again', async () => {
    const relay = supplier('src_a', 'Primary relay', '');
    const ids = [...Array.from({ length: 16 }, (_, index) => `nova-${index + 1}`), ...Array.from({ length: 16 }, (_, index) => `labs/nova-${index + 1}`)];
    answers({
      providers: [
        ...ids.map((id) => candidate(id, { suppliers: [{ ...relay, model_id: id }] })),
        candidate('glm-5.2', { suppliers: [supplier('src_b', 'Backup relay', 'glm-5.2')] }),
      ],
    });
    renderPicker({ seedPicked: new Set(['labs/nova-3']) });
    await screen.findByRole('group', { name: 'Primary relay' });
    // The suppliers of this pick moved, and the user is asked to confirm them: the
    // provider and the segment that hold it are open, the rest stay folded.
    expect(group('labs/').getByRole('checkbox', { name: 'labs/nova-3' }).getAttribute('aria-checked')).toBe('true');
    expect(fold('nova-').getAttribute('aria-expanded')).toBe('false');
    expect(fold('Backup relay').getAttribute('aria-expanded')).toBe('false');
  });

  it('shows no provider heading when a search leaves no provider model', async () => {
    const user = userEvent.setup();
    answers({
      builtin: [candidate('gpt-6', { origin: 'builtin' })],
      providers: [
        candidate('glm-5.2', { suppliers: [supplier('src_a', 'Primary relay', 'glm-5.2')] }),
        candidate('glm-5.2-air', { suppliers: [supplier('src_b', 'Backup relay', 'glm-5.2-air')] }),
      ],
    });
    renderPicker();
    await screen.findByRole('group', { name: PROVIDERS });
    await user.type(search(), 'gpt-6');
    expect(group(BUILT_IN).getAllByRole('checkbox')).toHaveLength(1);
    expect(screen.queryByRole('group', { name: PROVIDERS })).toBeNull();
  });

  it("folds one provider's long list again by how its model IDs begin, without guessing vendors", async () => {
    const user = userEvent.setup();
    const relay = supplier('src_a', 'Primary relay', '');
    const ids = [
      ...Array.from({ length: 16 }, (_, index) => `nova-${index + 1}`),
      ...Array.from({ length: 16 }, (_, index) => `labs/nova-${index + 1}`),
      'solo-1', 'router*',
    ];
    answers({
      providers: [
        ...ids.map((id) => candidate(id, { suppliers: [{ ...relay, model_id: id }] })),
        candidate('glm-5.2', { suppliers: [supplier('src_b', 'Backup relay', 'glm-5.2')] }),
      ],
    });
    renderPicker();
    await user.click(await screen.findByRole('button', { name: /^Primary relay/ }));
    // The text in front of a slash, else in front of the first hyphen; what is too
    // small for a fold of its own, or has neither, shares 「Other」.
    expect(group('Primary relay').getAllByRole('group').map((part) => part.getAttribute('aria-label')))
      .toEqual(['nova-', 'labs/', 'Other']);
    expect(group('Primary relay').queryAllByRole('checkbox')).toHaveLength(0);
    await user.click(fold('Other'));
    expect(group('Other').getAllByRole('checkbox').map((row) => row.textContent)).toEqual(['solo-1', 'router*']);
    // A provider with a short list has no second level.
    await user.click(fold('Backup relay'));
    expect(group('Backup relay').queryByRole('group')).toBeNull();
  });

  it('keeps a pick through the query that hid it, and adds in the order offered', async () => {
    const user = userEvent.setup();
    answers({
      builtin: [candidate('gpt-6', { origin: 'builtin' })],
      providers: [candidate('glm-5.2', { display_name: 'GLM 5.2' })],
    });
    const { onAdd } = renderPicker();

    // Picked in the reverse of the offered order, and through a search that
    // leaves only one of them on screen.
    await user.click(await screen.findByRole('checkbox', { name: /GLM 5\.2/ }));
    await user.type(search(), 'gpt');
    expect(screen.queryByRole('checkbox', { name: /GLM 5\.2/ })).toBeNull();
    await user.click(screen.getByRole('checkbox', { name: 'gpt-6' }));
    await user.clear(search());

    // A query narrows what is shown, never what is chosen: the pick the search
    // hid is still a pick, and the confirmation still counts it.
    expect(screen.getByRole('checkbox', { name: /GLM 5\.2/ }).getAttribute('aria-checked')).toBe('true');
    await user.click(screen.getByRole('button', { name: 'Add 2 models' }));

    expect(onAdd).toHaveBeenCalledTimes(1);
    // Group order, not click order: additions land where the picker offered
    // them, so the list the user gets back reads the way the one they picked from
    // did.
    const chosen: ChosenCandidate[] = onAdd.mock.calls[0][0];
    expect(chosen.map((entry) => entry.candidate.id)).toEqual(['gpt-6', 'glm-5.2']);
    // The property behind every one of them, whatever was picked and in whatever
    // order: what a pick promises is the projection of the suppliers its own row
    // displayed. Not a fixture of expected pairs — derived from the candidate the
    // object carries, so the two can never describe different models.
    for (const entry of chosen) {
      expect(entry.expected_suppliers).toEqual(
        entry.candidate.suppliers.map(({ source_id, model_id }) => ({ source_id, model_id })),
      );
    }
  });

  it('refuses to confirm nothing, and names what it would do instead', async () => {
    const user = userEvent.setup();
    answers({ builtin: [candidate('gpt-6', { origin: 'builtin' })] });
    const { onAdd } = renderPicker();

    await screen.findByRole('checkbox', { name: 'gpt-6' });
    expect(confirm().textContent).toBe('Add models');
    expect(confirm().disabled).toBe(true);

    await user.click(screen.getByRole('checkbox', { name: 'gpt-6' }));
    expect(confirm().textContent).toBe('Add 1 model');
    expect(confirm().disabled).toBe(false);

    // A pick is a toggle, so the way back out is the way in.
    await user.click(screen.getByRole('checkbox', { name: 'gpt-6' }));
    expect(confirm().textContent).toBe('Add models');
    expect(confirm().disabled).toBe(true);
    expect(onAdd).not.toHaveBeenCalled();
  });

  it('finds an already-added model by its supplier and shows it as already added', async () => {
    const user = userEvent.setup();
    // Searching is how a long list is used, so a search that finds nothing has to
    // distinguish 「no such model」 from 「you already have it」 — otherwise the
    // answer is 「add a custom model」 for a model that is already in the list.
    answers({
      builtin: [candidate('gpt-6', { origin: 'builtin' })],
      in_list: [candidate('glm-5.2', {
        display_name: 'GLM 5.2',
        suppliers: [{ source_id: 'src_a', source_name: 'Primary relay', model_id: 'glm-5.2-air' }],
      })],
    });
    const { onAdd } = renderPicker({ listedIds: new Set(['glm-5.2']) });

    // With no query the list shows only what can be added.
    expect(await screen.findByRole('checkbox', { name: 'gpt-6' })).toBeTruthy();
    expect(screen.queryByRole('group', { name: LISTED })).toBeNull();

    await user.type(search(), 'primary');
    const row = group(LISTED).getByRole('checkbox') as HTMLButtonElement;
    // Its chips are what the query matched, so they stay on screen.
    expect(row.textContent).toBe('GLM 5.2glm-5.2Primary relay');
    // Checked because it is in the list, disabled because that is not an offer.
    expect(row.getAttribute('aria-checked')).toBe('true');
    expect(row.disabled).toBe(true);
    await user.click(row);
    expect(screen.getByRole('button', { name: 'Add models' }).hasAttribute('disabled')).toBe(true);

    // And the search did not dead-end: there is no 「no model matches」 to answer
    // with a duplicate.
    expect(screen.queryByText('Neither your providers nor the model catalog has this model.')).toBeNull();
    expect(onAdd).not.toHaveBeenCalled();
  });

  it.each(['Fable 5.2', 'fable-5-2', 'claude fable 5.2'])(
    'finds an unlabelled built-in by the name its ID spells: %s',
    async (query) => {
      const user = userEvent.setup();
      answers({
        builtin: [
          candidate('claude-fable-5-2', { origin: 'builtin' }),
          candidate('claude-fable-5-1', { origin: 'builtin' }),
        ],
      });
      renderPicker();

      await waitFor(() => expect((search() as HTMLInputElement).disabled).toBe(false));
      await user.type(search(), query);
      expect(group(BUILT_IN).getByRole('checkbox', { name: 'claude-fable-5-2' })).toBeTruthy();
      expect(screen.queryByRole('checkbox', { name: 'claude-fable-5-1' })).toBeNull();
    },
  );

  it('adds an unmatched query as a custom model at once, and offers nothing to add when there is no query', async () => {
    const user = userEvent.setup();
    answers({ builtin: [candidate('gpt-6', { origin: 'builtin' })] });
    const { onAdd, onCustom } = renderPicker();

    await waitFor(() => expect((search() as HTMLInputElement).disabled).toBe(false));
    await user.type(search(), '  gemini-4  ');
    expect(await screen.findByText('Neither your providers nor the model catalog has this model.')).toBeTruthy();
    // No form in between: the ID as typed, on the editor's defaults, is the whole add.
    await user.click(screen.getByRole('button', { name: /^Add "gemini-4" as a custom model/ }));
    expect(onCustom).not.toHaveBeenCalled();
    const [[picks]] = onAdd.mock.calls as [[ChosenCandidate[]]];
    // No supplier was shown, so the write promises none (as the editor's rows do).
    expect(picks.map((pick) => [pick.candidate.id, pick.row?.origin, pick.row?.supports_tools, pick.expected_suppliers]))
      .toEqual([['gemini-4', 'manual', true, undefined]]);

    await user.clear(search());
    expect(screen.queryByRole('button', { name: /as a custom model/ })).toBeNull();
    // The full editor is still the footer's.
    await user.click(screen.getByRole('button', { name: 'Add custom model…' }));
    expect(onCustom).toHaveBeenLastCalledWith('', []);
  });

  it('AUTH-SETUP-166 offers only supplied models when asked to (setup), with no catalog rows or typed ID', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      answers({
        builtin: [candidate('unsupplied-builtin', { origin: 'builtin' })],
        providers: [candidate('claude-fable-5', { suppliers: [{ source_id: 'src_a', source_name: 'Relay', model_id: 'claude-fable-5' }] })],
      });
      const lookup = vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
      renderPicker({ suppliedOnly: true, onCustom: undefined, choose: 'one' });

      expect(await screen.findByRole('radio', { name: /claude-fable-5/ })).toBeTruthy();
      expect(screen.queryByRole('radio', { name: /unsupplied-builtin/ })).toBeNull();
      await user.type(search(), 'not-listed-anywhere');
      expect(await screen.findByText(/None of your providers lists this model/)).toBeTruthy();
      // Past the catalog's debounce, so a lookup that was going to be asked would have been.
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      expect(screen.queryByRole('button', { name: /as a custom model/ })).toBeNull();
      expect(lookup).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('says no provider supplies a model yet when setup has nothing to offer, before any search', async () => {
    answers({ builtin: [candidate('unsupplied-builtin', { origin: 'builtin' })] });
    renderPicker({ suppliedOnly: true, onCustom: undefined, choose: 'one' });
    expect(await screen.findByText('No provider supplies a model yet.')).toBeTruthy();
    expect(screen.queryByText(/None of your providers lists this model/)).toBeNull();
  });

  it('offers a catalog model no provider lists as a pick described by the catalog', async () => {
    const user = userEvent.setup();
    const fable: ModelsDevMatch = {
      provider_id: 'anthropic', provider_name: 'Anthropic', model_id: 'claude-fable-5-2', models_dev_id: 'anthropic/claude-fable-5-2',
      display_name: 'Claude Fable 5.2', context_window: 400000, max_output_tokens: 64000, input_modalities: ['text', 'image'],
      output_modalities: ['text'], supports_tools: true, supports_reasoning: true, reasoning_efforts: ['low', 'high'],
      native_protocol: 'anthropic', first_party: true,
    };
    // The provider lists Fable 5; the catalog also answers with it, and it is offered once.
    answers({ providers: [candidate('claude-fable-5', { suppliers: [{ source_id: 'src_a', source_name: 'Relay', model_id: 'claude-fable-5' }] })] });
    const lookup = vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([fable, { ...fable, model_id: 'claude-fable-5', models_dev_id: 'anthropic/claude-fable-5', display_name: 'Claude Fable 5' }]);
    const { onAdd } = renderPicker();

    await waitFor(() => expect((search() as HTMLInputElement).disabled).toBe(false));
    await user.type(search(), 'Fable');
    const row = within(await screen.findByRole('group', { name: 'Model catalog' })).getByRole('checkbox', { name: /Claude Fable 5\.2/ });
    expect(row.textContent).toContain('Not listed by a provider');
    expect(screen.queryByRole('group', { name: 'Model catalog' })?.querySelectorAll('[role="checkbox"]')).toHaveLength(1);
    expect(lookup).toHaveBeenLastCalledWith('Fable', expect.anything());
    await user.click(row);
    // The pick outlives the search that showed it.
    await user.clear(search());
    await user.click(confirm());
    const [[picks]] = onAdd.mock.calls as [[ChosenCandidate[]]];
    expect(picks).toHaveLength(1);
    // No supplier was shown: the server's own matching decides, unasserted.
    expect(picks[0].expected_suppliers).toBeUndefined();
    expect(picks[0].row).toMatchObject({ id: 'claude-fable-5-2', origin: 'models_dev', models_dev_id: 'anthropic/claude-fable-5-2', context_window: 400000, reasoning_efforts: ['low', 'high'] });
  });

  it('offers a retry when the models it can add cannot be read', async () => {
    const user = userEvent.setup();
    const candidates = vi.spyOn(modelsApi, 'getAgentModelCandidates')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(read({ builtin: [candidate('gpt-6', { origin: 'builtin' })] }));
    renderPicker();

    expect(await screen.findByText('The models you can add could not be read.')).toBeTruthy();
    // Nothing to search while there is nothing read.
    expect((search() as HTMLInputElement).disabled).toBe(true);

    await user.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByRole('checkbox', { name: 'gpt-6' })).toBeTruthy();
    expect(candidates).toHaveBeenCalledTimes(2);
  });

  it('re-asks with a seeded pick, and counts only what the current read still offers', async () => {
    const user = userEvent.setup();
    // The re-ask after a stale-supplier refusal (C1): the same models come back
    // picked, with the suppliers the server matched this time. One of them is no
    // longer offered at all — and a label that counted it would add fewer models
    // than it named.
    answers({
      providers: [candidate('glm-5.2', {
        display_name: 'GLM 5.2',
        suppliers: [{ source_id: 'src_b', source_name: 'Backup relay', model_id: 'glm-5.2' }],
      })],
    });
    const { onAdd } = renderPicker({ seedPicked: new Set(['glm-5.2', 'withdrawn']) });

    const row = await screen.findByRole('checkbox', { name: /GLM 5\.2/ });
    expect(row.getAttribute('aria-checked')).toBe('true');
    expect(row.textContent).toContain('Backup relay');
    expect(screen.getByRole('button', { name: 'Add 1 model' })).toBeTruthy();

    await user.click(screen.getByRole('button', { name: 'Add 1 model' }));
    // One object per pick, carrying exactly the suppliers its row displayed —
    // the agreement and the id it is about cannot come apart. And the seeded id
    // this read no longer offers is not in it at all: a withdrawn candidate is
    // dropped from the selection, never re-sent under an expectation nobody
    // could see (C1).
    expect(onAdd.mock.calls[0][0]).toEqual([{
      candidate: expect.objectContaining({ id: 'glm-5.2' }),
      expected_suppliers: [{ source_id: 'src_b', model_id: 'glm-5.2' }],
    }]);
  });

  it('cancels without choosing anything', async () => {
    const user = userEvent.setup();
    answers({ builtin: [candidate('gpt-6', { origin: 'builtin' })] });
    const { onCancel, onAdd } = renderPicker();

    await user.click(await screen.findByRole('checkbox', { name: 'gpt-6' }));
    // Every way out is the same way out, and each one is still addressable on
    // its own: the corner control is named for what it is rather than borrowing
    // the footer's word, so neither name reaches both. `getByRole` is singular
    // and enforces that — sharing 「Cancel」 made each of these throw.
    const exits = [
      screen.getByRole('button', { name: 'Close' }),
      screen.getByRole('button', { name: 'Cancel' }),
    ];
    expect(new Set(exits).size).toBe(exits.length);
    for (const exit of exits) await user.click(exit);

    // And neither one takes the picks with it.
    expect(onCancel).toHaveBeenCalledTimes(exits.length);
    expect(onAdd).not.toHaveBeenCalled();
  });

  it('lists Vibey new_model_ids first under New models with supplier chips and omits them from provider folds', async () => {
    const user = userEvent.setup();
    answers({
      providers: [
        candidate('claude-opus-5-5', {
          display_name: 'Claude Opus 5.5',
          suppliers: [supplier('src_claude', 'Claude API', 'claude-opus-5-5')],
        }),
        candidate('gpt-6.1-terra', {
          display_name: 'GPT-6.1 Terra',
          suppliers: [supplier('src_gpt', 'ChatGPT Pro', 'gpt-6.1-terra')],
        }),
        candidate('gpt-5.5', {
          display_name: 'GPT-5.5',
          suppliers: [supplier('src_gpt', 'ChatGPT Pro', 'gpt-5.5')],
        }),
        candidate('claude-sonnet-5', {
          display_name: 'Claude Sonnet 5',
          suppliers: [supplier('src_claude', 'Claude API', 'claude-sonnet-5')],
        }),
      ],
      new_model_ids: ['claude-opus-5-5', 'gpt-6.1-terra', 'ghost-model'],
    });
    const { onAdd } = renderPicker({ backend: 'vibey' });

    const newGroup = await screen.findByRole('group', { name: 'New models' });
    expect(newGroup.hasAttribute('data-new-models')).toBe(true);
    expect(within(newGroup).getAllByRole('checkbox').map((row) => row.textContent)).toEqual([
      'Claude Opus 5.5claude-opus-5-5Claude API',
      'GPT-6.1 Terragpt-6.1-terraChatGPT Pro',
    ]);
    // Provider folds hold only the remaining models — no duplicate offers.
    expect(group('ChatGPT Pro').getAllByRole('checkbox').map((row) => row.textContent)).toEqual(['GPT-5.5gpt-5.5']);
    expect(group('Claude API').getAllByRole('checkbox').map((row) => row.textContent)).toEqual(['Claude Sonnet 5claude-sonnet-5']);

    // Picking from New models carries the displayed expected_suppliers into onAdd.
    await user.click(within(newGroup).getByRole('checkbox', { name: /Claude Opus 5\.5/ }));
    await user.click(screen.getByRole('button', { name: 'Add 1 model' }));
    expect(onAdd).toHaveBeenCalledWith([{
      candidate: expect.objectContaining({ id: 'claude-opus-5-5' }),
      expected_suppliers: [{ source_id: 'src_claude', model_id: 'claude-opus-5-5' }],
    }]);
  });

  it('renders declared family_efforts separately, deduplicates supplier pills by source_id while keeping full expected_suppliers, and never groups tiered or Sonar rows', async () => {
    const user = userEvent.setup();
    const memberHops = [
      supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-high'),
      supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-xhigh'),
      supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-low'),
      supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-medium'),
    ];
    answers({
      providers: [
        candidate('gemini-4-hydrogen', {
          display_name: 'Gemini 4 Hydrogen',
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          family_efforts: ['low', 'medium', 'high', 'xhigh'],
          suppliers: memberHops,
        }),
        candidate('gemini-4-carbon', {
          display_name: null,
          reasoning_efforts: ['low', 'medium', 'high'],
          family_efforts: ['low', 'medium', 'high'],
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-carbon-high')],
        }),
        candidate('gemini-4-hydrogen-tiered-high', {
          display_name: 'Gemini 4 Hydrogen',
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-tiered-high')],
        }),
        candidate('gemini-4-hydrogen-tiered-xhigh', {
          display_name: 'Gemini 4 Hydrogen',
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-tiered-xhigh')],
        }),
        candidate('gemini-4-hydrogen-sonar', {
          display_name: null,
          reasoning_efforts: [],
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-sonar')],
        }),
      ],
      in_list: [
        candidate('gemini-4-hydrogen-high', {
          display_name: 'Gemini 4 Hydrogen',
          origin: 'manual',
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-high')],
        }),
      ],
    });
    const { onAdd } = renderPicker({ backend: 'vibey', listedIds: new Set(['gemini-4-hydrogen-high']) });

    const rows = await within(await screen.findByRole('group', { name: PROVIDERS })).findAllByRole('checkbox');
    expect(rows).toHaveLength(5);

    // Declared family row: plain declared ID beneath display_name, four effort chips from family_efforts,
    // and only one displayed Gemini supplier pill despite four member hops.
    const familyRow = rows[0];
    expect(within(familyRow).getByText('Gemini 4 Hydrogen')).toBeTruthy();
    expect(within(familyRow).getByText('gemini-4-hydrogen')).toBeTruthy();
    expect([...familyRow.querySelectorAll('.model-hub-effort-chip')].map((chip) => chip.textContent))
      .toEqual(['Low', 'Medium', 'High', 'Extra High']);
    expect([...familyRow.querySelectorAll('.model-hub-picker-chips .model-hub-pill')].map((chip) => chip.textContent))
      .toEqual(['Gemini']);

    // Declared family without display_name falls back to literal ID (no title casing) plus effort chips.
    const namelessFamilyRow = rows[1];
    expect(within(namelessFamilyRow).getByText('gemini-4-carbon')).toBeTruthy();
    expect([...namelessFamilyRow.querySelectorAll('.model-hub-effort-chip')].map((chip) => chip.textContent))
      .toEqual(['Low', 'Medium', 'High']);

    // Tiered rows have catalog reasoning_efforts but no family_efforts: stay distinct with zero effort chips.
    for (const [index, id] of [[2, 'gemini-4-hydrogen-tiered-high'], [3, 'gemini-4-hydrogen-tiered-xhigh']] as const) {
      expect(within(rows[index]).getByText('Gemini 4 Hydrogen')).toBeTruthy();
      expect(within(rows[index]).getByText(id)).toBeTruthy();
      expect(rows[index].querySelectorAll('.model-hub-effort-chip')).toHaveLength(0);
    }

    // Nameless Sonar shows its exact ID as its name and no effort chips.
    expect(within(rows[4]).getByText('gemini-4-hydrogen-sonar')).toBeTruthy();
    expect(rows[4].querySelectorAll('.model-hub-effort-chip')).toHaveLength(0);

    // Confirming the declared family preserves every member hop in expected_suppliers verbatim.
    await user.click(familyRow);
    await user.click(screen.getByRole('button', { name: 'Add 1 model' }));
    expect(onAdd).toHaveBeenCalledWith([{
      candidate: expect.objectContaining({ id: 'gemini-4-hydrogen', family_efforts: ['low', 'medium', 'high', 'xhigh'] }),
      expected_suppliers: memberHops.map(({ source_id, model_id }) => ({ source_id, model_id })),
    }]);

    // Saved old rows remain searchable under Already in the list without client filtering.
    await user.type(search(), 'gemini-4-hydrogen-high');
    expect(group(LISTED).getByRole('checkbox', { name: /gemini-4-hydrogen-high/ })).toBeTruthy();
  });

  it('keeps undeclared Sources on the compact one-line picker row even when display_name is present, including alongside a declared Source', async () => {
    answers({
      providers: [
        candidate('gemini-4-hydrogen', {
          display_name: 'Gemini 4 Hydrogen',
          family_efforts: ['low', 'medium', 'high', 'xhigh'],
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-high')],
        }),
        candidate('gemini-4-hydrogen-tiered-high', {
          display_name: 'Gemini 4 Hydrogen',
          suppliers: [supplier('src_gemini', 'Gemini', 'gemini-4-hydrogen-tiered-high')],
        }),
        candidate('gpt-5.4', {
          display_name: 'GPT-5.4',
          suppliers: [supplier('src_openai', 'OpenAI API', 'gpt-5.4')],
        }),
      ],
    });
    renderPicker({ backend: 'vibey' });

    const geminiRows = await within(await screen.findByRole('group', { name: 'Gemini' })).findAllByRole('checkbox');
    const openaiRows = within(screen.getByRole('group', { name: 'OpenAI API' })).getAllByRole('checkbox');

    // Declared Source rows stack and keep untruncated IDs.
    for (const row of geminiRows) {
      expect(row.className).toContain('model-hub-picker-row--stacked');
      expect(row.querySelector('.model-hub-picker-line--declared')).not.toBeNull();
      expect(row.querySelector('.model-hub-picker-line--stacked')).not.toBeNull();
      expect(row.querySelector('.model-hub-picker-id')?.className).not.toContain('truncate');
    }

    // Undeclared Source named row stays on the compact one-line layout with truncated ID.
    expect(openaiRows).toHaveLength(1);
    expect(openaiRows[0].className).not.toContain('model-hub-picker-row--stacked');
    expect(openaiRows[0].querySelector('.model-hub-picker-line--declared')).toBeNull();
    expect(openaiRows[0].querySelector('.model-hub-picker-line--stacked')).toBeNull();
    expect(openaiRows[0].querySelector('.model-hub-picker-id')?.className).toContain('truncate');
  });
});
