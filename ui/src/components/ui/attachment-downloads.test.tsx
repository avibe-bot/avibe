/* @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { AttachmentDownloadAnchor, AttachmentDownloads } from './attachment-downloads';
import { FileCard } from './file-card';
import { MediaSessionContext } from './media-session-context';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each(['reader switch', 'pagehide'])('discards an in-flight attachment on %s', async (exit) => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('iPhone');
  const share = vi.fn();
  const previousStandalone = Object.getOwnPropertyDescriptor(navigator, 'standalone');
  const previousShare = Object.getOwnPropertyDescriptor(navigator, 'share');
  Object.defineProperty(navigator, 'standalone', { configurable: true, value: true });
  Object.defineProperty(navigator, 'share', { configurable: true, value: share });

  let transferSignal: AbortSignal | null = null;
  let finishTransfer: (result: Response) => void = () => {};
  vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/meta')) return Promise.resolve(Response.json({ name: 'fixture.zip', size: 12 }));
    transferSignal = init?.signal ?? null;
    // Deliver the response even after abort: no stale result may reach the
    // share sheet, including if a queued response races teardown.
    return new Promise<Response>((resolve) => { finishTransfer = resolve; });
  });

  const surface = (reader: string) => (
    <AttachmentDownloads key={reader} chatOnly>
      <MediaSessionContext.Provider value="fixture-chat">
        <FileCard href="/api/media/fixture">fixture.zip</FileCard>
        <AttachmentDownloadAnchor>Composer</AttachmentDownloadAnchor>
      </MediaSessionContext.Provider>
    </AttachmentDownloads>
  );

  try {
    const { rerender } = render(surface('first reader'));
    fireEvent.click(screen.getByRole('link', { name: 'chat.media.download' }));
    await waitFor(() => expect(transferSignal?.aborted).toBe(false));
    expect(screen.getByText('chat.media.progress.downloading')).toBeTruthy();

    if (exit === 'reader switch') rerender(surface('second reader'));
    else act(() => { window.dispatchEvent(new Event('pagehide')); });
    expect(transferSignal!.aborted).toBe(true);
    await act(async () => {
      finishTransfer(new Response('actual bytes', { headers: {
        'Content-Disposition': 'attachment; filename=fixture.zip',
        'Content-Type': 'application/zip',
      } }));
    });
    expect(share).not.toHaveBeenCalled();
    expect(screen.queryByText('chat.media.progress.downloading')).toBeNull();
    expect(screen.queryByText('chat.media.progress.shareReady')).toBeNull();
  } finally {
    for (const [key, previous] of [['standalone', previousStandalone], ['share', previousShare]] as const) {
      if (previous) Object.defineProperty(navigator, key, previous);
      else Reflect.deleteProperty(navigator, key);
    }
  }
});

it('discards an in-flight attachment when scope changes without remounting children', async () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('iPhone');
  const share = vi.fn();
  const previousStandalone = Object.getOwnPropertyDescriptor(navigator, 'standalone');
  const previousShare = Object.getOwnPropertyDescriptor(navigator, 'share');
  Object.defineProperty(navigator, 'standalone', { configurable: true, value: true });
  Object.defineProperty(navigator, 'share', { configurable: true, value: share });

  let transferSignal: AbortSignal | null = null;
  let finishTransfer: (result: Response) => void = () => {};
  vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/meta')) return Promise.resolve(Response.json({ name: 'fixture.zip', size: 12 }));
    transferSignal = init?.signal ?? null;
    return new Promise<Response>((resolve) => { finishTransfer = resolve; });
  });

  const surface = (scope: string) => (
    <AttachmentDownloads scope={scope} chatOnly>
      <MediaSessionContext.Provider value={scope}>
        <FileCard href="/api/media/fixture">fixture.zip</FileCard>
        <AttachmentDownloadAnchor>
          <div data-testid="speech-slot">Composer</div>
        </AttachmentDownloadAnchor>
      </MediaSessionContext.Provider>
    </AttachmentDownloads>
  );

  try {
    const { rerender } = render(surface('chat-a'));
    const slotBefore = screen.getByTestId('speech-slot');
    fireEvent.click(screen.getByRole('link', { name: 'chat.media.download' }));
    await waitFor(() => expect(transferSignal?.aborted).toBe(false));
    expect(screen.getByText('chat.media.progress.downloading')).toBeTruthy();

    rerender(surface('chat-b'));
    expect(screen.getByTestId('speech-slot')).toBe(slotBefore);
    expect(transferSignal!.aborted).toBe(true);
    expect(screen.queryByText('chat.media.progress.downloading')).toBeNull();

    await act(async () => {
      finishTransfer(new Response('actual bytes', { headers: {
        'Content-Disposition': 'attachment; filename=fixture.zip',
        'Content-Type': 'application/zip',
      } }));
    });
    expect(share).not.toHaveBeenCalled();
    expect(screen.queryByText('chat.media.progress.downloading')).toBeNull();
    expect(screen.queryByText('chat.media.progress.shareReady')).toBeNull();
  } finally {
    for (const [key, previous] of [['standalone', previousStandalone], ['share', previousShare]] as const) {
      if (previous) Object.defineProperty(navigator, key, previous);
      else Reflect.deleteProperty(navigator, key);
    }
  }
});
