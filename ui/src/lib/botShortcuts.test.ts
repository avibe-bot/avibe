/* @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { bindBotShortcutReveal, botFromShortcut, botIndexFromShortcut, botShortcutLabel } from './botShortcuts';
import { ACTION_SHORTCUT_IDS, defaultActionShortcuts, isReservedActionShortcut, readActionShortcuts, ACTION_SHORTCUTS_STORAGE_KEY } from './actionShortcuts';
import { desktopPetOwnsBotShortcut } from './desktopPetShortcuts';

const chord = (extra: Partial<KeyboardEvent> = {}) => ({
  code: 'Digit1', metaKey: true, ctrlKey: false, shiftKey: false, altKey: false, ...extra,
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  localStorage.clear();
});

describe('Desktop Bot shortcuts', () => {
  it.each([true, false])('preserves the active Mini bindings without renumbering Bots (Apple=%s)', (apple) => {
    const modifier = apple ? 'Super' : 'Control';
    const settings = {
      enabled: true, voice_shortcut: `${modifier}+Digit3`, toggle_shortcut: `${modifier}+Digit2`,
      voice_mode: 'hold' as const, errors: [],
    };
    expect(Array.from({ length: 9 }, (_, i) => i).filter((i) => desktopPetOwnsBotShortcut(i, settings, apple))).toEqual([1, 2]);
    expect(desktopPetOwnsBotShortcut(1, { ...settings, enabled: false }, apple)).toBe(true);
    expect(desktopPetOwnsBotShortcut(2, { ...settings, enabled: false }, apple)).toBe(false);
    expect(desktopPetOwnsBotShortcut(1, { ...settings, toggle_shortcut: `${modifier}+Shift+Digit2` }, apple)).toBe(false);
    expect(desktopPetOwnsBotShortcut(1, settings, !apple)).toBe(false);
  });

  it('matches only physical digits and the exact platform modifier', () => {
    for (let n = 1; n <= 9; n++) {
      expect(botIndexFromShortcut(chord({ code: `Digit${n}` }), true)).toBe(n - 1);
      expect(botIndexFromShortcut(chord({ code: `Digit${n}`, metaKey: false, ctrlKey: true }), false)).toBe(n - 1);
      for (const extra of [{ shiftKey: true }, { altKey: true }, { ctrlKey: true }, { metaKey: false }]) {
        expect(botIndexFromShortcut(chord({ code: `Digit${n}`, ...extra }), true)).toBeNull();
      }
    }
    for (const code of ['Digit0', 'Numpad1', 'KeyA']) {
      expect(botIndexFromShortcut(chord({ code }), true)).toBeNull();
    }
    expect(botIndexFromShortcut(chord(), false)).toBeNull();
    expect(botShortcutLabel(8, true)).toBe('⌘9');
    expect(botShortcutLabel(9)).toBeUndefined();
  });

  it('maps the live Bot order without assigning numbers to other sessions', () => {
    const bots = [{ session_id: 'main' }, { session_id: 'pm' }];
    expect(botFromShortcut(bots, chord({ code: 'Digit2' }), true)).toBe(bots[1]);
    expect(botFromShortcut([...bots].reverse(), chord({ code: 'Digit2' }), true)).toBe(bots[0]);
    expect(botFromShortcut(bots, chord({ code: 'Digit9' }), true)).toBeUndefined();
  });

  it('reserves every Bot chord on Desktop for every action, including old saved bindings', () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    for (const id of ACTION_SHORTCUT_IDS) {
      expect(isReservedActionShortcut(id, chord())).toBe(false);
    }
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    for (const id of ACTION_SHORTCUT_IDS) {
      for (let n = 1; n <= 9; n++) {
        const shortcut = chord({ code: `Digit${n}` });
        expect(isReservedActionShortcut(id, shortcut)).toBe(true);
        localStorage.setItem(ACTION_SHORTCUTS_STORAGE_KEY, JSON.stringify({ ...defaultActionShortcuts(), [id]: shortcut }));
        expect(readActionShortcuts()[id]).toEqual(defaultActionShortcuts()[id]);
      }
    }
    expect(isReservedActionShortcut('voiceInput', chord({ shiftKey: true }))).toBe(false);
    expect(isReservedActionShortcut('voiceInput', chord({ code: 'Digit0' }))).toBe(false);
  });

  // Protect the user-observable 150ms boundary on both platforms, not just the
  // eventual visible state: the old 500ms timer must fail this assertion.
  it.each([true, false])('reveals at 150ms and clears on release, interruption and focus loss (Apple=%s)', (apple) => {
    vi.useFakeTimers();
    const reveal = vi.fn();
    const blocked = vi.fn(() => false);
    const unbind = bindBotShortcutReveal(window, reveal, blocked, apple);
    const modifier = { code: apple ? 'MetaLeft' : 'ControlLeft', metaKey: apple, ctrlKey: !apple };
    const down = (extra = {}) => window.dispatchEvent(new KeyboardEvent('keydown', { ...modifier, ...extra }));
    const up = () => window.dispatchEvent(new KeyboardEvent('keyup', { code: modifier.code }));
    down();
    vi.advanceTimersByTime(149);
    expect(reveal).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(reveal).toHaveBeenLastCalledWith(true);
    up();
    expect(reveal).toHaveBeenLastCalledWith(false);
    // Each interruption cancels both a pending reveal and already-shown badges.
    for (const elapsed of [149, 150]) {
      for (const cancel of [up, () => down({ code: 'KeyA' }), () => window.dispatchEvent(new Event('blur'))]) {
        down();
        vi.advanceTimersByTime(elapsed);
        cancel();
        expect(reveal).toHaveBeenLastCalledWith(false);
        reveal.mockClear();
        vi.advanceTimersByTime(150);
        expect(reveal).not.toHaveBeenCalledWith(true);
        up();
      }
    }
    down();
    blocked.mockReturnValue(true);
    vi.advanceTimersByTime(150);
    expect(reveal).toHaveBeenLastCalledWith(false);
    unbind();
    reveal.mockClear();
    down();
    vi.advanceTimersByTime(1000);
    expect(reveal).not.toHaveBeenCalled();
  });
});
