/* @vitest-environment jsdom */

import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { useState } from 'react';

import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastContext } from '../../context/ToastContext';
import { modelsApi } from '../settings/models/modelsApi';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { NewAgentDialog } from './NewAgentDialog';

// The Add model dialog loads on demand (lib/useAddModelDialog); have its code here before a case opens it.
beforeAll(async () => { await import('../settings/models/AddModelsDialog'); });

const apiRef = vi.hoisted(() => ({
  current: null as {
    createVibeAgent: ReturnType<typeof vi.fn>;
    readModelHubAgentCatalogForModelPicker?: ReturnType<typeof vi.fn>;
  } | null,
}));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
// cmdk scrolls its highlighted row into view; jsdom implements no scrolling.
Element.prototype.scrollIntoView = vi.fn();

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  }),
}));

vi.mock('../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ApiContext')>()),
  useApi: () => apiRef.current,
}));

// What the catalog answers for this render: a Hub catalog states one entry per
// model, so a test can say "this model has no efforts" the way the server does.
type FakeModelCatalog = {
  models: string[];
  reasoningOptions?: Record<string, { value: string; label: string }[]>;
  effortMenus?: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }>;
};
let modelCatalog: FakeModelCatalog = { models: [] };
let modelCatalogReads = 0;
let deferReads = false;
let failReads = false;
const pendingReads: (() => void)[] = [];

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (
    _api: unknown,
    _backend: string,
    onLoaded: (payload: FakeModelCatalog) => void,
    onInitialError?: () => void,
  ) => {
    modelCatalogReads += 1;
    if (failReads) {
      onInitialError?.();
      return () => {};
    }
    const catalog = modelCatalog;
    if (deferReads) pendingReads.push(() => onLoaded(catalog));
    else onLoaded(catalog);
    return () => {};
  },
}));

const renderDialog = () => {
  const createVibeAgent = vi.fn().mockResolvedValue({ ok: true, agent: { id: 'agt-new' } });
  apiRef.current = { createVibeAgent };
  const view = render(
    <MemoryRouter>
      <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
    </MemoryRouter>,
  );
  // The parent closing and reopening the dialog, as the Agents page does.
  const setOpen = (open: boolean) => view.rerender(
    <MemoryRouter>
      <NewAgentDialog open={open} onClose={vi.fn()} onCreated={vi.fn()} />
    </MemoryRouter>,
  );
  return { createVibeAgent, setOpen };
};

const chooseModel = (value: string) => {
  fireEvent.click(screen.getByRole('combobox'));
  fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value } });
  fireEvent.click(screen.getByText(`Use "${value}"`));
};

const submit = () => fireEvent.click(screen.getByRole('button', { name: /agents\.create\.submit/ }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  apiRef.current = null;
  modelCatalog = { models: [] };
  modelCatalogReads = 0;
  deferReads = false;
  failReads = false;
  pendingReads.length = 0;
});

describe('NewAgentDialog', () => {
  it('uses Radix focus lifecycle for Escape and focus restoration', async () => {
    modelCatalog = { models: [] };
    apiRef.current = { createVibeAgent: vi.fn() };
    const Harness = () => {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>open-agent-dialog</button>
          <NewAgentDialog open={open} onClose={() => setOpen(false)} onCreated={vi.fn()} />
        </>
      );
    };

    render(<MemoryRouter><Harness /></MemoryRouter>);
    const trigger = screen.getByRole('button', { name: 'open-agent-dialog' });
    await userEvent.click(trigger);
    const dialog = await screen.findByRole('dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(trigger);
  });

  // The picker used a second label table, so its Claude label disagreed with
  // Settings and Model Hub. All backend choices share the catalog brands, and
  // they follow the shared display order, the built-in Vibey first.
  it('uses the catalog brand names and shared display order for every backend choice', () => {
    renderDialog();
    const labels = ['Vibey', 'Claude Code', 'Codex', 'OpenCode'];
    for (const label of labels) {
      expect(screen.getByRole('button', { name: new RegExp(label) }).textContent).toContain(label);
    }
    const order = screen.getAllByRole('button')
      .map((button) => labels.find((label) => button.textContent?.includes(label)))
      .filter(Boolean);
    expect(order).toEqual(labels);
    expect(screen.queryByText('Claude', { exact: true })).toBeNull();
  });

  it('creates a Vibey Agent through the existing backend and model pickers', async () => {
    modelCatalog = { models: ['vibey-model'], reasoningOptions: { 'vibey-model': [] } };
    const { createVibeAgent } = renderDialog();
    fireEvent.click(screen.getByRole('button', { name: /Vibey/ }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'local-helper' } });
    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.click(screen.getByRole('option', { name: 'vibey-model' }));
    submit();
    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      name: 'local-helper', backend: 'vibey', model: 'vibey-model', reasoning_effort: null,
    })));
  });

  it("adds a model in place, keeps the form, and uses the model it added", async () => {
    // The add dialog opens over this one; closing it would clear the Agent the
    // user was halfway through defining.
    modelCatalog = { models: ['opus'] };
    apiRef.current = {
      createVibeAgent: vi.fn(),
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue({ backend: 'claude', mode: 'hub' }),
    };
    const supply = { backend: 'claude', mode: 'hub', menu_kind: 'fixed', cli_present: true, catalog_models: [] };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({ builtin: [], providers: [], in_list: [] });
    vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
    // The list the add saves: the typed model reasons, at `high` only.
    const saved = { ...supply, catalog_models: [{
      id: 'my-finetune', display_name: null, origin: 'manual', models_dev_id: null, context_window: null, max_output_tokens: null,
      input_modalities: ['text'], output_modalities: ['text'], supports_tools: true, supports_reasoning: true,
      reasoning_efforts: ['high'], locked: false, routeable: true,
    }] };
    const write = vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue(saved as never);
    const onClose = vi.fn();
    const LocationProbe = () => {
      const location = useLocation();
      return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
    };
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <ToastContext.Provider value={{ showToast: vi.fn() }}>
          <MemoryRouter>
            <NewAgentDialog open onClose={onClose} onCreated={vi.fn()} />
            <LocationProbe />
          </MemoryRouter>
        </ToastContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });

    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('chat.picker.addModel'));

    const added = within(await screen.findByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ }));
    await waitFor(() => expect((added.getByLabelText('settings.models.gateway.picker.search') as HTMLInputElement).disabled).toBe(false));
    fireEvent.change(added.getByLabelText('settings.models.gateway.picker.search'), { target: { value: 'my-finetune' } });
    fireEvent.click(await added.findByRole('button', { name: /settings\.models\.gateway\.picker\.customFromQuery/ }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ })).toBeNull());
    expect(write).toHaveBeenCalledWith('claude', expect.objectContaining({ models: [expect.objectContaining({ id: 'my-finetune', origin: 'manual' })] }));
    expect(screen.getByTestId('location').textContent).toBe('/');
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByDisplayValue('router')).toBeTruthy();
    expect(screen.getByRole('combobox').textContent).toContain('my-finetune');
    // The effort menu is the saved row's, not the ladder from before the add.
    expect(screen.getByRole('button', { name: 'high' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'medium' })).toBeNull();
  });

  it('reads the model list again when Settings uncovers the open dialog', () => {
    // Closing and reopening would refresh it too, but only by clearing the form.
    apiRef.current = { createVibeAgent: vi.fn() };
    const dialog = (surfaceActive: boolean) => (
      <RouteSurfaceActiveContext.Provider value={surfaceActive}>
        <MemoryRouter>
          <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
        </MemoryRouter>
      </RouteSurfaceActiveContext.Provider>
    );
    const { rerender } = render(dialog(true));
    const reads = modelCatalogReads;

    rerender(dialog(false));
    rerender(dialog(true));

    expect(modelCatalogReads).toBe(reads + 1);
  });

  it('falls back to the backend ladder, not the efforts read before a Settings visit, when the read after it fails', () => {
    // The visit may have removed `max` from this model; a failed read cannot say
    // it did not, so the pre-visit efforts must not come back as choices.
    modelCatalog = { models: [], reasoningOptions: { 'only-max': [{ value: 'max', label: 'Max' }] } };
    apiRef.current = { createVibeAgent: vi.fn() };
    const dialog = (surfaceActive: boolean) => (
      <RouteSurfaceActiveContext.Provider value={surfaceActive}>
        <MemoryRouter>
          <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
        </MemoryRouter>
      </RouteSurfaceActiveContext.Provider>
    );
    const { rerender } = render(dialog(true));
    chooseModel('only-max');
    expect(screen.getByRole('button', { name: 'max', exact: true })).toBeTruthy();

    failReads = true;
    rerender(dialog(false));
    rerender(dialog(true));

    expect(screen.queryByRole('button', { name: 'max', exact: true })).toBeNull();
    expect(screen.getByRole('button', { name: 'medium', exact: true })).toBeTruthy();
  });

  it('offers no model read before a Settings visit while the read after it is in flight', () => {
    modelCatalog = { models: ['opus'] };
    apiRef.current = { createVibeAgent: vi.fn() };
    const dialog = (surfaceActive: boolean) => (
      <RouteSurfaceActiveContext.Provider value={surfaceActive}>
        <MemoryRouter>
          <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
        </MemoryRouter>
      </RouteSurfaceActiveContext.Provider>
    );
    const { rerender } = render(dialog(true));
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    const create = () => screen.getByRole('button', { name: /agents\.create\.submit/, hidden: true }) as HTMLButtonElement;
    const medium = () => screen.getByRole('button', { name: 'medium', exact: true, hidden: true }) as HTMLButtonElement;
    expect(create().disabled).toBe(false);
    deferReads = true;
    rerender(dialog(false));
    rerender(dialog(true));

    // The draft keeps its effort, but neither it nor Create can be chosen until
    // the new read can say whether the model still takes it.
    expect(screen.getByDisplayValue('router')).toBeTruthy();
    expect(medium().disabled).toBe(true);
    expect(create().disabled).toBe(true);
    fireEvent.click(screen.getByRole('combobox'));
    expect(screen.queryByText('opus')).toBeNull();
    act(() => pendingReads.shift()!());
    expect(screen.getByText('opus')).toBeTruthy();
    expect(medium().disabled).toBe(false);
    expect(create().disabled).toBe(false);
  });

  it("MH-EFFORT-MENU-004: creates only an effort Model Hub still offers at Create, not just when the dialog opened", async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { sonnet: [{ value: 'medium', label: 'medium' }, { value: 'high', label: 'high' }] },
      effortMenus: { sonnet: { omitted: [], not_on: {} } },
    };
    const { createVibeAgent } = renderDialog();
    // While the dialog stays open, a turn records that every hop refuses `high`.
    const row = (efforts: string[], omitted: string[]) => ({
      backend: 'claude', mode: 'hub',
      catalog_models: [{ id: 'sonnet', routeable: true, reasoning_efforts: efforts, effort_menu: { omitted, not_on: {} } }],
    });
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn().mockResolvedValue(row(['medium'], ['high']));

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('sonnet');
    fireEvent.click(screen.getByRole('button', { name: 'high', exact: true }));
    submit();

    await waitFor(() => expect(screen.getByText('agents.create.effortRefused:{"effort":"high"}')).toBeTruthy());
    expect(createVibeAgent).not.toHaveBeenCalled();
    // The menu now follows that answer, and the effort moved with it to one it
    // offers, so the Create that takes clicks again sends that one.
    expect(screen.queryByRole('button', { name: 'high', exact: true })).toBeNull();
    expect(screen.getByRole('button', { name: 'medium', exact: true }).className).toContain('bg-mint-soft');
    // The refused Create has settled when its button takes clicks again.
    const create = screen.getByRole('button', { name: /agents\.create\.submit/ }) as HTMLButtonElement;
    await waitFor(() => expect(create.disabled).toBe(false));
    submit();
    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      model: 'sonnet', reasoning_effort: 'medium',
    })));
  });

  it('maps a newly aliased effort to its offered representative at Create instead of flagging refusal', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: {
        'gemini-4-carbon': [
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'xhigh', label: 'xhigh' },
        ],
      },
      effortMenus: { 'gemini-4-carbon': { omitted: [], not_on: {} } },
    };
    const { createVibeAgent } = renderDialog();
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn().mockResolvedValue({
      backend: 'claude',
      mode: 'hub',
      catalog_models: [{
        id: 'gemini-4-carbon',
        routeable: true,
        reasoning_efforts: ['medium', 'high', 'xhigh'],
        effort_menu: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      }],
    });

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'carbon-agent' } });
    chooseModel('gemini-4-carbon');
    fireEvent.click(screen.getByRole('button', { name: 'xhigh', exact: true }));
    submit();

    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      model: 'gemini-4-carbon',
      reasoning_effort: 'high',
    })));
    expect(screen.queryByText(/agents\.create\.effortRefused/)).toBeNull();
  });

  it('preserves raw draft xhigh across Neon -> Carbon -> Neon switches and reports effortRefused on true non-match at Create', async () => {
    modelCatalog = {
      models: ['gemini-4-neon', 'gemini-4-carbon'],
      reasoningOptions: {
        'gemini-4-neon': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'xhigh', label: 'xhigh' },
        ],
        'gemini-4-carbon': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
        ],
      },
      effortMenus: {
        'gemini-4-neon': { omitted: [], not_on: {} },
        'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      },
    };
    const { createVibeAgent } = renderDialog();
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn().mockResolvedValueOnce({
      backend: 'claude',
      mode: 'hub',
      catalog_models: [{
        id: 'gemini-4-neon',
        routeable: true,
        reasoning_efforts: ['low', 'medium'],
        effort_menu: { omitted: [], not_on: {} },
      }],
    });

    const pickListedModel = (value: string) => {
      fireEvent.click(screen.getByRole('combobox'));
      fireEvent.click(screen.getByRole('option', { name: value }));
    };

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'neon-agent' } });
    pickListedModel('gemini-4-neon');
    fireEvent.click(screen.getByRole('button', { name: 'xhigh', exact: true }));
    expect(screen.getByRole('button', { name: 'xhigh', exact: true }).className).toContain('bg-mint-soft');

    // Switching to Carbon highlights canonical `high` while preserving raw draft `xhigh`.
    pickListedModel('gemini-4-carbon');
    expect(screen.getByRole('button', { name: 'high', exact: true }).className).toContain('bg-mint-soft');
    expect(screen.queryByRole('button', { name: 'xhigh', exact: true })).toBeNull();

    // Switching back to Neon restores `xhigh` active.
    pickListedModel('gemini-4-neon');
    expect(screen.getByRole('button', { name: 'xhigh', exact: true }).className).toContain('bg-mint-soft');

    // True non-match at Create (effort dropped from fresh catalog without alias or omitted entry) uses agents.create.effortRefused.
    submit();
    await waitFor(() => expect(screen.getByText('agents.create.effortRefused:{"effort":"xhigh"}')).toBeTruthy());
    expect(screen.queryByText(/agents\.detail\.effortUnavailable/)).toBeNull();
    expect(createVibeAgent).not.toHaveBeenCalled();
  });

  it('creates nothing when Model Hub cannot answer at Create, and says to try again', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { sonnet: [{ value: 'medium', label: 'medium' }] },
      effortMenus: { sonnet: { omitted: [], not_on: {} } },
    };
    const { createVibeAgent } = renderDialog();
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn().mockResolvedValue(null);
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('sonnet');
    submit();

    await waitFor(() => expect(screen.getByText('agents.create.effortUnconfirmed')).toBeTruthy());
    expect(createVibeAgent).not.toHaveBeenCalled();
  });

  it('drops a Create still checking the effort when the backend changes meanwhile', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { sonnet: [{ value: 'medium', label: 'medium' }, { value: 'high', label: 'high' }] },
      effortMenus: { sonnet: { omitted: [], not_on: {} } },
    };
    const { createVibeAgent } = renderDialog();
    let answer: (value: unknown) => void = () => {};
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn(() => new Promise((resolve) => { answer = resolve; }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('sonnet');
    fireEvent.click(screen.getByRole('button', { name: 'high', exact: true }));
    submit();

    fireEvent.click(screen.getByRole('button', { name: /Codex/ }));
    await act(async () => answer({
      backend: 'claude', mode: 'hub',
      catalog_models: [{ id: 'sonnet', routeable: true, reasoning_efforts: ['medium'], effort_menu: { omitted: ['high'], not_on: {} } }],
    }));

    // The answer was for the Claude form: the Codex one shows no refusal, and nothing was created.
    expect(screen.queryByText('agents.create.effortRefused:{"effort":"high"}')).toBeNull();
    expect(createVibeAgent).not.toHaveBeenCalled();
  });

  it('keeps a reopened form submitting while its own Create runs, whatever an earlier one settles', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { sonnet: [{ value: 'medium', label: 'medium' }] },
      effortMenus: { sonnet: { omitted: [], not_on: {} } },
    };
    const { createVibeAgent, setOpen } = renderDialog();
    const answers: ((value: unknown) => void)[] = [];
    apiRef.current!.readModelHubAgentCatalogForModelPicker = vi.fn(() => new Promise((resolve) => { answers.push(resolve); }));
    const hub = {
      backend: 'claude', mode: 'hub',
      catalog_models: [{ id: 'sonnet', routeable: true, reasoning_efforts: ['medium'], effort_menu: { omitted: [], not_on: {} } }],
    };
    const fill = () => {
      fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
      chooseModel('sonnet');
    };
    const create = () => screen.getByRole('button', { name: /agents\.create\.submit/ }) as HTMLButtonElement;
    fill();
    submit();

    // Closed and reopened while that Create checks the effort: the new form starts its own Create.
    setOpen(false);
    setOpen(true);
    fill();
    submit();
    expect(answers).toHaveLength(2);
    expect(create().disabled).toBe(true);

    // The first Create settles for a form that is gone: the current one stays submitting.
    await act(async () => answers[0](hub));
    expect(create().disabled).toBe(true);
    fireEvent.click(create());
    await act(async () => answers[1](hub));
    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledTimes(1));
  });

  it('creates with no effort when the catalog says the model has none', async () => {
    // `medium` is only a starting suggestion. Sending it for a model whose
    // catalog row states no efforts would create an Agent whose very first
    // dispatch carries a parameter the model cannot take.
    modelCatalog = { models: [], reasoningOptions: { 'no-effort-model': [] } };
    const { createVibeAgent } = renderDialog();

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('no-effort-model');

    // The whole field goes and the model takes the row: an empty outline under a
    // heading reads as a control that failed to load.
    expect(screen.queryByRole('button', { name: 'medium', exact: true })).toBeNull();
    expect(screen.queryByText('agents.detail.effort')).toBeNull();
    expect(screen.getByText('agents.create.model').parentElement?.className).toContain('col-span-2');
    submit();

    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      name: 'router',
      model: 'no-effort-model',
      reasoning_effort: null,
    })));
  });

  it('still sends the suggested effort for a model that has one', async () => {
    modelCatalog = { models: [], reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] } };
    const { createVibeAgent } = renderDialog();

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('reasoning-model');

    expect(screen.getByText('agents.detail.effort')).toBeTruthy();
    expect(screen.getByText('agents.create.model').parentElement?.className).not.toContain('col-span-2');
    submit();

    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      model: 'reasoning-model',
      reasoning_effort: 'medium',
    })));
  });

  it('keeps the backend fallback for a model the catalog does not name', async () => {
    const { createVibeAgent } = renderDialog();

    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('typed/unknown');
    expect(screen.getByRole('button', { name: 'medium', exact: true })).toBeTruthy();
    submit();

    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      reasoning_effort: 'medium',
    })));
  });

  it.each([false, true])('keeps medium unless the user selects declared Off (selected=%s)', async (selectOff) => {
    modelCatalog = {
      models: [],
      reasoningOptions: {
        'with-off': [{ value: 'none', label: 'Off' }, { value: 'medium', label: 'Medium' }],
      },
    };
    const { createVibeAgent } = renderDialog();
    fireEvent.change(screen.getByPlaceholderText('agents.create.namePlaceholder'), { target: { value: 'router' } });
    chooseModel('with-off');
    const off = screen.getByRole('button', { name: 'chat.picker.effortOptions.none' });
    if (selectOff) fireEvent.click(off);
    submit();

    await waitFor(() => expect(createVibeAgent).toHaveBeenCalledWith(expect.objectContaining({
      model: 'with-off',
      reasoning_effort: selectOff ? 'none' : 'medium',
    })));
  });

  it('refreshes Hub routeable options when opening the model picker and never auto-selects an unrouteable addition', async () => {
    modelCatalog = {
      models: ['gemini-3.8-flash-high', 'gemini-3.8-flash-tiered'],
      reasoningOptions: {
        'gemini-3.8-flash-high': [{ value: 'high', label: 'High' }],
        'gemini-3.8-flash-tiered': [{ value: 'high', label: 'High' }],
      },
      effortMenus: {
        'gemini-3.8-flash-high': { omitted: [], not_on: {} },
        'gemini-3.8-flash-tiered': { omitted: [], not_on: {} },
      },
    };
    apiRef.current = {
      createVibeAgent: vi.fn(),
      readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue({ backend: 'claude', mode: 'hub' }),
    };
    const supply = { backend: 'claude', mode: 'hub', menu_kind: 'fixed', cli_present: true, catalog_models: [] };
    const savedUnrouteable = {
      ...supply,
      catalog_models: [{
        id: 'gemini-3.8-flash-high',
        display_name: null,
        origin: 'manual',
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: false,
      }],
    };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({ builtin: [], providers: [], in_list: [] });
    vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
    vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue(savedUnrouteable as never);

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <ToastContext.Provider value={{ showToast: vi.fn() }}>
          <MemoryRouter>
            <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
          </MemoryRouter>
        </ToastContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    // Before the combobox opens, Hub narrows routeable options to tiered only.
    modelCatalog = {
      models: ['gemini-3.8-flash-tiered'],
      reasoningOptions: { 'gemini-3.8-flash-tiered': [{ value: 'high', label: 'High' }] },
      effortMenus: { 'gemini-3.8-flash-tiered': { omitted: [], not_on: {} } },
    };
    fireEvent.click(screen.getByRole('combobox'));
    expect(screen.queryByRole('option', { name: 'gemini-3.8-flash-high' })).toBeNull();
    expect(screen.getByRole('option', { name: 'gemini-3.8-flash-tiered' })).toBeTruthy();

    // Adding a model whose echoed Hub row is routeable=false does not select it.
    fireEvent.click(await screen.findByText('chat.picker.addModel'));
    const added = within(await screen.findByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ }));
    await waitFor(() => expect((added.getByLabelText('settings.models.gateway.picker.search') as HTMLInputElement).disabled).toBe(false));
    fireEvent.change(added.getByLabelText('settings.models.gateway.picker.search'), { target: { value: 'gemini-3.8-flash-high' } });
    fireEvent.click(await added.findByRole('button', { name: /settings\.models\.gateway\.picker\.customFromQuery/ }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ })).toBeNull());

    expect(screen.getByRole('combobox').textContent).not.toContain('gemini-3.8-flash-high');
  });

  it('selects a newly hand-added offered row from the projected PUT response while keeping a hidden sibling excluded', async () => {
    const clipboardWrite = vi.fn().mockResolvedValue(undefined);
    const originalClipboard = navigator.clipboard;
    const originalExecCommand = document.execCommand;
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: clipboardWrite } });
    document.execCommand = vi.fn(() => false);
    try {
      modelCatalog = {
        models: [],
        reasoningOptions: {},
        effortMenus: {},
      };
      apiRef.current = {
        createVibeAgent: vi.fn(),
        readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue({ backend: 'claude', mode: 'hub' }),
      };
      const hiddenSibling = {
        id: 'gemini-3.8-flash-high',
        display_name: 'Gemini 3.8 Flash High',
        origin: 'provider' as const,
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: false,
      };
      const handAdded = {
        id: 'my-finetune',
        display_name: null,
        origin: 'manual' as const,
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: true,
      };
      const supply = {
        backend: 'claude',
        mode: 'hub',
        menu_kind: 'fixed',
        cli_present: true,
        catalog_models: [hiddenSibling],
      };
      const projectedPut = { ...supply, catalog_models: [hiddenSibling, handAdded] };
      vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
      vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({ builtin: [], providers: [], in_list: [] });
      vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
      const write = vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue(projectedPut as never);

      render(
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <ToastContext.Provider value={{ showToast: vi.fn() }}>
            <MemoryRouter>
              <NewAgentDialog open onClose={vi.fn()} onCreated={vi.fn()} />
            </MemoryRouter>
          </ToastContext.Provider>
        </InstanceAuthorizationContext.Provider>,
      );

      fireEvent.click(screen.getByRole('combobox'));
      fireEvent.click(await screen.findByText('chat.picker.addModel'));

      const added = within(await screen.findByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ }));
      await waitFor(() => expect((added.getByLabelText('settings.models.gateway.picker.search') as HTMLInputElement).disabled).toBe(false));
      fireEvent.change(added.getByLabelText('settings.models.gateway.picker.search'), { target: { value: 'my-finetune' } });
      fireEvent.click(await added.findByRole('button', { name: /settings\.models\.gateway\.picker\.customFromQuery/ }));
      await waitFor(() => expect(screen.queryByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ })).toBeNull());

      expect(write).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('combobox').textContent).toContain('my-finetune');
      expect(screen.getByRole('button', { name: 'high', exact: true })).toBeTruthy();

      // Defer any subsequent open refresh so we verify the options published directly from the projected PUT response.
      deferReads = true;
      fireEvent.click(screen.getByRole('combobox'));
      expect(screen.getByRole('option', { name: 'my-finetune' })).toBeTruthy();
      expect(screen.queryByRole('option', { name: /gemini-3\.8-flash-high|Gemini 3\.8 Flash High/ })).toBeNull();
      expect(clipboardWrite).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: originalClipboard });
      document.execCommand = originalExecCommand;
    }
  });
});
