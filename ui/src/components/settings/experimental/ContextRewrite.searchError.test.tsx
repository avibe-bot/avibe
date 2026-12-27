/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiProvider } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { ToastProvider } from '@/context/ToastProvider';
import type { ContextRewriteBlock } from './contextRewriteApi';
import { ContextRewritePage } from './ContextRewritePage';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => true }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn(async () => undefined) }));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    remote: false,
    provisional: false,
    capabilities: { is_instance_owner: true },
  }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'en' },
  }),
}));

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const BOTS_VALUE: BotsState = {
  enabled: true,
  canManage: true,
  bots: [],
  loaded: true,
  listed: true,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: () => undefined,
  botForAgent: () => undefined,
  botForHandle: () => undefined,
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

const CANONICAL_BLOCK: ContextRewriteBlock = {
  id: 'blk-1',
  kind: 'user',
  editable: true,
  locked: false,
  preview: 'Canonical prompt message',
  chars: 24,
  estimated_tokens: 8,
};

const SEARCH_BLOCK: ContextRewriteBlock = {
  id: 'blk-search-1',
  kind: 'user',
  editable: true,
  locked: false,
  preview: 'Matched alpha search result',
  chars: 27,
  estimated_tokens: 9,
};

const renderPage = () =>
  render(
    <ToastProvider>
      <ApiProvider>
        <BotsContext.Provider value={BOTS_VALUE}>
          <MemoryRouter initialEntries={['/settings/experimental/source-filter/context/ses-1']}>
            <Routes>
              <Route path="/settings/experimental/source-filter/context/:sessionId" element={<ContextRewritePage />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </ApiProvider>
    </ToastProvider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('ContextRewritePage search failure states', () => {
  it('shows waits.loadErrorInitial + Retry (never emptySearch) when search fails, preserves query, and drops search results on 403 refusal', async () => {
    let searchAttempt = 0;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.includes('/context-rewrite/list')) {
        const payload = init?.body ? (JSON.parse(String(init.body)) as { query?: string; offset?: number }) : {};
        if (payload.query === 'alpha') {
          searchAttempt += 1;
          if (searchAttempt === 1) {
            return jsonResponse({ ok: false, code: 'unavailable' }, 500);
          }
          if (searchAttempt === 2) {
            return jsonResponse({
              ok: true,
              base_head: 'head-1',
              count: 2,
              next_offset: 1,
              blocks: [SEARCH_BLOCK],
              restore_points_enabled: true,
              save_enabled: true,
            });
          }
          return jsonResponse({ ok: false, code: 'not_owner' }, 403);
        }
        return jsonResponse({
          ok: true,
          base_head: 'head-1',
          count: 1,
          next_offset: null,
          blocks: [CANONICAL_BLOCK],
          restore_points_enabled: true,
          save_enabled: true,
        });
      }
      if (path.includes('/context-rewrite/detail')) {
        return jsonResponse({
          ok: true,
          base_head: 'head-1',
          block: CANONICAL_BLOCK,
          parts: [{ type: 'text', role: 'user', text: 'Canonical prompt message', editable: true }],
        });
      }
      if (path.includes('/api/sessions/ses-1')) {
        return jsonResponse({ session: { id: 'ses-1', title: 'Test Session' } });
      }
      return jsonResponse({ ok: true });
    });

    renderPage();

    expect(await screen.findByText('Canonical prompt message')).toBeTruthy();

    const searchInput = screen.getByLabelText('settings.experimental.contextRewrite.searchAriaLabel') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: 'alpha' } });

    // Initial search failure: shows calm waits.loadErrorInitial + Retry, never emptySearch, keeps typed query.
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('settings.experimental.contextRewrite.emptySearch')).toBeNull();
    expect(searchInput.value).toBe('alpha');

    // Clicking Retry preserves query and loads the search match with next_offset=1.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('Matched alpha search result')).toBeTruthy();
    expect(searchInput.value).toBe('alpha');

    // Load more hits 403 refusal: drops previously loaded search result immediately.
    fireEvent.click(screen.getByRole('button', { name: 'settings.experimental.contextRewrite.loadMore' }));
    await waitFor(() => {
      expect(screen.queryByText('Matched alpha search result')).toBeNull();
    });
  });
});
