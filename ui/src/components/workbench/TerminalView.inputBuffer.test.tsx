/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const terminalMocks = vi.hoisted(() => ({
  onData: null as ((data: string) => void) | null,
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80;
    rows = 24;
    options: Record<string, unknown> = {};
    loadAddon() {}
    attachCustomKeyEventHandler() {}
    open() {}
    onData(callback: (data: string) => void) {
      terminalMocks.onData = callback;
      return {
        dispose() {
          if (terminalMocks.onData === callback) terminalMocks.onData = null;
        },
      };
    }
    write() {}
    paste(data: string) {
      terminalMocks.onData?.(data);
    }
    focus() {}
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

const DEC = new TextDecoder();

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  binaryType = '';
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  send = vi.fn();

  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this);
  }

  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  frame(message: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify(message) } as MessageEvent);
  }

  error(): void {
    this.onerror?.(new Event('error'));
  }

  drop(code = 1006): void {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code } as CloseEvent);
  }

  close(): void {
    this.readyState = FakeWebSocket.CLOSED;
  }

  binaryPayloads(): Uint8Array[] {
    return this.send.mock.calls
      .map(([arg]) => arg)
      .filter((arg): arg is ArrayBufferView => ArrayBuffer.isView(arg))
      .map((view) => new Uint8Array(view.buffer, view.byteOffset, view.byteLength));
  }

  binaryStrings(): string[] {
    return this.binaryPayloads().map((bytes) => DEC.decode(bytes));
  }

  static latest(): FakeWebSocket {
    const socket = FakeWebSocket.instances.at(-1);
    if (!socket) throw new Error('no WebSocket was opened');
    return socket;
  }
}

let clipboardReadText: ReturnType<typeof vi.fn<() => Promise<string>>>;
let originalClipboard: PropertyDescriptor | undefined;

beforeEach(() => {
  terminalMocks.onData = null;
  FakeWebSocket.instances = [];
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    },
  );
  clipboardReadText = vi.fn<() => Promise<string>>().mockResolvedValue('');
  originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { readText: clipboardReadText },
  });
});

afterEach(() => {
  cleanup();
  if (originalClipboard) {
    Object.defineProperty(navigator, 'clipboard', originalClipboard);
  } else {
    Reflect.deleteProperty(navigator, 'clipboard');
  }
  vi.unstubAllGlobals();
});

describe('TerminalView initial pre-ready input buffer', () => {
  it('buffers onData before OPEN and before ready, then flushes once in order on ready', () => {
    render(<TerminalView sessionId="term-init-1" />);
    const ws = FakeWebSocket.latest();

    expect(ws.readyState).toBe(FakeWebSocket.CONNECTING);
    act(() => {
      terminalMocks.onData?.('echo ');
      terminalMocks.onData?.('K1');
    });
    expect(ws.binaryPayloads()).toHaveLength(0);

    act(() => ws.open());
    act(() => {
      terminalMocks.onData?.('one\r');
    });
    expect(ws.binaryPayloads()).toHaveLength(0);

    act(() => ws.frame({ type: 'ready', persistent: true }));
    expect(ws.binaryStrings()).toEqual(['echo K1one\r']);

    // A duplicate ready frame must not flush the held buffer a second time.
    act(() => ws.frame({ type: 'ready', persistent: true }));
    expect(ws.binaryStrings()).toEqual(['echo K1one\r']);

    // Once ready, subsequent input goes straight to the socket.
    act(() => {
      terminalMocks.onData?.('ls\r');
    });
    expect(ws.binaryStrings()).toEqual(['echo K1one\r', 'ls\r']);
  });

  it('routes pasted text and accessory key bar input through the same pre-ready buffer', async () => {
    clipboardReadText.mockResolvedValue('hello');
    render(<TerminalView sessionId="term-init-2" />);
    const ws = FakeWebSocket.latest();

    // Key bar tap while CONNECTING
    fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.tab' }));
    // Sticky Ctrl + key while CONNECTING
    fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.ctrl' }));
    act(() => {
      terminalMocks.onData?.('a');
    });

    act(() => ws.open());
    // Mobile Paste button while OPEN but not yet ready
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.paste' }));
    });
    // Typed suffix before ready
    act(() => {
      terminalMocks.onData?.('!\r');
    });

    expect(ws.binaryPayloads()).toHaveLength(0);

    act(() => ws.frame({ type: 'ready', persistent: true }));
    expect(ws.binaryStrings()).toEqual(['\t\x01hello!\r']);
  });

  it('drops buffered input and stops buffering after close, error, or exit', async () => {
    clipboardReadText.mockResolvedValue('ignored');
    const firstRender = render(<TerminalView sessionId="term-close-1" />);
    const ws1 = FakeWebSocket.latest();

    act(() => {
      terminalMocks.onData?.('before-close');
    });
    act(() => ws1.drop(1006));
    act(() => {
      terminalMocks.onData?.('after-close');
    });
    fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.esc' }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.paste' }));
    });
    expect(ws1.binaryPayloads()).toHaveLength(0);

    // Reconnecting after a drop must not buffer or replay input typed before the new socket is ready.
    act(() => {
      fireEvent.click(screen.getByRole('button', { name: /apps\.terminal\.reconnect/ }));
    });
    const ws1Reconnect = FakeWebSocket.latest();
    expect(ws1Reconnect).not.toBe(ws1);
    act(() => {
      terminalMocks.onData?.('typed-during-reconnect');
    });
    act(() => ws1Reconnect.open());
    act(() => {
      terminalMocks.onData?.('still-not-ready');
    });
    act(() => ws1Reconnect.frame({ type: 'ready', persistent: true }));
    expect(ws1Reconnect.binaryPayloads()).toHaveLength(0);
    act(() => {
      terminalMocks.onData?.('live');
    });
    expect(ws1Reconnect.binaryStrings()).toEqual(['live']);
    firstRender.unmount();

    // Error before ready clears the buffer and blocks later sends/flushes.
    const secondRender = render(<TerminalView sessionId="term-err-1" />);
    const ws2 = FakeWebSocket.latest();
    act(() => {
      terminalMocks.onData?.('before-error');
    });
    act(() => ws2.error());
    act(() => {
      terminalMocks.onData?.('after-error');
    });
    act(() => ws2.open());
    act(() => ws2.frame({ type: 'ready', persistent: false }));
    expect(ws2.binaryPayloads()).toHaveLength(0);
    secondRender.unmount();

    // Session exit clears any buffered input and prevents later sends.
    render(<TerminalView sessionId="term-exit-1" />);
    const ws3 = FakeWebSocket.latest();
    act(() => ws3.open());
    act(() => {
      terminalMocks.onData?.('before-exit');
    });
    act(() => ws3.frame({ type: 'exit', code: 0 }));
    act(() => {
      terminalMocks.onData?.('after-exit');
    });
    act(() => ws3.frame({ type: 'ready', persistent: false }));
    expect(ws3.binaryPayloads()).toHaveLength(0);
  });

  it('enforces the 4 KB pre-ready buffer cap without splitting UTF-8 or splicing trailing input', () => {
    const view1 = render(<TerminalView sessionId="term-cap-1" />);
    const ws1 = FakeWebSocket.latest();

    act(() => {
      for (let i = 0; i < 4500; i += 1) {
        terminalMocks.onData?.('a');
      }
      terminalMocks.onData?.('\r');
    });
    act(() => ws1.open());
    act(() => ws1.frame({ type: 'ready', persistent: true }));

    expect(ws1.binaryPayloads()).toHaveLength(1);
    expect(ws1.binaryPayloads()[0].byteLength).toBe(4096);
    expect(ws1.binaryStrings()[0]).toBe('a'.repeat(4096));
    view1.unmount();

    // Multi-byte UTF-8 input exceeding 4 KB truncates cleanly on a code-point boundary and drops trailing input.
    render(<TerminalView sessionId="term-cap-2" />);
    const ws2 = FakeWebSocket.latest();
    const cjk = '中'.repeat(1400); // 4200 UTF-8 bytes
    act(() => {
      terminalMocks.onData?.(cjk);
      terminalMocks.onData?.('\r');
    });
    act(() => ws2.open());
    act(() => ws2.frame({ type: 'ready', persistent: true }));

    expect(ws2.binaryPayloads()).toHaveLength(1);
    expect(ws2.binaryPayloads()[0].byteLength).toBe(4095);
    expect(ws2.binaryStrings()[0]).toBe('中'.repeat(1365));
  });

  it('clears buffered input on unmount cleanup and resets for a new sessionId', () => {
    const view = render(<TerminalView sessionId="term-clean-1" />);
    const ws1 = FakeWebSocket.latest();
    act(() => {
      terminalMocks.onData?.('stale-session-input');
    });

    // Switching to a new sessionId cleans up ws1 (dropping its buffer) and allows buffering on ws2.
    view.rerender(<TerminalView sessionId="term-clean-2" />);
    expect(ws1.onmessage).toBeNull();
    expect(ws1.binaryPayloads()).toHaveLength(0);

    const ws2 = FakeWebSocket.latest();
    expect(ws2).not.toBe(ws1);
    act(() => {
      terminalMocks.onData?.('fresh-session');
    });
    act(() => ws2.open());
    act(() => ws2.frame({ type: 'ready', persistent: true }));
    expect(ws2.binaryStrings()).toEqual(['fresh-session']);
  });

  it('discards a pending clipboard read if the terminal reconnects before it resolves', async () => {
    let resolveClipboard!: (text: string) => void;
    clipboardReadText.mockImplementation(
      () =>
        new Promise<string>((resolve) => {
          resolveClipboard = resolve;
        }),
    );

    render(<TerminalView sessionId="term-paste-race" />);
    const ws1 = FakeWebSocket.latest();
    act(() => ws1.open());
    act(() => ws1.frame({ type: 'ready', persistent: true }));

    // Trigger Paste while ws1 is live; clipboard read stays pending across drop + reconnect.
    fireEvent.click(screen.getByRole('button', { name: 'apps.terminal.keys.paste' }));

    act(() => ws1.drop(1006));
    act(() => {
      fireEvent.click(screen.getByRole('button', { name: /apps\.terminal\.reconnect/ }));
    });
    const ws2 = FakeWebSocket.latest();
    expect(ws2).not.toBe(ws1);
    act(() => ws2.open());
    act(() => ws2.frame({ type: 'ready', persistent: true }));

    await act(async () => {
      resolveClipboard('stale-clipboard-command\r');
    });

    expect(ws1.binaryPayloads()).toHaveLength(0);
    expect(ws2.binaryPayloads()).toHaveLength(0);
  });
});
