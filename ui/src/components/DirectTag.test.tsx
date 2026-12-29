/** @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import i18n from '../i18n';
import { beginRequestVia, noteRequestVia, setLiveStreamVia } from '../lib/liveStreamVia';
import type { NativeDirectPathKind } from '../lib/native';
import { DirectTag } from './DirectTag';

// The App's path as its status says; null stands for a browser, or a path not named.
const app = vi.hoisted(() => ({
  android: false,
  path: null as NativeDirectPathKind | null,
  reported: true,
  listeners: new Set<() => void>(),
}));

vi.mock('../lib/native', () => ({
  isAndroidNativeShell: () => app.android,
  nativeDirectPathKind: () => app.path,
  // `direct` version 3: the App keeps its path current.
  nativeDirectPathReported: () => app.reported,
  onNativeDirectPreference: (handler: () => void) => {
    app.listeners.add(handler);
    return () => app.listeners.delete(handler);
  },
}));

/** The instance's word on the page's latest request. */
function requestVia(word: 'direct' | 'other') {
  act(() => noteRequestVia(beginRequestVia(), word));
}

function appPath(next: NativeDirectPathKind | null) {
  act(() => {
    app.path = next;
    for (const listener of Array.from(app.listeners)) listener();
  });
}

// ui/design: mobile-app/direct-tag
afterEach(() => {
  cleanup();
  act(() => setLiveStreamVia(null));
  app.android = false;
  app.path = null;
  app.reported = true;
});

describe('DirectTag', () => {
  it('shows Android LAN direct only while the instance confirms both the stream and the request', async () => {
    await i18n.changeLanguage('zh');
    app.android = true;
    app.reported = false;
    requestVia('other');
    const { container } = render(<DirectTag />);

    act(() => setLiveStreamVia('direct'));
    expect(container.innerHTML).toBe('');
    requestVia('direct');
    expect(container.textContent).toBe('直连');

    act(() => setLiveStreamVia('other'));
    expect(container.innerHTML).toBe('');
    act(() => setLiveStreamVia('direct'));
    expect(container.textContent).toBe('直连');
    act(() => setLiveStreamVia(null));
    expect(container.innerHTML).toBe('');
  });

  it('keeps the App path authoritative when Android reports a path', async () => {
    await i18n.changeLanguage('zh');
    app.android = true;
    act(() => setLiveStreamVia('direct'));
    requestVia('direct');
    const { container } = render(<DirectTag />);
    expect(container.innerHTML).toBe('');
    appPath('relay');
    expect(container.textContent).toBe('中继');
    expect(screen.queryByText('直连')).toBeNull();
  });

  it('says 直连 only for a direct address, 中继 through the relay, and nothing otherwise', async () => {
    await i18n.changeLanguage('zh');
    const { container } = render(<DirectTag />);
    expect(container.innerHTML).toBe('');

    // On the direct ingress, stream and requests, but the App names no path (a browser, or not
    // yet known): nothing.
    act(() => setLiveStreamVia('direct'));
    requestVia('direct');
    expect(container.innerHTML).toBe('');

    appPath('ipv6');
    expect(container.textContent).toBe('直连');
    appPath('ipv4');
    expect(container.textContent).toBe('直连');

    // Through the relay: never 直连.
    appPath('relay');
    expect(container.textContent).toBe('中继');
    expect(screen.queryByText('直连')).toBeNull();

    // The page's stream is not on the direct ingress: nothing, whatever the App's path.
    act(() => setLiveStreamVia('other'));
    expect(container.innerHTML).toBe('');
    appPath('ipv4');
    expect(container.innerHTML).toBe('');

    // The stream is a connection of its own. One that came in directly does not speak for
    // the page's requests: while they go another way the tag says nothing, on a direct
    // address and on the relay alike, and says so again once they have moved.
    act(() => setLiveStreamVia('direct'));
    requestVia('other');
    expect(container.innerHTML).toBe('');
    appPath('relay');
    expect(container.innerHTML).toBe('');
    requestVia('direct');
    expect(container.textContent).toBe('中继');
    appPath('ipv4');
    expect(container.textContent).toBe('直连');
  });

  it('shows nothing for an App whose path can be stale (direct version 2)', async () => {
    await i18n.changeLanguage('zh');
    app.reported = false;
    app.path = 'ipv4';
    act(() => setLiveStreamVia('direct'));
    requestVia('direct');
    const { container } = render(<DirectTag />);
    expect(container.innerHTML).toBe('');
    appPath('relay');
    expect(container.innerHTML).toBe('');
  });

  it('names the relay in English too', async () => {
    await i18n.changeLanguage('en');
    app.path = 'relay';
    act(() => setLiveStreamVia('direct'));
    requestVia('direct');
    const { container } = render(<DirectTag />);
    expect(container.textContent).toBe('Relay');
    appPath('ipv4');
    expect(container.textContent).toBe('Direct');
    await i18n.changeLanguage('zh');
  });
});
