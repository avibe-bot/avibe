import { createInstance } from 'i18next';
import { describe, expect, it, vi } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';

import {
  ACTION_SHORTCUTS_STORAGE_KEY,
  actionShortcutMatches,
  defaultActionShortcuts,
  formatActionShortcut,
  isPlainEscape,
  isReservedActionShortcut,
  readActionShortcuts,
  shortcutFromKeyboardEvent,
  writeActionShortcuts,
} from './actionShortcuts';

const i18n = createInstance();
void i18n.init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});
const enT = i18n.getFixedT('en');
const zhT = i18n.getFixedT('zh');

const chord = (overrides: Partial<KeyboardEvent> = {}) => ({
  code: 'KeyZ',
  key: 'z',
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
  ...overrides,
}) as KeyboardEvent;

describe('action shortcuts', () => {
  it('ships the requested defaults with platform-specific modifier names', () => {
    const macDefaults = defaultActionShortcuts(true);
    const linuxDefaults = defaultActionShortcuts(false);

    expect(macDefaults.voiceInput).toMatchObject({ code: 'KeyZ', altKey: true });
    expect(macDefaults.showPageAnnotation).toMatchObject({ code: 'KeyX', altKey: true });
    expect(macDefaults.switchModel).toEqual({
      code: 'Slash',
      altKey: false,
      ctrlKey: false,
      metaKey: true,
      shiftKey: false,
    });
    expect(linuxDefaults.switchModel).toEqual({
      code: 'Slash',
      altKey: false,
      ctrlKey: true,
      metaKey: false,
      shiftKey: false,
    });
    expect(formatActionShortcut(macDefaults.voiceInput, enT, true)).toBe('Option+Z');
    expect(formatActionShortcut(linuxDefaults.showPageAnnotation, enT, false)).toBe('Alt+X');
    expect(formatActionShortcut(macDefaults.switchModel, enT, true)).toBe('Command+/');
    expect(formatActionShortcut(linuxDefaults.switchModel, enT, false)).toBe('Ctrl+/');
    expect(actionShortcutMatches(chord({ code: 'Slash', key: '/', metaKey: true }), macDefaults.switchModel)).toBe(true);
    expect(actionShortcutMatches(chord({ code: 'Slash', key: '/', ctrlKey: true }), macDefaults.switchModel)).toBe(false);
    expect(actionShortcutMatches(chord({ code: 'Slash', key: '/', ctrlKey: true }), linuxDefaults.switchModel)).toBe(true);
    expect(actionShortcutMatches(chord({ code: 'Slash', key: '/', ctrlKey: true, shiftKey: true }), linuxDefaults.switchModel)).toBe(false);
  });

  it('captures only modified non-modifier keys and matches the exact physical chord', () => {
    expect(shortcutFromKeyboardEvent(chord({ code: 'KeyV', altKey: true }))).toEqual({
      code: 'KeyV',
      altKey: true,
      ctrlKey: false,
      metaKey: false,
      shiftKey: false,
    });
    expect(shortcutFromKeyboardEvent(chord({ code: 'KeyV' }))).toBeNull();
    expect(shortcutFromKeyboardEvent(chord({ code: 'KeyV', shiftKey: true }))).toBeNull();
    expect(shortcutFromKeyboardEvent(chord({ code: 'AltLeft', key: 'Alt', altKey: true }))).toBeNull();

    const shortcut = shortcutFromKeyboardEvent(chord({ code: 'KeyV', altKey: true }))!;
    expect(actionShortcutMatches(chord({ code: 'KeyV', altKey: true }), shortcut)).toBe(true);
    expect(actionShortcutMatches(chord({ code: 'KeyV', altKey: true, shiftKey: true }), shortcut)).toBe(false);
  });

  it('never captures or matches AltGraph text entry as a Ctrl+Alt action', () => {
    const ctrlAlt = shortcutFromKeyboardEvent(chord({
      code: 'KeyQ',
      altKey: true,
      ctrlKey: true,
    }))!;
    const altGraph = chord({
      code: 'KeyQ',
      key: '@',
      altKey: true,
      ctrlKey: true,
      getModifierState: (modifier: string) => modifier === 'AltGraph',
    });

    expect(shortcutFromKeyboardEvent(altGraph)).toBeNull();
    expect(actionShortcutMatches(altGraph, ctrlAlt)).toBe(false);
  });

  it('localizes generated key names without changing platform modifier names', () => {
    const numpad = shortcutFromKeyboardEvent(chord({ code: 'Numpad1', key: '1', altKey: true }))!;
    const pageDown = shortcutFromKeyboardEvent(chord({ code: 'PageDown', key: 'PageDown', ctrlKey: true }))!;

    expect(formatActionShortcut(numpad, enT, false)).toBe('Alt+Numpad 1');
    expect(formatActionShortcut(numpad, zhT, false)).toBe('Alt+数字键盘 1');
    expect(formatActionShortcut(pageDown, enT, false)).toBe('Ctrl+Page Down');
    expect(formatActionShortcut(pageDown, zhT, false)).toBe('Ctrl+下一页');
  });

  it('keeps plain Escape separate from modified user shortcuts', () => {
    expect(isPlainEscape(chord({ code: 'Escape', key: 'Escape' }))).toBe(true);
    expect(isPlainEscape(chord({ code: 'Escape', key: 'Escape', altKey: true }))).toBe(false);
  });

  it('reserves only chords owned by the same action surface', () => {
    const enter = shortcutFromKeyboardEvent(chord({ code: 'Enter', key: 'Enter', ctrlKey: true }))!;
    const windowClose = shortcutFromKeyboardEvent(chord({ code: 'KeyW', altKey: true }))!;
    const dockLaunch = shortcutFromKeyboardEvent(chord({ code: 'Digit1', altKey: true }))!;
    expect(isReservedActionShortcut('voiceInput', enter)).toBe(true);
    expect(isReservedActionShortcut('switchModel', enter)).toBe(true);
    expect(isReservedActionShortcut('switchModel', shortcutFromKeyboardEvent(chord({ code: 'Enter', key: 'Enter', ctrlKey: true, shiftKey: true }))!)).toBe(false);
    expect(isReservedActionShortcut('showPageAnnotation', enter)).toBe(false);
    expect(isReservedActionShortcut('showPageAnnotation', windowClose)).toBe(false);
    expect(isReservedActionShortcut('showPageAnnotation', dockLaunch)).toBe(false);
    expect(isReservedActionShortcut('voiceInput', windowClose)).toBe(false);
    expect(isReservedActionShortcut('voiceInput', shortcutFromKeyboardEvent(chord({ code: 'KeyK', metaKey: true }))!)).toBe(false);
    expect(isReservedActionShortcut('voiceInput', shortcutFromKeyboardEvent(chord({ code: 'KeyD', ctrlKey: true, shiftKey: true }))!)).toBe(false);
    expect(isReservedActionShortcut('voiceInput', shortcutFromKeyboardEvent(chord({ code: 'KeyL', ctrlKey: true }))!)).toBe(false);
  });

  it('persists valid settings, reports write failures, and rejects malformed storage', () => {
    const setItem = vi.fn();
    const custom = defaultActionShortcuts();
    custom.voiceInput.code = 'KeyV';

    expect(writeActionShortcuts(custom, { setItem })).toBe(true);
    expect(setItem).toHaveBeenCalledWith(ACTION_SHORTCUTS_STORAGE_KEY, JSON.stringify(custom));
    expect(writeActionShortcuts(custom, { setItem: () => { throw new Error('blocked'); } })).toBe(false);
    expect(readActionShortcuts({ getItem: () => JSON.stringify(custom) })).toEqual(custom);
    expect(readActionShortcuts({ getItem: () => '{broken' })).toEqual(defaultActionShortcuts());
    expect(readActionShortcuts({
      getItem: () => JSON.stringify({
        voiceInput: custom.showPageAnnotation,
        showPageAnnotation: custom.showPageAnnotation,
      }),
    })).toEqual(defaultActionShortcuts());
    // Existing v1 storage without switchModel keeps saved shortcuts and adds the platform default.
    expect(readActionShortcuts({
      getItem: () => JSON.stringify({
        voiceInput: custom.voiceInput,
        showPageAnnotation: custom.showPageAnnotation,
      }),
    })).toEqual({
      voiceInput: custom.voiceInput,
      showPageAnnotation: custom.showPageAnnotation,
      switchModel: defaultActionShortcuts().switchModel,
    });
    // Existing v1 storage where voiceInput already used the new switchModel default
    // preserves both saved shortcuts and picks a non-conflicting switchModel fallback.
    const defaultSwitch = defaultActionShortcuts().switchModel;
    const upgraded = readActionShortcuts({
      getItem: () => JSON.stringify({
        voiceInput: defaultSwitch,
        showPageAnnotation: custom.showPageAnnotation,
      }),
    });
    expect(upgraded.voiceInput).toEqual(defaultSwitch);
    expect(upgraded.showPageAnnotation).toEqual(custom.showPageAnnotation);
    expect(upgraded.switchModel).not.toEqual(defaultSwitch);
    expect(upgraded.switchModel).not.toEqual(custom.showPageAnnotation);
    // Collisions when switchModel was explicitly stored fall back cleanly to defaults.
    expect(readActionShortcuts({
      getItem: () => JSON.stringify({
        voiceInput: custom.voiceInput,
        showPageAnnotation: custom.showPageAnnotation,
        switchModel: custom.voiceInput,
      }),
    })).toEqual(defaultActionShortcuts());
  });
});
