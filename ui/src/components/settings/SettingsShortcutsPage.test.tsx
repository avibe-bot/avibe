/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import type { DesktopPetSettings } from '../../lib/desktopShell';
import { defaultActionShortcuts, readActionShortcuts, writeActionShortcuts } from '../../lib/actionShortcuts';
import { useDesktopPetSettings } from '../../lib/useDesktopPetSettings';
import { SettingsShortcutsPage } from './SettingsShortcutsPage';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const renderPage = () => render(
  <I18nextProvider i18n={i18n}>
    <SettingsShortcutsPage />
  </I18nextProvider>,
);

const nativePetState = (): DesktopPetSettings => ({
  enabled: true,
  voice_shortcut: 'Control+Alt+Space',
  toggle_shortcut: 'Control+Alt+KeyM',
  voice_mode: 'hold',
  errors: [],
});

const installDesktopPet = (state = nativePetState()) => {
  Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
  Object.defineProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__', { configurable: true, value: true });
  let current = { ...state };
  const invoke = vi.fn(async (command: string, args?: Record<string, unknown>) => {
    if (command === 'pet_settings') return current;
    if (command === 'pet_set_shortcut') {
      current = {
        ...current,
        [args?.target === 'voice' ? 'voice_shortcut' : 'toggle_shortcut']: args?.shortcut,
      };
      return current;
    }
    if (command === 'pet_reset_shortcuts') {
      current = { ...current, voice_shortcut: navigator.platform === 'MacIntel' ? 'Alt+Shift+Space' : 'Control+Alt+Space', toggle_shortcut: 'Control+Alt+KeyM', voice_mode: 'hold', errors: [] };
      return current;
    }
    if (command === 'pet_set_voice_mode') {
      current = { ...current, voice_mode: args?.mode as 'hold' | 'toggle' };
      return current;
    }
    if (command === 'pet_set_enabled') {
      current = { ...current, enabled: Boolean(args?.enabled) };
      return current;
    }
    return current;
  });
  Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke } });
  return { invoke, state: () => current };
};

beforeEach(() => {
  window.localStorage.clear();
  Object.defineProperty(navigator, 'platform', { configurable: true, value: 'Linux x86_64' });
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__');
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__');
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__');
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__');
  Reflect.deleteProperty(window, 'avibeNative');
});

describe('SettingsShortcutsPage', () => {
  it('reports existing Mini digit ownership without migrating the saved bindings', async () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    const saved = { ...nativePetState(), enabled: false, toggle_shortcut: 'Super+Digit3', voice_shortcut: 'Super+Digit4' };
    const pet = installDesktopPet(saved);
    renderPage();
    expect(await screen.findByText('⌘3 is already used by a Desktop Mini shortcut.')).toBeTruthy();
    expect(screen.queryByText('⌘4 is already used by a Desktop Mini shortcut.')).toBeNull();
    expect(pet.state()).toEqual(saved);
    expect(pet.invoke.mock.calls.every(([command]) => command === 'pet_settings')).toBe(true);
    act(() => window.dispatchEvent(new CustomEvent('avibe:desktop-pet-settings', {
      detail: { ...saved, enabled: true },
    })));
    expect(screen.getByText('⌘4 is already used by a Desktop Mini shortcut.')).toBeTruthy();
    expect(pet.state()).toEqual(saved);
  });

  it.each(['Web', 'iOS'])('hides Desktop built-ins in %s even with an Apple platform', (host) => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    if (host === 'iOS') {
      Object.defineProperty(window, 'avibeNative', { configurable: true, value: {
        contract: 1, platform: 'ios', shellVersion: 'test', capabilities: {},
        call: vi.fn(), on: () => () => {},
      } });
    }
    renderPage();
    expect(screen.queryByText('Built-in shortcuts')).toBeNull();
    expect(screen.queryByText('⌘1–⌘9')).toBeNull();
    expect(screen.queryByText('Switch Bot')).toBeNull();
    expect(screen.getByRole('button', { name: 'Change Chat voice input shortcut' })).toBeTruthy();
  });

  it('lists built-ins only on Desktop and rejects Bot chords for both action and native controls', async () => {
    const web = renderPage();
    expect(screen.queryByText('Built-in shortcuts')).toBeNull();
    web.unmount();
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    const pet = installDesktopPet();
    renderPage();
    expect(screen.getByText('Built-in shortcuts')).toBeTruthy();
    expect(screen.getByText('⌘1–⌘9')).toBeTruthy();
    expect(screen.getByText('⌥1–⌥9')).toBeTruthy();
    expect(screen.getByText('⇧⌘D')).toBeTruthy();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });
    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'Digit1', key: '1', metaKey: true });
    expect(screen.getByRole('alert').textContent).toBe('This shortcut is already used by Avibe.');
    expect(readActionShortcuts().voiceInput.code).toBe('KeyZ');
    const native = await screen.findByRole('button', { name: 'Change Voice conversation shortcut' });
    fireEvent.click(native);
    fireEvent.keyDown(native, { code: 'Digit2', key: '2', metaKey: true });
    expect(screen.getByRole('alert').textContent).toBe('This shortcut is already used by Avibe.');
    expect(pet.invoke.mock.calls.some(([command]) => command === 'pet_set_shortcut')).toBe(false);
  });

  it('records a new chord and restores both defaults', () => {
    renderPage();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyV', key: 'v', altKey: true });
    expect(readActionShortcuts().voiceInput).toMatchObject({ code: 'KeyV', altKey: true });
    expect(voice.textContent).toContain('Alt+V');

    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
    expect(readActionShortcuts()).toMatchObject({
      voiceInput: { code: 'KeyZ', altKey: true },
      switchModel: { code: 'Slash', ctrlKey: true, metaKey: false },
      showPageAnnotation: { code: 'KeyX', altKey: true },
    });
  });

  it('customizes switchModel, enforces conflicts and reservations, and resets to default', () => {
    renderPage();
    const switchModel = screen.getByRole('button', { name: 'Change Switch conversation model shortcut' });
    expect(switchModel.textContent).toContain('Ctrl+/');

    fireEvent.click(switchModel);
    // Rejects composer-owned non-Shift Enter and collisions with other action shortcuts.
    fireEvent.keyDown(switchModel, { code: 'Enter', key: 'Enter', ctrlKey: true });
    expect(screen.getByRole('alert').textContent).toBe('This shortcut is already used by Avibe.');

    fireEvent.keyDown(switchModel, { code: 'KeyZ', key: 'z', altKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Chat voice input.');

    // Accepts a non-conflicting modified chord.
    fireEvent.keyDown(switchModel, { code: 'KeyM', key: 'm', altKey: true });
    expect(readActionShortcuts().switchModel).toMatchObject({ code: 'KeyM', altKey: true, ctrlKey: false, metaKey: false });
    expect(switchModel.textContent).toContain('Alt+M');

    // Another action cannot collide with the customized switchModel chord.
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });
    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyM', key: 'm', altKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Switch conversation model.');

    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
    expect(readActionShortcuts().switchModel).toMatchObject({ code: 'Slash', ctrlKey: true, metaKey: false });
    expect(switchModel.textContent).toContain('Ctrl+/');
  });

  it('uses Apple modifier names on macOS', () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    renderPage();

    expect(screen.getByRole('button', { name: 'Change Chat voice input shortcut' }).textContent)
      .toContain('Option+Z');
    expect(screen.getByRole('button', { name: 'Change Switch conversation model shortcut' }).textContent)
      .toContain('Command+/');
    expect(screen.getByRole('button', { name: 'Change Show Page annotation mode shortcut' }).textContent)
      .toContain('Option+X');
  });

  it('rejects modifierless, conflicting, AltGraph, and composer-owned chords', () => {
    renderPage();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyV' });
    expect(screen.getByRole('alert').textContent).toBe('Include Option, Alt, Command, or Control.');

    const altGraph = new KeyboardEvent('keydown', {
      bubbles: true,
      code: 'KeyQ',
      key: '@',
      altKey: true,
      ctrlKey: true,
    });
    Object.defineProperty(altGraph, 'getModifierState', {
      value: (modifier: string) => modifier === 'AltGraph',
    });
    fireEvent(voice, altGraph);
    expect(screen.getByRole('alert').textContent).toBe('This shortcut is already used by Avibe.');

    fireEvent.keyDown(voice, { code: 'Enter', key: 'Enter', ctrlKey: true });
    expect(screen.getByRole('alert').textContent).toBe('This shortcut is already used by Avibe.');

    fireEvent.keyDown(voice, { code: 'KeyX', altKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Show Page annotation mode.');
    expect(readActionShortcuts().voiceInput.code).toBe('KeyZ');
  });

  it('allows shell chords because the focused action surface owns them first', () => {
    renderPage();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyK', key: 'k', metaKey: true });

    expect(readActionShortcuts().voiceInput).toMatchObject({ code: 'KeyK', metaKey: true });
  });

  it('keeps capture active and reports a failed customization write', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
    renderPage();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyV', key: 'v', altKey: true });

    expect(screen.getByRole('alert').textContent).toBe("Couldn't save the shortcut in this browser.");
    expect(voice.getAttribute('aria-pressed')).toBe('true');
    expect(readActionShortcuts()).toEqual(defaultActionShortcuts());
  });

  it('reports a failed reset without pretending the shortcut changed', () => {
    const custom = defaultActionShortcuts();
    custom.voiceInput.code = 'KeyV';
    writeActionShortcuts(custom);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
    renderPage();

    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));

    expect(screen.getByRole('alert').textContent).toBe("Couldn't save the shortcut in this browser.");
    expect(readActionShortcuts().voiceInput.code).toBe('KeyV');
  });

  it('allows modified Escape while plain Escape cancels capture', () => {
    renderPage();
    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'Escape', key: 'Escape', altKey: true });
    expect(readActionShortcuts().voiceInput).toMatchObject({ code: 'Escape', altKey: true });
    expect(voice.textContent).toContain('Alt+Esc');

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'Escape', key: 'Escape' });
    expect(voice.getAttribute('aria-pressed')).toBe('false');
  });

  it.each(['browser', 'older-shell'] as const)('hides Desktop Mini controls in %s', (surface) => {
    if (surface === 'older-shell') {
      Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    }
    renderPage();
    expect(screen.queryByText('Desktop Mini')).toBeNull();
  });

  it('hides Desktop Mini without error when the first native read is refused (remote window)', async () => {
    const custom = defaultActionShortcuts();
    custom.voiceInput.code = 'KeyV';
    writeActionShortcuts(custom);

    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__', { configurable: true, value: true });
    const invoke = vi.fn(async () => {
      throw new Error('This command is only available to the Avibe Workbench.');
    });
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke } });

    renderPage();
    await waitFor(() => expect(invoke).toHaveBeenCalledWith('pet_settings'));
    const resetButton = await waitFor(() => {
      const button = screen.getByRole('button', { name: 'Restore defaults' });
      expect(button.hasAttribute('disabled')).toBe(false);
      return button;
    });

    expect(screen.queryByText('Desktop Mini')).toBeNull();
    expect(screen.queryByText(en.settings.shortcuts.loading)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();

    // Stray native events after refusal must not re-enable Desktop Mini in this window.
    act(() => window.dispatchEvent(new CustomEvent('avibe:desktop-pet-settings', {
      detail: nativePetState(),
    })));
    expect(screen.queryByText('Desktop Mini')).toBeNull();

    // Restore defaults still resets browser shortcuts without invoking native pet reset.
    fireEvent.click(resetButton);
    expect(readActionShortcuts()).toEqual(defaultActionShortcuts());
    expect(invoke).not.toHaveBeenCalledWith('pet_reset_shortcuts');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('keeps Desktop Mini hidden and Restore defaults disabled while the first read is in flight', async () => {
    let resolveRead!: (state: DesktopPetSettings) => void;
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__', { configurable: true, value: true });
    const invoke = vi.fn(() => new Promise<DesktopPetSettings>((resolve) => {
      resolveRead = resolve;
    }));
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke } });

    renderPage();
    expect(invoke).toHaveBeenCalledWith('pet_settings');
    expect(screen.queryByText('Desktop Mini')).toBeNull();
    expect(screen.queryByText(en.settings.shortcuts.loading)).toBeNull();
    expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(true);
    expect(screen.queryByRole('alert')).toBeNull();

    await act(async () => {
      resolveRead(nativePetState());
    });

    expect(await screen.findByText('Desktop Mini')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(false);
    expect(screen.getByRole('button', { name: 'Change Voice conversation shortcut' }).textContent)
      .toContain('Ctrl+Alt+Space');
  });

  it('drops cached local Desktop Mini state when swapped to a refusing remote invoke', async () => {
    installDesktopPet();
    const localView = renderPage();
    expect(await screen.findByText('Desktop Mini')).toBeTruthy();
    localView.unmount();

    let rejectRemote!: (error: Error) => void;
    const remoteInvoke = vi.fn(() => new Promise<DesktopPetSettings>((_, reject) => {
      rejectRemote = reject;
    }));
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke: remoteInvoke } });

    renderPage();
    expect(remoteInvoke).toHaveBeenCalledWith('pet_settings');
    expect(screen.queryByText('Desktop Mini')).toBeNull();
    expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(true);

    await act(async () => {
      rejectRemote(new Error('This command is only available to the Avibe Workbench.'));
    });

    expect(screen.queryByText('Desktop Mini')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(false);
  });

  it('keeps applying tray events in an earlier subscriber after a second mount supersedes its first read', async () => {
    let resolveFirst!: (state: DesktopPetSettings) => void;
    let resolveSecond!: (state: DesktopPetSettings) => void;
    let calls = 0;
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__', { configurable: true, value: true });
    const invoke = vi.fn(() => {
      calls += 1;
      return new Promise<DesktopPetSettings>((resolve) => {
        if (calls === 1) resolveFirst = resolve;
        else resolveSecond = resolve;
      });
    });
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke } });

    function Companion() {
      const pet = useDesktopPetSettings();
      return <output data-testid="companion-voice">{pet.state?.voice_shortcut ?? ''}</output>;
    }

    const first = render(<Companion />);
    expect(invoke).toHaveBeenCalledTimes(1);

    // Second mount supersedes the first read before it settles, resolves, then unmounts.
    const second = renderPage();
    expect(invoke).toHaveBeenCalledTimes(2);
    await act(async () => {
      resolveSecond(nativePetState());
    });
    expect(await screen.findByText('Desktop Mini')).toBeTruthy();
    expect(first.getByTestId('companion-voice').textContent).toBe('Control+Alt+Space');
    second.unmount();

    // Late resolution of the superseded read is ignored; tray events still apply.
    await act(async () => {
      resolveFirst({ ...nativePetState(), voice_shortcut: 'Alt+Shift+KeyA' });
    });
    expect(first.getByTestId('companion-voice').textContent).toBe('Control+Alt+Space');

    act(() => window.dispatchEvent(new CustomEvent('avibe:desktop-pet-settings', {
      detail: { ...nativePetState(), voice_shortcut: 'Alt+Shift+KeyZ' },
    })));
    expect(first.getByTestId('companion-voice').textContent).toBe('Alt+Shift+KeyZ');
  });

  it('loads Desktop Mini controls only when the shell grants the settings capability', async () => {
    const native = installDesktopPet();
    renderPage();

    expect(await screen.findByText('Desktop Mini')).toBeTruthy();
    expect(native.invoke).toHaveBeenCalledWith('pet_settings');
    expect(screen.getByRole('button', { name: 'Change Voice conversation shortcut' }).textContent)
      .toContain('Ctrl+Alt+Space');
  });

  it('captures global shortcuts and rejects collisions with the other shortcut and Alt+Z', async () => {
    installDesktopPet();
    renderPage();
    await screen.findByText('Desktop Mini');
    const voice = screen.getByRole('button', { name: 'Change Voice conversation shortcut' });

    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyM', key: 'm', ctrlKey: true, altKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Show or hide Desktop Mini.');

    fireEvent.keyDown(voice, { code: 'KeyZ', key: 'z', altKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Chat voice input.');

    fireEvent.keyDown(voice, { code: 'Slash', key: '/', ctrlKey: true });
    expect(screen.getByRole('alert').textContent).toBe('Already used by Switch conversation model.');
  });

  it('keeps the old shortcut visible when native registration refuses a candidate', async () => {
    const native = installDesktopPet({
      ...nativePetState(),
      errors: [{ target: 'voice', shortcut: 'Control+Alt+KeyQ' }],
    });
    renderPage();
    await screen.findByText('Desktop Mini');

    const voice = screen.getByRole('button', { name: 'Change Voice conversation shortcut' });
    expect(voice.textContent).toContain('Ctrl+Alt+Space');
    expect(screen.getByRole('alert').textContent)
      .toContain("Couldn't register Ctrl+Alt+Q. It may be used by another app.");
    expect(native.state().voice_shortcut).toBe('Control+Alt+Space');
  });

  it('displays both independently refused lifecycle shortcuts on their own rows', async () => {
    installDesktopPet({
      ...nativePetState(),
      errors: [
        { target: 'toggle', shortcut: 'Control+Alt+KeyM' },
        { target: 'voice', shortcut: 'Control+Alt+Space' },
      ],
    });
    renderPage();
    await screen.findByText('Desktop Mini');
    expect(screen.getAllByRole('alert').map((alert) => alert.textContent)).toEqual([
      "Couldn't register Ctrl+Alt+Space. It may be used by another app.",
      "Couldn't register Ctrl+Alt+M. It may be used by another app.",
    ]);
    // Lifecycle retry can recover just one action; the other stays visible.
    act(() => window.dispatchEvent(new CustomEvent('avibe:desktop-pet-settings', {
      detail: { ...nativePetState(), errors: [{ target: 'toggle', shortcut: 'Control+Alt+KeyM' }] },
    })));
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(1));
    expect(screen.getByRole('alert').textContent).toContain('Ctrl+Alt+M');
  });

  it('persists the voice mode and resets native and browser shortcuts together', async () => {
    const native = installDesktopPet();
    renderPage();
    await screen.findByText('Desktop Mini');

    const mode = screen.getByRole('combobox', { name: 'Voice shortcut mode' });
    fireEvent.change(mode, { target: { value: 'toggle' } });
    await waitFor(() => expect(native.state().voice_mode).toBe('toggle'));

    const voice = screen.getByRole('button', { name: 'Change Chat voice input shortcut' });
    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyV', key: 'v', altKey: true });
    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
    await waitFor(() => expect(native.state()).toMatchObject({
      voice_shortcut: 'Control+Alt+Space',
      toggle_shortcut: 'Control+Alt+KeyM',
      voice_mode: 'hold',
    }));
    expect(readActionShortcuts()).toEqual(defaultActionShortcuts());
  });
  it.each([
    ['MacIntel', 'Alt+Shift+Space', 'Option+Shift+Space'],
    ['Win32', 'Control+Alt+Space', 'Ctrl+Alt+Space'],
  ])('restores the native platform defaults as one pair on %s', async (platform, voiceDefault, label) => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: platform });
    const native = installDesktopPet({ ...nativePetState(), voice_shortcut: 'Control+Alt+KeyM', toggle_shortcut: voiceDefault, voice_mode: 'toggle' });
    renderPage();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith('pet_reset_shortcuts'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Change Voice conversation shortcut' }).textContent).toContain(label));
    expect(native.state()).toMatchObject({ voice_shortcut: voiceDefault, toggle_shortcut: 'Control+Alt+KeyM', voice_mode: 'hold' });
    expect(native.invoke.mock.calls.some(([command]) => command === 'pet_set_shortcut')).toBe(false);
  });

  it.each(['capture', 'mode', 'reset'] as const)('shows a native %s save rejection and preserves settings', async (kind) => {
    const native = installDesktopPet();
    renderPage();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(false));
    native.invoke.mockRejectedValueOnce(new Error('pet.json is read-only'));
    if (kind === 'capture') {
      const voice = screen.getByRole('button', { name: 'Change Voice conversation shortcut' });
      fireEvent.click(voice);
      fireEvent.keyDown(voice, { code: 'KeyQ', key: 'q', ctrlKey: true, altKey: true });
    } else if (kind === 'mode') {
      fireEvent.change(screen.getByRole('combobox', { name: 'Voice shortcut mode' }), { target: { value: 'toggle' } });
    } else {
      fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
    }
    expect((await screen.findByRole('alert')).textContent).toBe(en.settings.shortcuts.desktopSaveFailed);
    expect(native.state()).toEqual(nativePetState());
    expect(readActionShortcuts()).toEqual(defaultActionShortcuts());
  });

  it('renders a refusal returned by an actual capture attempt with the old key intact', async () => {
    const native = installDesktopPet();
    renderPage();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Restore defaults' }).hasAttribute('disabled')).toBe(false));
    native.invoke.mockResolvedValueOnce({ ...nativePetState(), errors: [{ target: 'voice', shortcut: 'Control+Alt+KeyQ' }] });
    const voice = screen.getByRole('button', { name: 'Change Voice conversation shortcut' });
    fireEvent.click(voice);
    fireEvent.keyDown(voice, { code: 'KeyQ', key: 'q', ctrlKey: true, altKey: true });
    expect((await screen.findByRole('alert')).textContent).toContain("Couldn't register Ctrl+Alt+Q");
    expect(voice.textContent).toContain('Ctrl+Alt+Space');
    expect(native.state().voice_shortcut).toBe('Control+Alt+Space');
  });

});
