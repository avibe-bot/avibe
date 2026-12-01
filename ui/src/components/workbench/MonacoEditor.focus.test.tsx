/* @vitest-environment jsdom */

import { useEffect } from 'react';
import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const editorMocks = vi.hoisted(() => ({
  focus: vi.fn(),
}));

vi.mock('monaco-editor/editor/editor.worker?worker', () => ({ default: class {} }));
vi.mock('monaco-editor/language/json/json.worker?worker', () => ({ default: class {} }));
vi.mock('monaco-editor/language/typescript/ts.worker?worker', () => ({ default: class {} }));
vi.mock('monaco-editor/language/css/css.worker?worker', () => ({ default: class {} }));
vi.mock('monaco-editor/language/html/html.worker?worker', () => ({ default: class {} }));
vi.mock('monaco-editor', () => ({
  KeyMod: { CtrlCmd: 2048 },
  KeyCode: { KeyS: 49 },
  editor: { defineTheme: vi.fn() },
  typescript: {
    typescriptDefaults: { setDiagnosticsOptions: vi.fn() },
    javascriptDefaults: { setDiagnosticsOptions: vi.fn() },
  },
}));
vi.mock('@monaco-editor/react', () => ({
  loader: { config: vi.fn() },
  DiffEditor: () => <div data-testid="monaco-diff" />,
  Editor: ({ onMount }: { onMount?: (editor: unknown) => void }) => {
    useEffect(() => {
      onMount?.({
        updateOptions: vi.fn(),
        addCommand: vi.fn(),
        getPosition: () => ({ lineNumber: 1, column: 1 }),
        getModel: () => ({ getOptions: () => ({ insertSpaces: true, tabSize: 2 }) }),
        onDidChangeCursorPosition: vi.fn(),
        onDidChangeModelOptions: vi.fn(),
        revealRangeInCenter: vi.fn(),
        setSelection: vi.fn(),
        focus: editorMocks.focus,
      });
    }, []);
    return <div data-testid="monaco-editor" />;
  },
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import MonacoEditor from './MonacoEditor';

const setNativeAppWindow = (enabled: boolean) => {
  if (enabled) {
    Object.defineProperty(window, '__AVIBE_NATIVE_APP_WINDOW__', {
      configurable: true,
      value: true,
    });
  } else {
    Reflect.deleteProperty(window, '__AVIBE_NATIVE_APP_WINDOW__');
  }
};

beforeEach(() => {
  editorMocks.focus.mockReset();
  setNativeAppWindow(true);
});

afterEach(() => {
  cleanup();
  setNativeAppWindow(false);
});

describe('MonacoEditor native app window focus', () => {
  it('focuses the editor once mounted in a Desktop app window', () => {
    render(<MonacoEditor value="hello" />);

    expect(editorMocks.focus).toHaveBeenCalledTimes(1);
  });

  it('refocuses the editor when the window regains focus with nothing focused', () => {
    const { unmount } = render(<MonacoEditor value="hello" />);
    expect(editorMocks.focus).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(document.body);

    window.dispatchEvent(new Event('focus'));
    expect(editorMocks.focus).toHaveBeenCalledTimes(2);

    unmount();
    window.dispatchEvent(new Event('focus'));
    expect(editorMocks.focus).toHaveBeenCalledTimes(2);
  });

  it('does not steal focus from an active input', () => {
    const { container } = render(
      <div>
        <input aria-label="find" />
        <MonacoEditor value="hello" />
      </div>,
    );
    expect(editorMocks.focus).toHaveBeenCalledTimes(1);

    const input = container.querySelector('input')!;
    input.focus();
    expect(document.activeElement).toBe(input);

    window.dispatchEvent(new Event('focus'));
    expect(editorMocks.focus).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(input);
  });

  it('does not focus an inactive editor', () => {
    render(<MonacoEditor value="hello" active={false} />);

    expect(editorMocks.focus).not.toHaveBeenCalled();

    window.dispatchEvent(new Event('focus'));
    expect(editorMocks.focus).not.toHaveBeenCalled();
  });

  it('does not auto-focus outside a Desktop native app window', () => {
    setNativeAppWindow(false);
    render(<MonacoEditor value="hello" />);

    expect(editorMocks.focus).not.toHaveBeenCalled();

    window.dispatchEvent(new Event('focus'));
    expect(editorMocks.focus).not.toHaveBeenCalled();
  });
});
