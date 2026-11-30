/* @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const terminalMocks = vi.hoisted(() => ({
  focus: vi.fn(),
  open: vi.fn(),
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80;
    rows = 24;
    options: Record<string, unknown> = {};
    loadAddon() {}
    attachCustomKeyEventHandler() {}
    open(container: HTMLElement) {
      terminalMocks.open(container);
    }
    onData() {
      return { dispose() {} };
    }
    write() {}
    paste() {}
    focus() {
      terminalMocks.focus();
    }
    dispose() {}
  },
}));
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} } }));
vi.mock('@xterm/addon-search', () => ({
  SearchAddon: class {
    onDidChangeResults() {
      return { dispose() {} };
    }
    clearDecorations() {}
  },
}));
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }));
vi.mock('@xterm/xterm/css/xterm.css', () => ({}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('@/lib/remoteAuth', () => ({
  REMOTE_AUTH_STATE_EVENT: 'avibe:test:remote-auth-state',
  reportRemoteAuthorizationState: vi.fn(),
}));

import { TerminalView } from './TerminalView';

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  readyState = FakeWebSocket.CONNECTING;
  binaryType = '';
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  send() {}
  close() {
    this.readyState = 3;
  }
}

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
  terminalMocks.focus.mockReset();
  terminalMocks.open.mockReset();
  setNativeAppWindow(true);
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  cleanup();
  setNativeAppWindow(false);
  vi.unstubAllGlobals();
});

describe('TerminalView native app window focus', () => {
  it('focuses the terminal once opened in a Desktop app window', () => {
    render(<TerminalView sessionId="term-1" />);

    expect(terminalMocks.open).toHaveBeenCalledTimes(1);
    expect(terminalMocks.focus).toHaveBeenCalledTimes(1);
  });

  it('refocuses the terminal when the window regains focus with nothing focused', () => {
    const { unmount } = render(<TerminalView sessionId="term-1" />);
    expect(terminalMocks.focus).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(document.body);

    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).toHaveBeenCalledTimes(2);

    unmount();
    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).toHaveBeenCalledTimes(2);
  });

  it('does not steal focus from an active input or button', () => {
    const { container } = render(
      <div>
        <input aria-label="search" />
        <button type="button">Esc</button>
        <TerminalView sessionId="term-1" />
      </div>,
    );
    expect(terminalMocks.focus).toHaveBeenCalledTimes(1);

    const input = container.querySelector('input')!;
    input.focus();
    expect(document.activeElement).toBe(input);

    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(input);

    const button = container.querySelector('button')!;
    button.focus();
    expect(document.activeElement).toBe(button);

    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(button);
  });

  it('does not focus an inactive tab', () => {
    render(<TerminalView sessionId="term-bg" active={false} />);

    expect(terminalMocks.open).toHaveBeenCalledTimes(1);
    expect(terminalMocks.focus).not.toHaveBeenCalled();

    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).not.toHaveBeenCalled();
  });

  it('does not auto-focus outside a Desktop native app window', () => {
    setNativeAppWindow(false);
    render(<TerminalView sessionId="term-web" />);

    expect(terminalMocks.open).toHaveBeenCalledTimes(1);
    expect(terminalMocks.focus).not.toHaveBeenCalled();

    window.dispatchEvent(new Event('focus'));
    expect(terminalMocks.focus).not.toHaveBeenCalled();
  });
});
