/* @vitest-environment jsdom */

import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';

import { ChatImage } from '@/components/ui/chat-image';
import { probeServiceReadiness } from '@/lib/useServiceReadiness';

import { designNetwork, installDesignNetwork } from './network';

const BLANK_IMAGE = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

let originalFetch: typeof window.fetch;
let originalEventSource: typeof window.EventSource;
let originalWebSocket: typeof window.WebSocket;
let originalSetAttribute: typeof Element.prototype.setAttribute;
let originalImageSrcDescriptor: PropertyDescriptor | undefined;

beforeAll(() => {
  originalFetch = window.fetch;
  originalEventSource = window.EventSource;
  originalWebSocket = window.WebSocket;
  originalSetAttribute = Element.prototype.setAttribute;
  originalImageSrcDescriptor = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
  installDesignNetwork();
});

afterEach(() => {
  cleanup();
  designNetwork.setResponses({});
});

afterAll(() => {
  window.fetch = originalFetch;
  window.EventSource = originalEventSource;
  window.WebSocket = originalWebSocket;
  Element.prototype.setAttribute = originalSetAttribute;
  if (originalImageSrcDescriptor) {
    Object.defineProperty(HTMLImageElement.prototype, 'src', originalImageSrcDescriptor);
  }
});

describe('designNetwork instance answers', () => {
  it('says the instance is there when a page asks, unless the frame says otherwise', async () => {
    // An open chat asks once its live stream has been silent for ten seconds (`ChatAwayNotice`). A frame's
    // stream is silent by design, so with an empty answer every chat frame left open said it could not
    // reach Avibe.
    expect((await probeServiceReadiness()).state).toBe('ready');
    expect(designNetwork.unfixtured()).not.toContain('/health');
    expect(designNetwork.unfixtured()).not.toContain('/ready');

    designNetwork.setResponses({ '/ready': { code: 'service_unavailable' }, '/status': { state: 'stopped' } });
    expect((await probeServiceReadiness()).state).toBe('stopped');
  });
});

describe('designNetwork imageSource media thumbnail resolution', () => {
  it('resolves /api/media/<token>/thumb in priority order: thumb+query > thumb > base /api/media/<token>', () => {
    designNetwork.setResponses({
      '/api/media/tok_exact/thumb?w=800': '/lab-media/exact-800.svg',
      '/api/media/tok_exact/thumb': '/lab-media/exact-thumb.svg',
      '/api/media/tok_exact': '/lab-media/exact-base.svg',
      '/api/media/tok_path_only/thumb': '/lab-media/path-only-thumb.svg',
      '/api/media/tok_path_only': '/lab-media/path-only-base.svg',
      '/api/media/tok_non_string/thumb': { error: 'disabled' },
      '/api/media/tok_non_string': '/lab-media/non-string-base.svg',
      '/api/media/tok_base_only': '/lab-media/base-only.svg',
    });

    const img = document.createElement('img');

    // 1. Exact pathname + search override wins.
    img.setAttribute('src', '/api/media/tok_exact/thumb?w=800');
    expect(img.getAttribute('src')).toBe('/lab-media/exact-800.svg');

    // 2. Exact pathname override wins over base (even with a different query).
    img.setAttribute('src', '/api/media/tok_exact/thumb?w=400');
    expect(img.getAttribute('src')).toBe('/lab-media/exact-thumb.svg');

    img.src = '/api/media/tok_path_only/thumb?w=800';
    expect(img.getAttribute('src')).toBe('/lab-media/path-only-thumb.svg');

    // Explicit non-string override on /thumb shadows base instead of silently falling back.
    img.setAttribute('src', '/api/media/tok_non_string/thumb?w=800');
    expect(img.getAttribute('src')).toBe(BLANK_IMAGE);

    // 3. Base /api/media/<token> satisfies /thumb via both property setter and setAttribute.
    img.src = '/api/media/tok_base_only/thumb?w=800';
    expect(img.getAttribute('src')).toBe('/lab-media/base-only.svg');
    img.setAttribute('src', '/api/media/tok_base_only/thumb');
    expect(img.getAttribute('src')).toBe('/lab-media/base-only.svg');

    expect(designNetwork.unfixtured()).not.toContain('/api/media/tok_base_only/thumb');
    expect(designNetwork.unfixtured()).not.toContain('/api/media/tok_exact/thumb');
    expect(designNetwork.unfixtured()).not.toContain('/api/media/tok_path_only/thumb');
  });

  it('returns BLANK_IMAGE and records unfixtured path when neither thumb nor base is registered, or on non-thumb/traversal paths', () => {
    designNetwork.setResponses({
      '/api/media/tok_guard': '/lab-media/guard.svg',
      '/api/media/a': '/lab-media/a.svg',
      '/api/media/..%2Ftok_guard': '/lab-media/encoded-traversal.svg',
      '/api/media/%2e%2e': '/lab-media/dotdot.svg',
      '/api/media/a%5cb': '/lab-media/backslash.svg',
    });

    const cases = [
      '/api/media/tok_unregistered/thumb?w=800',
      '/api/media/tok_guard/meta',
      '/api/media/tok_guard/preview',
      '/api/media/tok_guard/thumb/extra',
      '/api/media/a/b/thumb',
      '/api/media//thumb',
      '/api/media/..%2Ftok_guard/thumb?w=800',
      '/api/media/%2e%2e/thumb?w=800',
      '/api/media/a%5cb/thumb?w=800',
      '/api/media/%E0%A4%A/thumb?w=800',
    ];

    const img = document.createElement('img');
    for (const candidate of cases) {
      img.setAttribute('src', candidate);
      expect(img.getAttribute('src'), candidate).toBe(BLANK_IMAGE);
    }

    const unfixtured = designNetwork.unfixtured();
    expect(unfixtured).toContain('/api/media/tok_unregistered/thumb');
    expect(unfixtured).toContain('/api/media/tok_guard/meta');
    expect(unfixtured).toContain('/api/media/tok_guard/thumb/extra');
    expect(unfixtured).toContain('/api/media/a/b/thumb');
    expect(unfixtured).toContain('/api/media//thumb');
    expect(unfixtured).toContain('/api/media/..%2Ftok_guard/thumb');
    // WHATWG URL normalizes `/api/media/%2e%2e/thumb` to `/api/thumb`.
    expect(unfixtured).toContain('/api/thumb');
    expect(unfixtured).toContain('/api/media/a%5cb/thumb');
    expect(unfixtured).toContain('/api/media/%E0%A4%A/thumb');
  });

  it('passes non-API and cross-origin image URLs through unchanged', () => {
    const img = document.createElement('img');
    img.setAttribute('src', '/lab-media/direct.svg');
    expect(img.getAttribute('src')).toBe('/lab-media/direct.svg');

    img.setAttribute('src', 'https://cdn.example.com/api/media/ext_1/thumb?w=800');
    expect(img.getAttribute('src')).toBe('https://cdn.example.com/api/media/ext_1/thumb?w=800');
  });

  it('resolves ChatImage registered assets to real URLs instead of BLANK_IMAGE and supports thumb-error fallback to original', () => {
    designNetwork.setResponses({
      '/api/media/tok_chat': '/lab-media/tok_chat.svg',
      '/api/media/tok_recover': '/lab-media/tok_recover.svg',
      '/api/media/tok_recover/thumb': '/lab-media/tok_recover-broken-thumb.svg',
    });

    // Registered base asset resolves to real asset URL (never BLANK_IMAGE).
    const first = render(<ChatImage src="/api/media/tok_chat?w=1600&h=1000" alt="Chart" width={1600} height={1000} />);
    const firstImg = first.container.querySelector('img') as HTMLImageElement;
    expect(firstImg.getAttribute('src')).toBe('/lab-media/tok_chat.svg');
    expect(firstImg.getAttribute('src')).not.toBe(BLANK_IMAGE);

    // Explicit failing /thumb override lets ChatImage observe onError and fall back to original asset.
    const second = render(<ChatImage src="/api/media/tok_recover?w=640&h=420" alt="Recover" width={640} height={420} />);
    const secondImg = second.container.querySelector('img') as HTMLImageElement;
    expect(secondImg.getAttribute('src')).toBe('/lab-media/tok_recover-broken-thumb.svg');

    fireEvent.error(secondImg);
    expect(secondImg.getAttribute('src')).toBe('/lab-media/tok_recover.svg');
  });
});
