// @vitest-environment jsdom
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { act, render, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import type { ApiContextType, WorkbenchSession } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import {
  composerKeyForSession,
  discardPendingTopic,
  isPendingTopicId,
  markPendingTopicAdopted,
  readPendingTopic,
  resetPendingTopicsForTests,
  retryPendingTopicCreate,
  startPendingTopicCreate,
  takeAdoptedInitialDraft,
  takeAdoptedSession,
} from '@/lib/pendingTopicCreate';
import { RedirectNewTopic } from './RedirectNewTopic';

const mocks = vi.hoisted(() => ({
  topicListEnabled: true,
  canChat: true,
}));

vi.mock('@/lib/topicList/useTopicListEnabled', () => ({
  useTopicListEnabled: () => mocks.topicListEnabled,
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: mocks.canChat } }),
}));

function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

const makeSession = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession =>
  ({
    id,
    scope_id: null,
    project_id: null,
    title: '',
    visibility: 'topic',
    partner: 'main',
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    metadata: { opened_empty_by: 'local' },
    created_at: '2026-12-27T00:00:00Z',
    updated_at: '2026-12-27T00:00:00Z',
    last_active_at: '2026-12-27T00:00:00Z',
    ...overrides,
  }) as WorkbenchSession;

describe('pendingTopicCreate + RedirectNewTopic', () => {
  beforeEach(() => {
    resetPendingTopicsForTests();
    mocks.topicListEnabled = true;
    mocks.canChat = true;
  });

  it('keeps a stable Composer key across pending -> real session adoption and hands off session + draft', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({
      api,
      partner: 'main',
      projectId: 'proj_1',
      initialDraft: '"quoted" ',
    });
    expect(isPendingTopicId(entry.id)).toBe(true);
    expect(composerKeyForSession(entry.id)).toBe(entry.id);
    expect(createSession).toHaveBeenCalledWith({ partner: 'main', project_id: 'proj_1', reuse_empty: true });

    const created = makeSession('top_adopted_1', { project_id: 'proj_1' });
    resolveCreate(created);
    await entry.promise;

    expect(composerKeyForSession('top_adopted_1')).toBe(entry.id);
    expect(takeAdoptedSession('top_adopted_1')?.id).toBe('top_adopted_1');
    expect(takeAdoptedSession('top_adopted_1')).toBeNull();
    expect(takeAdoptedInitialDraft('top_adopted_1')).toBe('"quoted" ');
    markPendingTopicAdopted(entry.id);
    discardPendingTopic(entry.id, api);
    expect(discardEmptySession).not.toHaveBeenCalled();
  });

  it('silently discards a pending empty topic if the user leaves before creation resolves', async () => {
    let resolveCreate!: (s: WorkbenchSession) => void;
    const createSession = vi.fn(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null });
    discardPendingTopic(entry.id, api);
    resolveCreate(makeSession('ses_abandoned'));
    await entry.promise;

    expect(discardEmptySession).toHaveBeenCalledWith('ses_abandoned', { keepalive: true });
    expect(readPendingTopic(entry.id)).toBeNull();
  });

  it('records failure copy and retries cleanly on send', async () => {
    const createSession = vi
      .fn<ApiContextType['createSession']>()
      .mockRejectedValueOnce(new Error('Network down'))
      .mockResolvedValueOnce(makeSession('ses_retried', { visibility: 'foreground', partner: undefined }));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession };

    const entry = startPendingTopicCreate({ api, partner: null, projectId: null, fallbackError: 'Create failed' });
    await entry.promise;
    expect(readPendingTopic(entry.id)?.status).toBe('failed');
    expect(readPendingTopic(entry.id)?.error).toBe('Network down');

    const retried = await retryPendingTopicCreate(entry.id, api, 'Create failed');
    expect(retried?.id).toBe('ses_retried');
    expect(composerKeyForSession('ses_retried')).toBe(entry.id);
  });

  it('redirects legacy /topics/new links into immediate /chat/<pending> creation, or / when disabled', async () => {
    const createSession = vi.fn(async () => makeSession('top_from_link'));
    const discardEmptySession = vi.fn(async () => ({ ok: true, deleted: true }));
    const api = { createSession, discardEmptySession } as unknown as ApiContextType;

    const { getByTestId, unmount } = render(
      <ApiContext.Provider value={api}>
        <MemoryRouter initialEntries={['/topics/new?with=product&project=proj_2']}>
          <Where />
          <Routes>
            <Route path="/topics/new" element={<RedirectNewTopic />} />
            <Route path="/chat/:sessionId" element={null} />
            <Route path="/" element={null} />
          </Routes>
        </MemoryRouter>
      </ApiContext.Provider>,
    );

    await waitFor(() => expect(getByTestId('where').textContent).toMatch(/^\/chat\/__new_/));
    expect(createSession).toHaveBeenCalledWith({ partner: 'product', project_id: 'proj_2', reuse_empty: true });
    unmount();

    mocks.topicListEnabled = false;
    const second = render(
      <ApiContext.Provider value={api}>
        <MemoryRouter initialEntries={['/topics/new']}>
          <Where />
          <Routes>
            <Route path="/topics/new" element={<RedirectNewTopic />} />
            <Route path="/" element={null} />
          </Routes>
        </MemoryRouter>
      </ApiContext.Provider>,
    );
    await act(async () => undefined);
    expect(second.getByTestId('where').textContent).toBe('/');
  });
});
