// @vitest-environment jsdom
import * as React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import '@/i18n';
import i18n from '@/i18n';
import type { VibeAgentBrief, WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import type { Bot } from '@/lib/bots';
import { forgetLocalSnapshots, setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import type { ComposerAttachment } from '../Composer';
import {
  clearNewTopicDraft,
  readNewTopicDraft,
  readNewTopicUncertain,
  writeNewTopicDraft,
} from './newTopicDraft';
import { NewTopicPage } from './NewTopicPage';

const mocks = vi.hoisted(() => ({
  topicList: true,
  canChat: true,
  /** The owner, with these partners; null: a reader who opens no topics with them. */
  partners: null as Bot[] | null,
  projects: [] as WorkbenchProject[],
  agents: [] as VibeAgentBrief[],
  defaultAgentName: 'vibey' as string | null,
  createSessionForProject: vi.fn(),
  apiFetch: vi.fn(),
  uploadWorkbenchAttachment: vi.fn(),
  useIosKeyboardInset: vi.fn(),
  composerAttachments: [] as ComposerAttachment[],
  onAuthorizationChanged: null as (() => void) | null,
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    topicList: mocks.topicList,
    capabilities: {
      can_chat: mocks.canChat,
      can_manage_projects: true,
      can_use_files: true,
      can_manage_instance: true,
      can_manage_workspace: true,
    },
  }),
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => {
    const bots = mocks.partners ?? [
      { handle: 'helper', display_name: 'Helper Partner', agent_name: 'bot_helper', builtin: false },
    ];
    return {
      canManage: mocks.partners !== null,
      loaded: true,
      listed: true,
      bots,
      displayName: (bot: Bot) => bot.display_name,
      botForHandle: (handle: string) => bots.find((bot) => bot.handle === handle),
    };
  },
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({
    runNavigation: (fn: () => void) => fn(),
  }),
}));

const stableApi = {
  getSession: vi.fn(async (id: string): Promise<unknown> => ({ id, agent_name: id.slice(4), agent_backend: 'vibey', model: `model of ${id}`, speed: null })),
  updateSession: vi.fn(async () => ({})),
  listVibeAgents: vi.fn(async () => ({
    agents: mocks.agents,
    default_agent_name: mocks.defaultAgentName,
  })),
  connectWorkbenchEvents: vi.fn((handlers?: { onAuthorizationChanged?: () => void }) => {
    mocks.onAuthorizationChanged = handlers?.onAuthorizationChanged ?? null;
    return () => {
      if (mocks.onAuthorizationChanged === handlers?.onAuthorizationChanged) {
        mocks.onAuthorizationChanged = null;
      }
    };
  }),
  getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
  setFastModeDefault: vi.fn(async () => undefined),
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => stableApi,
}));

vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: mocks.projects,
    projectsLoaded: true,
    projectsError: null,
    createSessionForProject: mocks.createSessionForProject,
  }),
}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('@/lib/workbenchUpload', () => ({
  uploadWorkbenchAttachment: (...args: unknown[]) => mocks.uploadWorkbenchAttachment(...args),
  WorkbenchUploadError: class WorkbenchUploadError extends Error {
    code?: string;
    status?: number;
  },
  workbenchUploadErrorTranslationKey: () => 'newSession.createFailed',
}));

vi.mock('@/lib/routeSurfaceActivity', () => ({
  useRouteSurfaceActive: () => true,
}));

vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => false,
}));

vi.mock('@/lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: (ref: React.RefObject<HTMLDivElement | null>) => mocks.useIosKeyboardInset(ref),
}));

vi.mock('../AgentRoutePicker', () => ({
  AgentRoutePicker: (props: Record<string, unknown>) => {
    const value = props.value as { model?: string | null };
    return (
      <button
        type="button"
        data-testid="mock-route-picker"
        data-agent-locked={String(Boolean(props.agentLocked))}
        onClick={() => (props.onChange as (patch: object) => void)({ model: 'another' })}
      >
        {value?.model ?? 'model'}
      </button>
    );
  },
}));

vi.mock('../Composer', () => ({
  Composer: React.forwardRef(function MockComposer(props: Record<string, unknown>, _ref) {
    const [text, setText] = React.useState((props.initialDraft as string | null) ?? '');
    const [attachments, setAttachments] = React.useState<ComposerAttachment[]>(() => mocks.composerAttachments);
    const onSend = props.onSend as (
      t: string,
      files: ComposerAttachment[],
      refs?: unknown,
      metadata?: Record<string, unknown>,
    ) => Promise<boolean>;
    const onDraftChange = props.onDraftChange as ((t: string) => void) | undefined;
    const disabled = Boolean(props.disabled);
    const sendDisabled = Boolean(props.sendDisabled);

    const submit = async () => {
      const sentText = text;
      const sentFiles = attachments;
      setText('');
      setAttachments([]);
      onDraftChange?.('');
      const ok = await onSend(sentText, sentFiles);
      if (ok === false) {
        setText(sentText);
        setAttachments(sentFiles);
        onDraftChange?.(sentText);
      }
    };

    return (
      <div data-testid="mock-composer" data-stage-media={String(Boolean(props.stageMedia))}>
        {props.actions as React.ReactNode}
        <textarea
          aria-label="message-input"
          value={text}
          disabled={disabled}
          onChange={(e) => {
            setText(e.target.value);
            onDraftChange?.(e.target.value);
          }}
        />
        <span data-testid="staged-files-count">{attachments.length}</span>
        <button
          type="button"
          data-testid="send-btn"
          disabled={disabled || sendDisabled}
          onClick={() => void submit()}
        >
          Send
        </button>
      </div>
    );
  }),
}));

vi.mock('../LazyNewProjectDialog', () => {
  const Dialog = ({ onClose }: { onClose: () => void }) => (
    <div role="dialog" aria-label="new-project-dialog">
      <button type="button" onClick={onClose}>
        Close
      </button>
    </div>
  );
  return {
    LazyNewProjectDialog: Object.assign(Dialog, { preload: vi.fn(async () => undefined) }),
  };
});

function makeProject(
  id: string,
  displayName: string,
  lastActiveAt: string,
  defaultAgent?: WorkbenchProject['default_agent'],
): WorkbenchProject {
  return {
    id,
    scope_id: `avibe::project::${id}`,
    display_name: displayName,
    folder_path: `/tmp/${id}`,
    created_at: '2026-12-20T00:00:00Z',
    last_active_at: lastActiveAt,
    archived: false,
    default_agent: defaultAgent ?? null,
    capabilities: { can_chat: true, has_folder: true },
  };
}

function makeAgent(
  name: string,
  backend: string,
  model: string,
  bot?: { handle: string; display_name: string; builtin: boolean },
): VibeAgentBrief {
  return {
    id: `agent_${name}`,
    name,
    display_name: name,
    backend,
    enabled: true,
    archived: false,
    source: 'builtin',
    model,
    reasoning_effort: 'medium',
    description: '',
    bot: bot ?? null,
  } as VibeAgentBrief;
}

function makeSession(id: string, projectId: string | null): WorkbenchSession {
  return {
    id,
    scope_id: projectId ? `avibe::project::${projectId}` : null,
    project_id: projectId,
    title: null,
    agent_id: 'agent_vibey',
    agent_name: 'vibey',
    agent_backend: 'vibey',
    agent_variant: 'vibey',
    model: 'model-alpha',
    reasoning_effort: 'medium',
    status: 'active',
    visibility: 'foreground',
    pinned: false,
    agent_status: 'idle',
    workdir: `/tmp/${projectId}`,
    native_session_id: null,
    created_at: '2026-12-23T00:00:00Z',
    updated_at: '2026-12-23T00:00:00Z',
    last_active_at: '2026-12-23T00:00:00Z',
    metadata: {},
  };
}

function ChatRouteSpy() {
  const location = useLocation();
  const id = location.pathname.replace('/chat/', '');
  return (
    <div data-testid="chat-route" data-session-id={id}>
      Chat: {id}
    </div>
  );
}

function renderNewTopic(initialEntries: string[] = ['/projects', '/topics/new']) {
  return render(
    <MemoryRouter initialEntries={initialEntries} initialIndex={initialEntries.length - 1}>
      <Routes>
        <Route path="/" element={<div data-testid="home-route" />} />
        <Route path="/projects" element={<div data-testid="projects-route" />} />
        <Route path="/topics/new" element={<NewTopicPage />} />
        <Route path="/chat/:sessionId" element={<ChatRouteSpy />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('NewTopicPage', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    setLocalSnapshotPrincipal('reader-a');
    clearNewTopicDraft(null);
    mocks.topicList = true;
    mocks.canChat = true;
    mocks.composerAttachments = [];
    mocks.projects = [
      makeProject('proj_older', 'Older Studio', '2026-12-21T00:00:00Z'),
      makeProject('proj_recent', 'Recent Studio', '2026-12-23T12:00:00Z'),
    ];
    mocks.agents = [
      makeAgent('vibey', 'vibey', 'model-alpha'),
      makeAgent('codex', 'codex', 'model-beta'),
      makeAgent('bot_helper', 'vibey', 'model-alpha', {
        handle: 'helper',
        display_name: 'Helper Partner',
        builtin: false,
      }),
    ];
    mocks.defaultAgentName = 'vibey';
    mocks.partners = null;
    mocks.createSessionForProject.mockImplementation(async (projectId: string | null) =>
      makeSession('ses_created_1', projectId),
    );
    mocks.apiFetch.mockResolvedValue({
      ok: true,
      status: 200,
    });
    mocks.uploadWorkbenchAttachment.mockResolvedValue({
      token: 'tok_1',
      name: 'notes.txt',
      mime: 'text/plain',
      size: 12,
    });
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
    clearNewTopicDraft(null);
  });

  it('switch off or without can_chat: redirects away from /topics/new and creates nothing', () => {
    mocks.topicList = false;
    const first = renderNewTopic(['/topics/new']);
    expect(screen.getByTestId('home-route')).toBeTruthy();
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();
    first.unmount();

    mocks.topicList = true;
    mocks.canChat = false;
    renderNewTopic(['/topics/new']);
    expect(screen.getByTestId('home-route')).toBeTruthy();
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();
  });

  it('renders header with only Back and New topic, creates no session on open, binds keyboard inset, and locks picker', async () => {
    renderNewTopic();

    await waitFor(() => expect(screen.getByTestId('mock-route-picker')).toBeTruthy());
    expect(screen.getByRole('heading', { name: 'New topic' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Back' })).toBeTruthy();
    const header = document.querySelector('[data-chat-header]')!;
    expect(header.querySelectorAll('button')).toHaveLength(1);
    expect(mocks.useIosKeyboardInset).toHaveBeenCalled();
    const surfaceRefArg = mocks.useIosKeyboardInset.mock.calls[0]?.[0] as React.RefObject<HTMLDivElement | null>;
    expect(surfaceRefArg?.current).toBe(document.querySelector('[data-new-topic-page]'));

    expect(mocks.createSessionForProject).not.toHaveBeenCalled();
    expect(screen.getByTestId('mock-route-picker').getAttribute('data-agent-locked')).toBe('true');
    // Nothing about a Project: neither one chosen for him nor a way to choose.
    expect(document.querySelector('[data-new-topic-page]')!.textContent).not.toContain('Studio');

    // Nor an Agent: the model is where every chat has it, and that is all.
    expect(document.querySelector('[data-new-topic-page]')!.textContent).not.toContain('codex');
  });

  it('asks for no Project: the topic is created in none, without pinning the default Agent', async () => {
    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Just a thought' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.createSessionForProject.mock.calls).toEqual([[null, {}]]);
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(readNewTopicDraft(null)).toBe('');
  });

  it('works without any Project', async () => {
    mocks.projects = [];
    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'First words ever' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.createSessionForProject).toHaveBeenCalledWith(null, {});
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('puts the topic into the Project whose plus opened the page', async () => {
    renderNewTopic(['/projects', '/topics/new?project=proj_older']);
    await waitFor(() => expect(screen.getByTestId('mock-route-picker').textContent).toBe('model-alpha'));
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Kick off review' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1);
    expect(mocks.createSessionForProject).toHaveBeenCalledWith('proj_older', expect.any(Object));
  });

  it('takes an empty Project in the address for none', async () => {
    renderNewTopic(['/projects', '/topics/new?project=']);
    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Nowhere in particular' } });
    await waitFor(() => expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('send-btn'));
    await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1));
    expect(mocks.createSessionForProject.mock.calls[0][0]).toBeNull();
  });

  it('finishes an already-begun send after leaving the page (clearing draft on success, keeping words on failure)', async () => {
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockImplementationOnce(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );

    const view1 = renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Send then leave' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    // Leave the page immediately while createSession is still in flight, then
    // reopen /topics/new BEFORE the background send finishes.
    view1.unmount();
    const viewReopened = renderNewTopic();
    await waitFor(() =>
      expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Send then leave'),
    );
    expect(screen.getByRole('status').textContent).toContain('Sending…');
    expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      resolveCreate(makeSession('ses_left_ok', 'proj_recent'));
    });

    await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(1));
    expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1);
    expect(readNewTopicDraft(null)).toBe('');
    // The reopened composer clears its text once the background send succeeds so it cannot resend.
    await waitFor(() =>
      expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe(''),
    );
    viewReopened.unmount();

    // Now test failure after leaving: draft keeps the words and error shows on the second visit.
    let resolveFailPost!: (res: unknown) => void;
    mocks.apiFetch.mockImplementationOnce(
      () => new Promise((resolve) => { resolveFailPost = resolve; }),
    );
    const view2 = renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Fail after leave' } });
    fireEvent.click(screen.getByTestId('send-btn'));
    await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(2));

    view2.unmount();
    const viewSecondVisit = renderNewTopic();
    await act(async () => {
      resolveFailPost({ ok: false, status: 400, json: async () => ({ error: 'rejected' }) });
    });

    expect(readNewTopicDraft(null)).toBe('Fail after leave');
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    viewSecondVisit.unmount();
  });

  it('persists uncertain send warning + inspect link across leaving and returning', async () => {
    mocks.apiFetch.mockRejectedValueOnce(new Error('network lost'));
    const view = renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Uncertain draft' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByRole('link')).toBeTruthy());
    expect(screen.getByRole('link').getAttribute('href')).toBe('/chat/ses_created_1');
    expect(readNewTopicUncertain(null)?.sessionId).toBe('ses_created_1');

    // Leave and come back: warning, inspect link, words, and disabled Send remain.
    view.unmount();
    renderNewTopic();
    await waitFor(() => expect(screen.getByRole('link')).toBeTruthy());
    expect(screen.getByRole('link').getAttribute('href')).toBe('/chat/ses_created_1');
    expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Uncertain draft');
    expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(true);

    // Explicitly dismissing the warning clears uncertain state and re-enables Send without auto-resubmitting.
    fireEvent.click(document.querySelector('[data-dismiss-uncertain]')!);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(readNewTopicUncertain(null)).toBeNull();
    expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(false);
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
  });

  it('does not write the old reader’s draft after sign-out or account switch while send is pending', async () => {
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockImplementationOnce(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );

    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Secret reader A text' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    // Another account signs in while the request is in flight.
    act(() => {
      forgetLocalSnapshots();
      setLocalSnapshotPrincipal('reader-b');
    });

    await act(async () => {
      resolveCreate(makeSession('ses_stale_reader', 'proj_recent'));
    });

    // Reader B's draft must remain completely untouched.
    expect(readNewTopicDraft(null)).toBe('');
  });

  it('completes normally on a same-reader authorization refresh during send', async () => {
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockImplementationOnce(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );

    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Same reader refresh' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    // Same reader gets an authorization refresh mid-send.
    act(() => {
      mocks.onAuthorizationChanged?.();
    });

    await act(async () => {
      resolveCreate(makeSession('ses_same_reader', 'proj_recent'));
    });

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    expect(readNewTopicDraft(null)).toBe('');
  });

  it('aborts a hung message POST after 60 s and transitions to the uncertain warning with inspect link', async () => {
    vi.useFakeTimers();
    try {
      mocks.apiFetch.mockImplementationOnce(
        (_url: string, init?: { signal?: AbortSignal }) =>
          new Promise((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
          }),
      );

      renderNewTopic();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Hung post' } });
      fireEvent.click(screen.getByTestId('send-btn'));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      await act(async () => {
        vi.advanceTimersByTime(60_000);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByRole('link').getAttribute('href')).toBe('/chat/ses_created_1');
      expect(readNewTopicUncertain(null)?.sessionId).toBe('ses_created_1');
    } finally {
      vi.useRealTimers();
    }
  });

  it('times out a hung session create after 60 s and ends as failed while keeping the draft', async () => {
    vi.useFakeTimers();
    try {
      mocks.createSessionForProject.mockImplementationOnce(() => new Promise(() => {}));

      renderNewTopic();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Hung create' } });
      fireEvent.click(screen.getByTestId('send-btn'));
      await act(async () => {
        await Promise.resolve();
      });

      await act(async () => {
        vi.advanceTimersByTime(60_000);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByRole('alert')).toBeTruthy();
      expect(readNewTopicUncertain(null)).toBeNull();
      expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Hung create');
      expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ['is no longer the latest', true, 'proj_recent'],
    ['is gone, in none and never in another', false, null],
  ])('puts the topic, when the Project of the plus %s, where it belongs', async (_when, stays, place) => {
    const tree = () => (
      <MemoryRouter initialEntries={['/projects', '/topics/new?project=proj_recent']} initialIndex={1}>
        <Routes>
          <Route path="/topics/new" element={<NewTopicPage />} />
          <Route path="/chat/:id" element={<div data-testid="chat-gone" />} />
        </Routes>
      </MemoryRouter>
    );
    const view = render(tree());
    mocks.projects = [
      makeProject('proj_older', 'Older Studio', '2026-12-23T20:00:00Z'),
      ...(stays ? [makeProject('proj_recent', 'Recent Studio', '2026-12-23T12:00:00Z')] : []),
    ];
    view.rerender(tree());

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Where does it go' } });
    await waitFor(() => expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('send-btn'));
    await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1));
    expect(mocks.createSessionForProject.mock.calls[0][0]).toBe(place);
  });

  it('pins a selectable Agent when a Project default is a Bot Agent or global default is unset', async () => {
    mocks.defaultAgentName = null;
    mocks.projects = [
      makeProject('proj_bot_def', 'Bot Default Project', '2026-12-23T12:00:00Z', {
        agent_backend: 'vibey',
        agent_id: 'agent_bot_helper',
        agent_name: 'bot_helper',
        agent_variant: 'vibey',
        model: 'model-alpha',
        reasoning_effort: 'medium',
      }),
    ];

    renderNewTopic(['/projects', '/topics/new?project=proj_bot_def']);
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Check agent' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1));
    expect(mocks.createSessionForProject).toHaveBeenCalledWith(
      'proj_bot_def',
      expect.objectContaining({ agent_name: 'vibey' }),
    );
  });

  it('keeps draft across transient null principal and clears on real sign-out or another reader', () => {
    writeNewTopicDraft(null, 'Keep across outage');
    setLocalSnapshotPrincipal(null);
    expect(readNewTopicDraft(null)).toBe('Keep across outage');

    setLocalSnapshotPrincipal('reader-b');
    expect(readNewTopicDraft(null)).toBe('');

    writeNewTopicDraft(null, 'Reader B draft');
    forgetLocalSnapshots();
    expect(readNewTopicDraft(null)).toBe('');
  });

  it('reseeds the stored draft on cold reload once the first reader principal becomes known', async () => {
    // Seed reader-cold's draft in sessionStorage, then simulate cold boot with null principal.
    setLocalSnapshotPrincipal('reader-cold');
    writeNewTopicDraft(null, 'Saved before reload');
    forgetLocalSnapshots();
    window.sessionStorage.setItem('avibe:new-topic-draft:v1:reader-cold', 'Saved before reload');
    setLocalSnapshotPrincipal(null);

    renderNewTopic();
    expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('');

    act(() => {
      setLocalSnapshotPrincipal('reader-cold');
    });

    await waitFor(() =>
      expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Saved before reload'),
    );
  });

  it('double tap during in-flight send creates only one chat and failed send keeps words and staged files', async () => {
    mocks.composerAttachments = [
      {
        localId: 'att_1',
        name: 'notes.txt',
        mime: 'text/plain',
        size: 12,
        status: 'ready',
        file: new File(['hello'], 'notes.txt', { type: 'text/plain' }),
      } as ComposerAttachment,
    ];
    mocks.apiFetch.mockResolvedValueOnce({
      ok: false,
      status: 400,
      json: async () => ({ error: 'bad request' }),
    });

    const view = renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Keep my draft' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Keep my draft');
    expect(screen.getByTestId('staged-files-count').textContent).toBe('1');
    view.unmount();

    // Double tap during in-flight create spawns only one chat.
    clearNewTopicDraft(null);
    mocks.composerAttachments = [];
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockClear();
    mocks.apiFetch.mockClear();
    mocks.createSessionForProject.mockImplementationOnce(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );

    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Hello once' } });
    fireEvent.click(screen.getByTestId('send-btn'));
    fireEvent.click(screen.getByTestId('send-btn'));

    await act(async () => {
      resolveCreate(makeSession('ses_once', 'proj_recent'));
    });

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1);
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
  });

  describe('with a partner', () => {
    const partner = (handle: string, name: string, spokeAt?: string) => ({
      handle, display_name: name, avatar: null, role: '', agent_name: `bot_${handle}`, session_id: `ses_${handle}`,
      builtin: handle === 'main', hide_details: true, ...(spokeAt ? { last_user_message_at: spokeAt } : {}),
    } as Bot);
    const write = (text: string) => {
      fireEvent.change(screen.getByLabelText('message-input'), { target: { value: text } });
      fireEvent.click(screen.getByTestId('send-btn'));
    };
    beforeEach(() => {
      mocks.partners = [
        partner('main', 'Vibey', '2026-12-24T10:00:00Z'),
        partner('product', 'Product', '2026-12-24T12:00:00Z'),
        partner('cso', 'Security'),
      ];
    });

    const input = () => screen.getByLabelText('message-input') as HTMLTextAreaElement;

    it('stands there with the partner of the address, asks for nothing, and sends nothing but the partner', async () => {
      renderNewTopic(['/projects', '/topics/new?with=product']);
      expect(screen.getByRole('heading', { name: 'Product' })).toBeTruthy();
      // Back, the partner's own model, and Send.
      expect(document.querySelector('[data-route-picker-skeleton]')).toBeTruthy();
      expect((await screen.findByTestId('mock-route-picker')).textContent).toBe('model of ses_product');
      expect(document.querySelectorAll('[data-new-topic-page] button')).toHaveLength(3);

      write('A thought');
      await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
      expect(mocks.createSessionForProject.mock.calls).toEqual([[null, { partner: 'product' }]]);
    });

    it.each(['', '&project=proj_1'])('picks the model for the partner, as in its chat (%s)', async (place) => {
      renderNewTopic(['/projects', `/topics/new?with=product${place}`]);
      fireEvent.click(await screen.findByTestId('mock-route-picker'));
      expect(screen.getByTestId('mock-route-picker').textContent).toBe('another');
      await waitFor(() => expect(stableApi.updateSession).toHaveBeenCalledWith('ses_product', { model: 'another' }));
      expect(screen.getByTestId('mock-route-picker').getAttribute('data-agent-locked')).toBe('true');
      expect(mocks.createSessionForProject).not.toHaveBeenCalled();
    });

    it('sends a file to the partner, into the topic it begins, also without words', async () => {
      const file = new File(['hello'], 'notes.txt', { type: 'text/plain' });
      mocks.composerAttachments = [{ localId: 'att_1', name: 'notes.txt', mime: 'text/plain', size: 5, status: 'ready', file } as ComposerAttachment];
      renderNewTopic(['/projects', '/topics/new?with=product']);
      fireEvent.click(await screen.findByTestId('send-btn'));

      await waitFor(() => expect(mocks.apiFetch).toHaveBeenCalledTimes(1));
      const [{ value: created }] = mocks.createSessionForProject.mock.settledResults as { value: WorkbenchSession }[];
      const [{ value: uploaded }] = mocks.uploadWorkbenchAttachment.mock.settledResults;
      expect(mocks.createSessionForProject.mock.calls).toEqual([[null, { partner: 'product' }]]);
      expect(mocks.uploadWorkbenchAttachment.mock.calls).toEqual([[created.id, file, 'att_1']]);
      const [url, init] = mocks.apiFetch.mock.calls[0] as [string, RequestInit];
      expect(url).toBe(`/api/sessions/${created.id}/messages`);
      expect(JSON.parse(init.body as string).content.attachments).toEqual([uploaded]);
    });

    it('lets him write and send before the Agents are read: the partner needs none', async () => {
      stableApi.listVibeAgents.mockImplementationOnce(() => new Promise(() => {}));
      renderNewTopic(['/projects', '/topics/new?with=cso']);
      expect(input().disabled).toBe(false);
      write('Right away');
      await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledWith(null, { partner: 'cso' }));
    });

    it('goes into the Project of the plus', async () => {
      renderNewTopic(['/projects', '/topics/new?with=cso&project=proj_older']);
      write('Look at this');
      await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1));
      expect(mocks.createSessionForProject.mock.calls).toEqual([['proj_older', { partner: 'cso' }]]);
    });

    it('keeps the words begun for one partner out of the page of another', async () => {
      const first = renderNewTopic(['/projects', '/topics/new?with=product']);
      fireEvent.change(input(), { target: { value: 'Only for Product' } });
      first.unmount();

      const second = renderNewTopic(['/projects', '/topics/new?with=cso']);
      expect(input().value).toBe('');
      second.unmount();
      const third = renderNewTopic(['/projects', '/topics/new']);
      expect(input().value).toBe('');
      third.unmount();

      renderNewTopic(['/projects', '/topics/new?with=product']);
      expect(input().value).toBe('Only for Product');
      act(() => { forgetLocalSnapshots(); });
      expect(input().value).toBe('');
      expect(readNewTopicDraft('product')).toBe('');
    });

    it('keeps the words begun in one Project out of another, and of none', async () => {
      const first = renderNewTopic(['/projects', '/topics/new?with=product&project=proj_older']);
      fireEvent.change(input(), { target: { value: 'About Older Studio' } });
      first.unmount();
      for (const address of ['/topics/new?with=product', '/topics/new?with=product&project=proj_recent']) {
        const other = renderNewTopic(['/projects', address]);
        expect(input().value).toBe('');
        other.unmount();
      }
      renderNewTopic(['/projects', '/topics/new?with=product&project=proj_older']);
      expect(input().value).toBe('About Older Studio');
      act(() => { forgetLocalSnapshots(); });
    });

    it('does not lock the page of one partner while a send to another is under way', async () => {
      mocks.createSessionForProject.mockImplementationOnce(() => new Promise(() => {}));
      const first = renderNewTopic(['/projects', '/topics/new?with=product']);
      write('Slow one');
      await waitFor(() => expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1));
      first.unmount();

      renderNewTopic(['/projects', '/topics/new?with=cso']);
      expect(document.querySelector('[data-new-topic-sending]')).toBeNull();
      write('Meanwhile');
      await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    });

    it('says that a partner is gone and sends nothing, keeping the words', async () => {
      renderNewTopic(['/projects', '/topics/new?with=removed']);
      expect(screen.getByRole('alert').textContent).toContain('no longer here');
      write('To nobody');
      expect(input().value).toBe('To nobody');
      expect(mocks.createSessionForProject).not.toHaveBeenCalled();
    });
  });
});
