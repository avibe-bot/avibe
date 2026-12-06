/* @vitest-environment jsdom */

// Owner, 11-18: under a 工作区通知 error, open the Session it came from and 「重试」
// it there, with the chat page's retry; a failure that cannot be retried offers
// only the open button, and a started retry cannot be pressed twice.
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { WorkspaceNoticeActions } from './WorkspaceNoticeActions';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  showToast.mockReset();
});

const notice = (content: Record<string, unknown> = {}) => ({
  id: 'msg_ws', type: 'notify', author: 'agent', source: 'agent', session_id: 'ses-workspace-notices',
  text: 'Backend interrupted', content, metadata: { event: 'backend_failure', failure_id: 'turn:trn_a' },
}) as unknown as WorkbenchMessage;

const draw = (message: WorkbenchMessage, retry: boolean) => render(
  <MemoryRouter><WorkspaceNoticeActions message={message} source={{ session_id: 'ses_src', retry }} /></MemoryRouter>,
);

it('opens the Session the failure came from, and retries it there once', async () => {
  apiFetch.mockResolvedValue(new Response(JSON.stringify({ id: 'dlv_1', state: 'accepted' }), { status: 201 }));
  draw(notice(), true);
  expect(screen.getByRole('link', { name: /chat.workspaceNotice.openSession/ }).getAttribute('href')).toBe('/chat/ses_src');

  const button = screen.getByRole('button', { name: /common.retry/ });
  await act(async () => { fireEvent.click(button); });
  expect(apiFetch).toHaveBeenCalledExactlyOnceWith('/api/sessions/ses_src/messages', expect.objectContaining({
    method: 'POST', body: JSON.stringify({ retry_for: 'msg_ws' }),
  }));
  const started = screen.getByRole('button', { name: /chat.retryRequested/ });
  expect((started as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { fireEvent.click(started); });
  expect(apiFetch).toHaveBeenCalledTimes(1);
});

it('offers only the open button for a failure that cannot be retried', () => {
  draw(notice(), false);
  expect(screen.getByRole('link', { name: /chat.workspaceNotice.openSession/ })).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
});

it('shows a retry already started as started', () => {
  draw(notice({ failure_retry: { delivery_id: 'dlv_1', state: 'accepted' } }), false);
  expect((screen.getByRole('button', { name: /chat.retryRequested/ }) as HTMLButtonElement).disabled).toBe(true);
});

it('draws no Retry for a retry that was retired: it would be refused', () => {
  draw(notice({ failure_retry: { delivery_id: 'dlv_1', state: 'retired' } }), false);
  expect(screen.queryByRole('button')).toBeNull();
});

it.each([
  ['assistant_disabled', 'Local {{Qwen}} 已停用，这个会话没法继续。可以新开一个会话，换一个助手。'],
  ['assistant_removed', "The assistant for this session was removed, so it can't continue. Start a new session with another assistant."],
  ['agent_assistant_unavailable', 'Reviewer 用的助手已被移除。请换一个 Agent。'],
] as const)('toasts HTTP 409 _coded_error_response %s verbatim without passing dynamic names through t()', async (code, message) => {
  apiFetch.mockResolvedValueOnce(
    new Response(
      JSON.stringify({ ok: false, code, message, error: { code, message } }),
      { status: 409, headers: { 'Content-Type': 'application/json' } },
    ),
  );
  draw(notice(), true);
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /common.retry/ })); });
  expect(showToast).toHaveBeenCalledExactlyOnceWith(message, 'warning');
  expect(screen.queryByRole('button', { name: /chat.retryRequested/ })).toBeNull();
});
