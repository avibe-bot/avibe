/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { useRef, useState } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentBrief } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { defaultActionShortcuts, writeActionShortcuts } from '../../lib/actionShortcuts';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { AgentRoutePicker, type AgentRoutePatch, type AgentRouteValue } from './AgentRoutePicker';
import { Composer, type ComposerHandle } from './Composer';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }),
  });
});

let catalogModels: string[] = ['claude-sonnet-4', 'claude-opus-4', 'claude-haiku-4'];
let catalogLabels: Record<string, string> = {
  'claude-sonnet-4': 'Claude Sonnet 4',
  'claude-opus-4': 'Claude Opus 4',
  'claude-haiku-4': 'Claude Haiku 4',
};
let catalogReasoning: Record<string, { value: string; label: string }[]> = {
  'claude-sonnet-4': [
    { value: 'low', label: 'Low' },
    { value: 'medium', label: 'Medium' },
    { value: 'high', label: 'High' },
  ],
  'claude-opus-4': [
    { value: 'low', label: 'Low' },
    { value: 'high', label: 'High' },
    { value: 'max', label: 'Max' },
  ],
  // Haiku does not support reasoning effort.
  'claude-haiku-4': [],
};
let catalogEffortMenus: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }> | undefined;

const API = {
  readModelHubAgentCatalogForModelPicker: () => Promise.resolve({ backend: 'claude', mode: 'direct' as const }),
};

vi.mock('../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ApiContext')>()),
  useApi: () => API,
}));

vi.mock('../../lib/useSourceNames', () => ({ useSourceNames: () => null }));

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (
    _api: unknown,
    _backend: string,
    onLoaded: (payload: {
      models: string[];
      modelLabels: Record<string, string>;
      reasoningOptions: Record<string, { value: string; label: string }[]>;
      effortMenus?: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }>;
      catalogRefreshPending: boolean;
    }) => void,
  ) => {
    onLoaded({
      models: catalogModels,
      modelLabels: catalogLabels,
      reasoningOptions: catalogReasoning,
      ...(catalogEffortMenus ? { effortMenus: catalogEffortMenus } : {}),
      catalogRefreshPending: false,
    });
    return () => {};
  },
}));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const CLAUDE_AGENT: VibeAgentBrief = {
  id: 'agt-claude',
  name: 'claude',
  display_name: 'Claude',
  backend: 'claude',
  model: 'claude-sonnet-4',
  reasoning_effort: null,
  enabled: true,
} as VibeAgentBrief;

const EMPTY_BOTS: BotsState = {
  bots: [],
  mainBot: null,
  listed: true,
  displayName: (bot) => bot.name,
  reload: async () => undefined,
};

type HarnessProps = {
  initialRoute?: AgentRouteValue;
  initialDraft?: string;
  agentLocked?: boolean;
  shortcutEnabled?: boolean;
  surfaceActive?: boolean;
  onPatch?: (patch: AgentRoutePatch) => void;
  extraOverlay?: React.ReactNode;
};

const ConversationHarness: React.FC<HarnessProps> = ({
  initialRoute = {
    agent_name: 'claude',
    agent_id: 'agt-claude',
    agent_backend: 'claude',
    agent_variant: 'claude',
    model: 'claude-sonnet-4',
    reasoning_effort: 'low',
  },
  initialDraft = '',
  agentLocked = false,
  shortcutEnabled = true,
  surfaceActive = true,
  onPatch,
  extraOverlay,
}) => {
  const composerRef = useRef<ComposerHandle>(null);
  const [route, setRoute] = useState<AgentRouteValue>(initialRoute);

  return (
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        <ToastProvider>
          <InstanceAuthorizationContext.Provider
            value={{
              instanceRole: 'owner',
              capabilities: capabilitiesFor('owner'),
              loaded: true,
              refresh: async () => undefined,
            }}
          >
            <BotsContext.Provider value={EMPTY_BOTS}>
              <RouteSurfaceActiveContext.Provider value={surfaceActive}>
                <div>
                  <button type="button">Outside conversation button</button>
                  {extraOverlay}
                  <Composer
                    ref={composerRef}
                    layout="stacked"
                    initialDraft={initialDraft}
                    onSend={() => undefined}
                    actions={(
                      <AgentRoutePicker
                        presentation="compact"
                        value={route}
                        agents={[CLAUDE_AGENT]}
                        agentLocked={agentLocked}
                        shortcutEnabled={shortcutEnabled}
                        onReturnFocus={() => composerRef.current?.focusInput()}
                        onChange={(patch) => {
                          setRoute((prev) => ({ ...prev, ...patch }));
                          onPatch?.(patch);
                        }}
                      />
                    )}
                  />
                </div>
              </RouteSurfaceActiveContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ToastProvider>
      </MemoryRouter>
    </I18nextProvider>
  );
};

const pickerTrigger = () =>
  document.querySelector<HTMLButtonElement>('[data-route-trigger-parts]')?.closest('button')
  ?? screen.getByRole('button', { name: /Claude/i });

const pickerSurface = () => document.querySelector<HTMLElement>('[data-model-picker-surface]');

const highlightedModel = () =>
  document.querySelector<HTMLElement>('[data-highlighted="true"]')?.getAttribute('data-model') ?? null;

const checkedEffort = () => {
  const group = screen.queryByRole('radiogroup', { name: /Effort|思考强度/ });
  if (!group) return null;
  const radio = within(group).getAllByRole('radio').find((el) => el.getAttribute('aria-checked') === 'true');
  return radio?.textContent ?? null;
};

beforeEach(() => {
  window.localStorage.clear();
  Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
  void i18n.changeLanguage('en');
  catalogModels = ['claude-sonnet-4', 'claude-opus-4', 'claude-haiku-4'];
  catalogLabels = {
    'claude-sonnet-4': 'Claude Sonnet 4',
    'claude-opus-4': 'Claude Opus 4',
    'claude-haiku-4': 'Claude Haiku 4',
  };
  catalogReasoning = {
    'claude-sonnet-4': [
      { value: 'low', label: 'Low' },
      { value: 'medium', label: 'Medium' },
      { value: 'high', label: 'High' },
    ],
    'claude-opus-4': [
      { value: 'low', label: 'Low' },
      { value: 'high', label: 'High' },
      { value: 'max', label: 'Max' },
    ],
    'claude-haiku-4': [],
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('AgentRoutePicker keyboard model switching', () => {
  it('shows the active shortcut label in the chat model picker tooltip and updates when customized', async () => {
    render(<ConversationHarness agentLocked />);

    expect(pickerTrigger().getAttribute('title')).toContain('Switch model (Command+/)');

    act(() => {
      const custom = defaultActionShortcuts(true);
      custom.switchModel = {
        code: 'KeyM',
        altKey: true,
        ctrlKey: false,
        metaKey: false,
        shiftKey: false,
      };
      writeActionShortcuts(custom);
    });

    await waitFor(() => {
      expect(pickerTrigger().getAttribute('title')).toContain('Switch model (Option+M)');
    });

    await act(async () => {
      await i18n.changeLanguage('zh');
    });
    expect(pickerTrigger().getAttribute('title')).toContain('切换模型（Option+M）');
  });

  it('opens and focuses the picker from both focused composer and unfocused conversation states', async () => {
    render(<ConversationHarness initialDraft="keep me" />);
    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement;

    // 1. Trigger while composer textarea is focused.
    textarea.focus();
    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true });

    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    expect(document.activeElement).toBe(pickerSurface());
    expect(highlightedModel()).toBe('claude-sonnet-4');
    // Unsent draft is untouched (no '/' inserted).
    expect(textarea.value).toBe('keep me');

    // Escape closes without changes and returns focus to the composer.
    fireEvent.keyDown(pickerSurface()!, { code: 'Escape', key: 'Escape' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(document.activeElement).toBe(textarea);

    // 2. Trigger while focus is outside the composer.
    const outsideButton = screen.getByRole('button', { name: 'Outside conversation button' });
    outsideButton.focus();
    fireEvent.keyDown(outsideButton, { code: 'Slash', key: '/', metaKey: true });

    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    expect(document.activeElement).toBe(pickerSurface());
  });

  it('navigates models with Up/Down, switches effort with Left/Right, commits on Enter, and preserves unsent draft', async () => {
    const onPatch = vi.fn();
    render(<ConversationHarness initialDraft="unsent message draft" onPatch={onPatch} />);
    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement;
    textarea.focus();

    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    // Highlighted starts on claude-sonnet-4 with Low effort.
    expect(highlightedModel()).toBe('claude-sonnet-4');
    expect(checkedEffort()).toBe('Low');

    // Down → claude-opus-4 (supports low/high/max; low stays selected).
    fireEvent.keyDown(surface, { key: 'ArrowDown' });
    expect(highlightedModel()).toBe('claude-opus-4');
    expect(checkedEffort()).toBe('Low');
    expect(onPatch).not.toHaveBeenCalled();

    // Right → High, Right → Max, Left → High.
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('High');
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('Max');
    fireEvent.keyDown(surface, { key: 'ArrowLeft' });
    expect(checkedEffort()).toBe('High');

    // Down → claude-haiku-4 (no reasoning effort supported: effort bar hides, Left/Right are safe no-ops).
    fireEvent.keyDown(surface, { key: 'ArrowDown' });
    expect(highlightedModel()).toBe('claude-haiku-4');
    expect(checkedEffort()).toBeNull();
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBeNull();

    // Up → back to claude-opus-4, Right → Low, Right → High.
    fireEvent.keyDown(surface, { key: 'ArrowUp' });
    expect(highlightedModel()).toBe('claude-opus-4');
    expect(checkedEffort()).toBe('Default');
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('Low');
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('High');

    // Still uncommitted until Enter.
    expect(onPatch).not.toHaveBeenCalled();

    // Enter commits model + effort atomically, closes popover, preserves draft, and focuses composer.
    fireEvent.keyDown(surface, { key: 'Enter' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(onPatch).toHaveBeenCalledTimes(1);
    expect(onPatch).toHaveBeenCalledWith({
      model: 'claude-opus-4',
      reasoning_effort: 'high',
    });
    expect(textarea.value).toBe('unsent message draft');
    expect(document.activeElement).toBe(textarea);
  });

  it('filters directly by typing and Backspace without trapping Left/Right effort keys', async () => {
    const onPatch = vi.fn();
    render(<ConversationHarness initialDraft="draft stays intact" onPatch={onPatch} />);
    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement;
    textarea.focus();

    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    // Type "op" to filter to Claude Opus 4.
    fireEvent.keyDown(surface, { key: 'o' });
    fireEvent.keyDown(surface, { key: 'p' });

    const filterPill = document.querySelector('[data-model-filter]');
    expect(filterPill?.textContent).toContain('op');
    expect(highlightedModel()).toBe('claude-opus-4');
    expect(within(surface).queryByRole('button', { name: /Claude Sonnet 4/ })).toBeNull();

    // Left/Right still switch reasoning effort smoothly while filter query is active.
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('High');
    expect(document.querySelector('[data-model-filter]')?.textContent).toContain('op');

    // Backspace edits the filter query and restores matching models when cleared.
    fireEvent.keyDown(surface, { key: 'Backspace' });
    expect(document.querySelector('[data-model-filter]')?.textContent).toContain('o');
    expect(within(surface).getByRole('button', { name: /Claude Sonnet 4/ })).toBeTruthy();

    fireEvent.keyDown(surface, { key: 'Backspace' });
    expect(document.querySelector('[data-model-filter]')).toBeNull();

    // Re-filter to "opus", adjust effort, and commit with Enter.
    fireEvent.keyDown(surface, { key: 'o' });
    fireEvent.keyDown(surface, { key: 'p' });
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('Max');

    fireEvent.keyDown(surface, { key: 'Enter' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(onPatch).toHaveBeenCalledWith({
      model: 'claude-opus-4',
      reasoning_effort: 'max',
    });
    expect(textarea.value).toBe('draft stays intact');
    expect(document.activeElement).toBe(textarea);
  });

  it('keeps Left/Right switching effort even when the long-list search input is visible and focused', async () => {
    catalogModels = Array.from({ length: 10 }, (_, i) => `model-${i}`);
    catalogLabels = Object.fromEntries(catalogModels.map((id) => [id, `Model ${id}`]));
    catalogReasoning = Object.fromEntries(
      catalogModels.map((id) => [id, [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }]]),
    );
    const onPatch = vi.fn();
    render(
      <ConversationHarness
        initialRoute={{
          agent_name: 'claude',
          agent_id: 'agt-claude',
          agent_backend: 'claude',
          agent_variant: 'claude',
          model: 'model-0',
          reasoning_effort: 'low',
        }}
        onPatch={onPatch}
      />,
    );

    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());

    const searchInput = screen.getByRole('textbox', { name: 'Search models' }) as HTMLInputElement;
    searchInput.focus();
    fireEvent.change(searchInput, { target: { value: 'model-7' } });
    expect(highlightedModel()).toBe('model-7');

    // Left/Right inside the search input switch effort rather than getting trapped in text caret movement.
    fireEvent.keyDown(searchInput, { key: 'ArrowRight' });
    expect(checkedEffort()).toBe('High');
    fireEvent.keyDown(searchInput, { key: 'Enter' });

    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(onPatch).toHaveBeenCalledWith({
      model: 'model-7',
      reasoning_effort: 'high',
    });
  });

  it('cancels staged changes on Escape without mutating selection and returns focus to composer', async () => {
    const onPatch = vi.fn();
    render(<ConversationHarness initialDraft="do not lose this" onPatch={onPatch} />);
    const textarea = screen.getByRole('textbox') as HTMLTextAreaElement;
    textarea.focus();

    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    fireEvent.keyDown(surface, { key: 'ArrowDown' });
    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(highlightedModel()).toBe('claude-opus-4');
    expect(checkedEffort()).toBe('High');

    fireEvent.keyDown(surface, { key: 'Escape' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(onPatch).not.toHaveBeenCalled();
    expect(textarea.value).toBe('do not lose this');
    expect(document.activeElement).toBe(textarea);
  });

  it('ignores the shortcut during IME composition, shortcut capture, and modal dialogs', () => {
    const { rerender } = render(<ConversationHarness />);
    const textarea = screen.getByRole('textbox');
    textarea.focus();

    // IME composition (isComposing and legacy keyCode 229).
    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true, isComposing: true });
    expect(pickerSurface()).toBeNull();
    fireEvent.keyDown(textarea, { code: 'Slash', key: '/', metaKey: true, keyCode: 229 });
    expect(pickerSurface()).toBeNull();

    // Active shortcut capture button.
    rerender(
      <ConversationHarness
        extraOverlay={<button type="button" data-shortcut-capture="active">Press shortcut</button>}
      />,
    );
    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    expect(pickerSurface()).toBeNull();

    // Open modal dialog.
    rerender(
      <ConversationHarness
        extraOverlay={<div role="dialog" aria-modal="true"><button type="button">Modal action</button></div>}
      />,
    );
    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    expect(pickerSurface()).toBeNull();

    // Closed inert dialog does NOT block the shortcut.
    rerender(
      <ConversationHarness
        extraOverlay={<div role="dialog" aria-modal="true" inert><button type="button">Hidden</button></div>}
      />,
    );
    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    expect(pickerSurface()).not.toBeNull();
  });

  it('uses Ctrl+/ by default on Windows and Linux', async () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'Linux x86_64' });
    render(<ConversationHarness />);

    expect(pickerTrigger().getAttribute('title')).toContain('Switch model (Ctrl+/)');

    // Cmd+/ does not trigger on Linux; Ctrl+/ does.
    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    expect(pickerSurface()).toBeNull();

    fireEvent.keyDown(window, { code: 'Slash', key: '/', ctrlKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
  });

  it('preserves native Enter activation on Tab-focused model rows and effort chips', async () => {
    const onPatch = vi.fn();
    render(<ConversationHarness onPatch={onPatch} />);

    // Open by clicking the trigger (mouse / standard Tab flow).
    fireEvent.click(pickerTrigger());
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    // Focus a different model row button (Tab) and press Enter: keydown is not intercepted.
    const opusButton = within(surface).getByRole('button', { name: /Claude Opus 4/ });
    opusButton.focus();
    const rowEnter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
    opusButton.dispatchEvent(rowEnter);
    expect(rowEnter.defaultPrevented).toBe(false);
    expect(pickerSurface()).not.toBeNull();
    expect(onPatch).not.toHaveBeenCalled();

    // Focus an effort chip radio and press Enter: keydown is not intercepted.
    const highChip = within(surface).getByRole('radio', { name: 'High' });
    highChip.focus();
    const chipEnter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
    highChip.dispatchEvent(chipEnter);
    expect(chipEnter.defaultPrevented).toBe(false);
    expect(pickerSurface()).not.toBeNull();

    // Typing to filter from a focused model row moves focus back to the surface so
    // filtering that row out never drops focus to document.body.
    opusButton.focus();
    fireEvent.keyDown(opusButton, { key: 'h' });
    fireEvent.keyDown(pickerSurface()!, { key: 'a' });
    expect(document.activeElement).toBe(pickerSurface());
    expect(highlightedModel()).toBe('claude-haiku-4');
    fireEvent.keyDown(pickerSurface()!, { key: 'Enter' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(onPatch).toHaveBeenCalledWith({
      model: 'claude-haiku-4',
      reasoning_effort: null,
    });
  });

  it('does not switch pointer users into keyboard-preview mode when typing in the long-list search input', async () => {
    catalogModels = Array.from({ length: 10 }, (_, i) => `model-${i}`);
    catalogLabels = Object.fromEntries(catalogModels.map((id) => [id, `Model ${id}`]));
    catalogReasoning = Object.fromEntries(
      catalogModels.map((id) => [id, [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }]]),
    );
    const onPatch = vi.fn();
    render(
      <ConversationHarness
        initialRoute={{
          agent_name: 'claude',
          agent_id: 'agt-claude',
          agent_backend: 'claude',
          agent_variant: 'claude',
          model: 'model-0',
          reasoning_effort: 'low',
        }}
        onPatch={onPatch}
      />,
    );

    fireEvent.click(pickerTrigger());
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const searchInput = screen.getByRole('textbox', { name: 'Search models' }) as HTMLInputElement;
    searchInput.focus();
    fireEvent.change(searchInput, { target: { value: 'model-7' } });

    expect(highlightedModel()).toBeNull();
    expect(screen.queryByText(en.chat.picker.keyboardHintWithEffort)).toBeNull();

    // Pressing Enter in the search field without keyboard highlight does not silently commit an unhighlighted model.
    fireEvent.keyDown(searchInput, { key: 'Enter' });
    expect(onPatch).not.toHaveBeenCalled();
    expect(pickerSurface()).not.toBeNull();
  });

  it('updates polite status announcements and aria-current for assistive technology', async () => {
    render(<ConversationHarness />);
    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    const status = within(surface).getByRole('status');
    expect(status.textContent).toContain('Claude Sonnet 4');
    expect(status.textContent).toContain('Low');

    fireEvent.keyDown(surface, { key: 'ArrowDown' });
    const opusRow = document.querySelector<HTMLElement>('[data-model="claude-opus-4"]');
    expect(opusRow?.getAttribute('aria-current')).toBe('true');
    expect(status.textContent).toContain('Claude Opus 4');

    fireEvent.keyDown(surface, { key: 'ArrowRight' });
    expect(status.textContent).toContain('High');

    fireEvent.keyDown(surface, { key: 'h' });
    expect(status.textContent).toContain('Filter h');
  });

  it('never silently replaces a stale unrouteable model when clicking an effort chip after shortcut open', async () => {
    catalogModels = ['gemini-3.8-flash-tiered'];
    catalogLabels = { 'gemini-3.8-flash-tiered': 'Gemini 3.8 Flash Tiered' };
    catalogReasoning = {
      'gemini-3.8-flash-tiered': [
        { value: 'low', label: 'Low' },
        { value: 'high', label: 'High' },
      ],
    };
    const onPatch = vi.fn();
    render(
      <ConversationHarness
        initialRoute={{
          agent_name: 'claude',
          agent_id: 'agt-claude',
          agent_backend: 'claude',
          agent_variant: 'claude',
          model: 'gemini-3.8-flash-high',
          reasoning_effort: 'low',
        }}
        onPatch={onPatch}
      />,
    );

    fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
    await waitFor(() => expect(pickerSurface()).not.toBeNull());
    const surface = pickerSurface()!;

    // The stale current model stays visible as active, while keyboard highlight lands only on routeable options.
    expect(within(surface).getByRole('button', { name: 'gemini-3.8-flash-high' })).toBeTruthy();
    expect(highlightedModel()).toBe('gemini-3.8-flash-tiered');

    // Clicking an effort chip without staging a model switch updates only reasoning_effort.
    fireEvent.click(within(surface).getByRole('radio', { name: 'High' }));
    expect(onPatch).toHaveBeenCalledTimes(1);
    expect(onPatch).toHaveBeenCalledWith({ reasoning_effort: 'high' });

    // Escape closes without replacing the stale model.
    fireEvent.keyDown(surface, { code: 'Escape', key: 'Escape' });
    await waitFor(() => expect(pickerSurface()).toBeNull());
    expect(pickerTrigger().textContent).toContain('gemini-3.8-flash-high');
  });

  it('preserves raw aliased xhigh on keyboard no-op Enter and steps cleanly from its canonical high chip', async () => {
    catalogModels = ['gemini-4-carbon', 'gemini-4-neon'];
    catalogLabels = { 'gemini-4-carbon': 'Gemini 4 Carbon', 'gemini-4-neon': 'Gemini 4 Neon' };
    catalogReasoning = {
      'gemini-4-carbon': [
        { value: 'low', label: 'Low' },
        { value: 'medium', label: 'Medium' },
        { value: 'high', label: 'High' },
      ],
      'gemini-4-neon': [
        { value: 'low', label: 'Low' },
        { value: 'medium', label: 'Medium' },
        { value: 'high', label: 'High' },
        { value: 'xhigh', label: 'Extra High' },
      ],
    };
    catalogEffortMenus = {
      'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      'gemini-4-neon': { omitted: [], not_on: {} },
    };
    const onPatch = vi.fn();
    try {
      render(
        <ConversationHarness
          initialRoute={{
            agent_name: 'claude',
            agent_id: 'agt-claude',
            agent_backend: 'claude',
            agent_variant: 'claude',
            model: 'gemini-4-carbon',
            reasoning_effort: 'xhigh',
          }}
          onPatch={onPatch}
        />,
      );

      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      const surface = pickerSurface()!;

      // Only canonical High is checked; no duplicate Extra High or refusal warning.
      expect(within(surface).getByRole('radio', { name: 'High' }).getAttribute('aria-checked')).toBe('true');
      expect(within(surface).queryByRole('radio', { name: 'Extra High' })).toBeNull();

      // Confirming with Enter without changing anything is a no-op, preserving raw saved `xhigh`.
      fireEvent.keyDown(surface, { key: 'Enter' });
      await waitFor(() => expect(pickerSurface()).toBeNull());
      expect(onPatch).not.toHaveBeenCalled();

      // Stepping Left from the active canonical High lands on Medium and commits it cleanly.
      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      const reopened = pickerSurface()!;
      fireEvent.keyDown(reopened, { key: 'ArrowLeft' });
      expect(within(reopened).getByRole('radio', { name: 'Medium' }).getAttribute('aria-checked')).toBe('true');
      fireEvent.keyDown(reopened, { key: 'Enter' });
      await waitFor(() => expect(pickerSurface()).toBeNull());
      expect(onPatch).toHaveBeenCalledWith({ reasoning_effort: 'medium' });

      // Explicit-agent session inheriting Agent `xhigh` names the canonical alias target `Default (High)`.
      cleanup();
      render(
        <MemoryRouter>
          <I18nextProvider i18n={i18n}>
            <BotsContext.Provider value={EMPTY_BOTS}>
              <AgentRoutePicker
                presentation="compact"
                value={{
                  agent_name: 'claude',
                  agent_id: 'agt-claude',
                  agent_backend: 'claude',
                  agent_variant: 'claude',
                  model: 'gemini-4-carbon',
                  reasoning_effort: null,
                }}
                agents={[{ ...CLAUDE_AGENT, model: 'gemini-4-carbon', reasoning_effort: 'xhigh' }]}
                onChange={vi.fn()}
                shortcutEnabled
              />
            </BotsContext.Provider>
          </I18nextProvider>
        </MemoryRouter>,
      );
      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      expect(within(pickerSurface()!).getByRole('radio', { name: 'Default (High)' }).getAttribute('aria-checked')).toBe('true');
    } finally {
      catalogEffortMenus = undefined;
    }
  });

  it('preserves raw xhigh across Neon -> Carbon -> Neon keyboard round-trip and displays canonical High on Carbon', async () => {
    catalogModels = ['gemini-4-neon', 'gemini-4-carbon', 'gemini-basic'];
    catalogLabels = {
      'gemini-4-neon': 'Gemini 4 Neon',
      'gemini-4-carbon': 'Gemini 4 Carbon',
      'gemini-basic': 'Gemini 4 Basic',
    };
    catalogReasoning = {
      'gemini-4-neon': [
        { value: 'low', label: 'Low' },
        { value: 'medium', label: 'Medium' },
        { value: 'high', label: 'High' },
        { value: 'xhigh', label: 'Extra High' },
      ],
      'gemini-4-carbon': [
        { value: 'low', label: 'Low' },
        { value: 'medium', label: 'Medium' },
        { value: 'high', label: 'High' },
      ],
      'gemini-basic': [
        { value: 'low', label: 'Low' },
        { value: 'medium', label: 'Medium' },
      ],
    };
    catalogEffortMenus = {
      'gemini-4-neon': { omitted: [], not_on: {} },
      'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      'gemini-basic': { omitted: [], not_on: {} },
    };
    const onPatch = vi.fn();
    try {
      render(
        <ConversationHarness
          initialRoute={{
            agent_name: 'claude',
            agent_id: 'agt-claude',
            agent_backend: 'claude',
            agent_variant: 'claude',
            model: 'gemini-4-neon',
            reasoning_effort: 'xhigh',
          }}
          onPatch={onPatch}
        />,
      );

      // Neon (xhigh) -> ArrowDown Carbon + Enter: preserves raw xhigh, shows High on Carbon.
      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      const firstOpen = pickerSurface()!;
      fireEvent.keyDown(firstOpen, { key: 'ArrowDown' });
      expect(within(firstOpen).getByRole('radio', { name: 'High' }).getAttribute('aria-checked')).toBe('true');
      fireEvent.keyDown(firstOpen, { key: 'Enter' });
      await waitFor(() => expect(pickerSurface()).toBeNull());
      expect(onPatch).toHaveBeenNthCalledWith(1, { model: 'gemini-4-carbon' });
      expect(pickerTrigger().textContent).toContain('High');
      expect(pickerTrigger().textContent).not.toContain('Extra High');

      // Reopen on Carbon -> ArrowUp Neon + Enter: restores Extra High because raw xhigh was never rewritten.
      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      const secondOpen = pickerSurface()!;
      expect(within(secondOpen).getByRole('radio', { name: 'High' }).getAttribute('aria-checked')).toBe('true');
      fireEvent.keyDown(secondOpen, { key: 'ArrowUp' });
      expect(within(secondOpen).getByRole('radio', { name: 'Extra High' }).getAttribute('aria-checked')).toBe('true');
      fireEvent.keyDown(secondOpen, { key: 'Enter' });
      await waitFor(() => expect(pickerSurface()).toBeNull());
      expect(onPatch).toHaveBeenNthCalledWith(2, { model: 'gemini-4-neon' });
      expect(pickerTrigger().textContent).toContain('Extra High');

      // Reopen on Neon -> ArrowDown x2 to incompatible Gemini 4 Basic + Enter: clears reasoning_effort.
      fireEvent.keyDown(window, { code: 'Slash', key: '/', metaKey: true });
      await waitFor(() => expect(pickerSurface()).not.toBeNull());
      const thirdOpen = pickerSurface()!;
      fireEvent.keyDown(thirdOpen, { key: 'ArrowDown' });
      fireEvent.keyDown(thirdOpen, { key: 'ArrowDown' });
      fireEvent.keyDown(thirdOpen, { key: 'Enter' });
      await waitFor(() => expect(pickerSurface()).toBeNull());
      expect(onPatch).toHaveBeenNthCalledWith(3, { model: 'gemini-basic', reasoning_effort: null });
    } finally {
      catalogEffortMenus = undefined;
    }
  });
});
