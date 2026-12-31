/* @vitest-environment jsdom */

// The approval dialog loads on demand with the `vaults` locale surface:
// slow networks must show a real loading dialog (never a silent dead click),
// failed loads must show a persistent error dialog with Reload + Close (leaving
// the request card intact and letting a retry succeed after a transient blip),
// and closing must keep the mounted dialog for Radix's exit transition and focus
// restoration.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VaultRequest } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import { Dialog, DialogContent, DialogTitle } from './dialog';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const approvalRequest = (id = 'vrq_access'): VaultRequest => ({
  id,
  request_type: 'access',
  secret_name: 'OPENAI_API_KEY',
  requester: {},
  delivery: {},
  status: 'pending',
  message_id: null,
  created_at: '2026-12-01T00:00:00Z',
  decided_at: null,
  expires_at: null,
  card: { request_type: 'access' },
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  cleanup();
  vi.resetModules();
  vi.restoreAllMocks();
});

describe('VaultApprovalDialogHost lazy lifecycle', () => {
  it('shows a loading dialog while pending, then renders the approval dialog with focus and preserves mount on close', async () => {
    const gate = deferred<void>();
    const openStates: boolean[] = [];

    vi.doMock('@/i18n/surfaceCopy', () => ({
      withCopy: async (_surface: string, load: () => Promise<unknown>) => {
        await gate.promise;
        return load();
      },
    }));
    vi.doMock('./vault-approval-dialog', () => ({
      VaultApprovalDialog: ({ request, onClose }: { request: VaultRequest | null; onClose: () => void }) => {
        openStates.push(request != null);
        return (
          <Dialog open={request != null} onOpenChange={(next) => { if (!next) onClose(); }}>
            <DialogContent>
              <DialogTitle>{`Review ${request?.id ?? ''}`}</DialogTitle>
              <button type="button" onClick={onClose}>Done reviewing</button>
            </DialogContent>
          </Dialog>
        );
      },
    }));

    const { VaultRequestCard } = await import('./vault-request-card');
    render(
      <I18nextProvider i18n={i18n}>
        <VaultRequestCard request={approvalRequest('vrq_slow')} onResolved={vi.fn()} />
      </I18nextProvider>,
    );

    const reviewBtn = screen.getByRole('button', { name: en.vaults.requests.review });
    reviewBtn.focus();
    await act(async () => {
      fireEvent.click(reviewBtn);
    });

    // Loading state appears immediately while the chunk/copy promise is pending.
    expect(screen.getByRole('status').textContent).toContain(en.common.loading);

    // Resolve the chunk: the real dialog replaces the loading dialog and takes focus.
    await act(async () => {
      gate.resolve();
      await gate.promise;
    });

    await screen.findByText('Review vrq_slow');
    const dialog = screen.getByRole('dialog');
    expect(dialog.textContent).toContain('Review vrq_slow');
    expect(dialog.contains(document.activeElement)).toBe(true);

    // Closing keeps the dialog mounted with open=false (so exit transition runs) and restores focus.
    fireEvent.click(screen.getByRole('button', { name: 'Done reviewing' }));
    expect(openStates).toEqual([true, false]);
    await waitFor(() => expect(document.activeElement).toBe(reviewBtn));
  });

  it('shows a persistent Reload error dialog when loading fails, keeps the card, and recovers on retry', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    let fail = true;

    vi.doMock('@/i18n/surfaceCopy', () => ({
      withCopy: async (_surface: string, load: () => Promise<unknown>) => {
        if (fail) throw new TypeError('Failed to fetch dynamically imported module');
        return load();
      },
    }));
    vi.doMock('./vault-approval-dialog', () => ({
      VaultApprovalDialog: ({ request }: { request: VaultRequest | null }) =>
        request ? <div role="dialog">{`Recovered ${request.id}`}</div> : null,
    }));

    const { VaultRequestCard } = await import('./vault-request-card');
    render(
      <I18nextProvider i18n={i18n}>
        <VaultRequestCard request={approvalRequest('vrq_blip')} onResolved={vi.fn()} />
      </I18nextProvider>,
    );

    const reviewBtn = screen.getByRole('button', { name: en.vaults.requests.review });
    await act(async () => {
      fireEvent.click(reviewBtn);
    });

    // After a quiet second try (lazyPage), a persistent error dialog offers Reload + Close while the
    // card stays intact behind it.
    expect(await screen.findByText(en.errorBoundary.chunkLoadTitle, undefined, { timeout: 3_000 })).toBeTruthy();
    expect(screen.getByRole('button', { name: en.errorBoundary.reload })).toBeTruthy();
    expect(screen.getByText('OPENAI_API_KEY')).toBeTruthy();

    // Closing resets the boundary; after the network blip clears, retrying succeeds.
    fireEvent.click(screen.getAllByRole('button', { name: en.common.close })[0]);
    fail = false;

    await act(async () => {
      fireEvent.click(reviewBtn);
    });
    expect((await screen.findByRole('dialog')).textContent).toBe('Recovered vrq_blip');
  });

  it('opens the approval dialog from the offscreen VaultApprovalFloat bar', async () => {
    vi.doMock('@/i18n/surfaceCopy', () => ({
      withCopy: (_surface: string, load: () => Promise<unknown>) => load(),
    }));
    vi.doMock('./vault-approval-dialog', () => ({
      VaultApprovalDialog: ({ request }: { request: VaultRequest | null }) =>
        request ? <div role="dialog">{`Float ${request.id}`}</div> : null,
    }));

    const { VaultApprovalFloat } = await import('./vault-chat-requests');
    const oldest = approvalRequest('vrq_oldest');
    const newer = approvalRequest('vrq_newer');
    render(
      <I18nextProvider i18n={i18n}>
        <VaultApprovalFloat offscreen={[newer, oldest]} pending={[newer, oldest]} onResolved={vi.fn()} />
      </I18nextProvider>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button'));
    });
    expect((await screen.findByRole('dialog')).textContent).toBe('Float vrq_oldest');
  });
});
