/* @vitest-environment jsdom */

import { act, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiFetch } from '../../lib/apiFetch';
import { BrowserHandovers } from './BrowserHandovers';

vi.mock('../../lib/apiFetch', () => ({ apiFetch: vi.fn() }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

afterEach(() => {
  vi.useRealTimers();
  vi.resetAllMocks();
});

it.each([403, 404, 503])('keeps a recoverable handover on temporary 503, then clears it on definitive %i', async (status) => {
  vi.useFakeTimers();
  const code = status === 503 ? 'browser_access_disabled' : 'browser_handover_request_refused';
  vi.mocked(apiFetch)
    .mockResolvedValueOnce(new Response(JSON.stringify({ handovers: [{ hold_id: 'hold', online: false }] })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ code: 'authorization_unavailable' }), { status: 503 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ code }), { status }));
  render(<BrowserHandovers sessionId="example" active />);

  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.queryByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeNull();
});

it('can show a new handover without remounting the chat after the previous one disappeared', async () => {
  vi.useFakeTimers();
  vi.mocked(apiFetch)
    .mockResolvedValueOnce(Response.json({ handovers: [{ hold_id: 'old', online: false }] }))
    .mockResolvedValueOnce(Response.json({ code: 'not_found' }, { status: 404 }))
    .mockResolvedValueOnce(Response.json({ handovers: [{ hold_id: 'new', online: true }] }));
  render(<BrowserHandovers sessionId="example" active />);

  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByText('chat.browserHandover.offline')).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.queryByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeNull();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByText('chat.browserHandover.online')).toBeTruthy();
});
