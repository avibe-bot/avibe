// @vitest-environment jsdom
import * as React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import '@/i18n';
import i18n from '@/i18n';
import type { VibeAgentBrief, WorkbenchMessage, WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import { setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import type { ComposerAttachment } from '../Composer';
import { clearNewTopicDraft, readNewTopicDraft, writeNewTopicDraft } from './newTopicDraft';
import { clearNewTopicRouteSeeds, readNewTopicRouteSeed } from './topicSeed';
import { NewTopicPage } from './NewTopicPage';

const mocks = vi.hoisted(() => ({
  topicList: true,
  projects: [] as WorkbenchProject[],
  agents: [] as VibeAgentBrief[],
  defaultAgentName: 'vibey' as string | null,
  createSessionForProject: vi.fn(),
  apiFetch: vi.fn(),
  uploadWorkbenchAttachment: vi.fn(),
  recordLocalStoreSession: vi.fn(async () => undefined),
  recordLocalStoreStreamRow: vi.fn(async () => undefined),
  useIosKeyboardInset: vi.fn(),
  composerAttachments: [] as ComposerAttachment[],
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    topicList: mocks.topicList,
    capabilities: {
      can_chat: true,
      can_manage_projects: true,
      can_use_files: true,
      can_manage_instance: true,
      can_manage_workspace: true,
    },
  }),
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({
    listed: true,
    bots: [
      {
        handle: 'helper',
        display_name: 'Helper Partner',
        agent_name: 'bot_helper',
        builtin: false,
      },
    ],
  }),
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({
    runNavigation: (fn: () => void) => fn(),
  }),
}));

const stableApi = {
  listVibeAgents: vi.fn(async () => ({
    agents: mocks.agents,
    default_agent_name: mocks.defaultAgentName,
  })),
  connectWorkbenchEvents: vi.fn(() => () => undefined),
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

vi.mock('@/lib/localStore', () => ({
  beginLocalStoreRead: () => ({ sessionId: 'ses_new', observedAt: Date.now(), streamToken: 0 }),
  recordLocalStoreSession: (...args: unknown[]) => mocks.recordLocalStoreSession(...args),
  recordLocalStoreStreamRow: (...args: unknown[]) => mocks.recordLocalStoreStreamRow(...args),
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
      <button type="button" data-testid="mock-route-picker" data-agent-locked={String(Boolean(props.agentLocked))}>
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

function makeProject(id: string, displayName: string, lastActiveAt: string): WorkbenchProject {
  return {
    id,
    scope_id: `avibe::project::${id}`,
    display_name: displayName,
    folder_path: `/tmp/${id}`,
    created_at: '2026-12-20T00:00:00Z',
    last_active_at: lastActiveAt,
    archived: false,
    capabilities: { can_chat: true, has_folder: true },
  };
}

function makeAgent(name: string, backend: string, model: string, bot?: { handle: string; display_name: string; builtin: boolean }): VibeAgentBrief {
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

function makeSession(id: string, projectId: string): WorkbenchSession {
  return {
    id,
    scope_id: `avibe::project::${projectId}`,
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
  const seed = readNewTopicRouteSeed(id);
  return (
    <div
      data-testid="chat-route"
      data-session-id={id}
      data-seeded-text={seed?.message?.text ?? ''}
      data-has-history-state={String(location.state != null)}
    >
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
    clearNewTopicDraft();
    clearNewTopicRouteSeeds();
    setLocalSnapshotPrincipal('reader-a');
    mocks.topicList = true;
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
    mocks.createSessionForProject.mockImplementation(async (projectId: string) =>
      makeSession('ses_created_1', projectId),
    );
    mocks.apiFetch.mockResolvedValue({
      ok: true,
      status: 200,
      json: async (): Promise<WorkbenchMessage> => ({
        id: 'msg_first_1',
        scope_id: 'avibe::project::proj_older',
        session_id: 'ses_created_1',
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        author_id: null,
        author_name: null,
        native_message_id: null,
        parent_native_message_id: null,
        text: 'Kick off review',
        content: {},
        metadata: {},
        created_at: '2026-12-23T12:05:00Z',
        updated_at: '2026-12-23T12:05:00Z',
        delivered_at: null,
        read_at: null,
      }),
    });
    mocks.uploadWorkbenchAttachment.mockResolvedValue({ token: 'tok_1', name: 'notes.txt', mime: 'text/plain', size: 12 });
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
    clearNewTopicDraft();
    clearNewTopicRouteSeeds();
  });

  it('switch off: redirects away from /topics/new and creates nothing', () => {
    mocks.topicList = false;
    renderNewTopic(['/topics/new']);
    expect(screen.getByTestId('home-route')).toBeTruthy();
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();
  });

  it('renders header with only Back and New topic, creates no session on open, and locks composer picker to model only', async () => {
    renderNewTopic();

    await waitFor(() => expect(screen.getByTestId('mock-route-picker')).toBeTruthy());
    expect(screen.getByRole('heading', { name: 'New topic' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Back' })).toBeTruthy();
    // Header has no Show Page / ⋯ / rename / archive controls.
    const header = document.querySelector('[data-chat-header]')!;
    expect(header.querySelectorAll('button')).toHaveLength(1);
    // Mobile keyboard inset hook is bound to the fixed full-viewport surface.
    expect(mocks.useIosKeyboardInset).toHaveBeenCalled();
    const surfaceRefArg = mocks.useIosKeyboardInset.mock.calls[0]?.[0] as React.RefObject<HTMLDivElement | null>;
    expect(surfaceRefArg?.current).toBe(document.querySelector('[data-new-topic-page]'));

    // No session created before first message!
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();

    // Composer route picker hides Agent name via agentLocked=true.
    expect(screen.getByTestId('mock-route-picker').getAttribute('data-agent-locked')).toBe('true');

    // Default Project chip picks the most recently used Project.
    expect(document.querySelector('[data-new-topic-project-chip]')?.textContent).toContain('Recent Studio');

    // Who chip lists Agents only (Bot-owned agent `bot_helper` excluded).
    fireEvent.click(document.querySelector('[data-new-topic-agent-chip]')!);
    expect(document.querySelector('[data-new-topic-agent-option="vibey"]')).toBeTruthy();
    expect(document.querySelector('[data-new-topic-agent-option="codex"]')).toBeTruthy();
    expect(document.querySelector('[data-new-topic-agent-option="bot_helper"]')).toBeNull();
  });

  it('honors ?project= pre-selection, creates chat ONLY on send under final Project, seeds message, and replaces history', async () => {
    renderNewTopic(['/projects', '/topics/new?project=proj_older']);

    await waitFor(() =>
      expect(document.querySelector('[data-new-topic-project-chip]')?.textContent).toContain('Older Studio'),
    );

    // Switch Project before sending -> chat must be created in Recent Studio, never Older Studio.
    fireEvent.click(document.querySelector('[data-new-topic-project-chip]')!);
    fireEvent.click(document.querySelector('[data-new-topic-project-option="proj_recent"]')!);
    expect(document.querySelector('[data-new-topic-project-chip]')?.textContent).toContain('Recent Studio');
    expect(mocks.createSessionForProject).not.toHaveBeenCalled();

    // Type and send.
    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Kick off review' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByTestId('chat-route')).toBeTruthy());
    expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1);
    expect(mocks.createSessionForProject).toHaveBeenCalledWith('proj_recent', expect.any(Object));
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    // ChatPage receives the reader-scoped seeded first message immediately
    // (nothing sensitive stored in router history state), and switching reader
    // invalidates it immediately.
    const chatEl = screen.getByTestId('chat-route');
    expect(chatEl.getAttribute('data-session-id')).toBe('ses_created_1');
    expect(chatEl.getAttribute('data-seeded-text')).toBe('Kick off review');
    expect(chatEl.getAttribute('data-has-history-state')).toBe('false');
    expect(mocks.recordLocalStoreSession).toHaveBeenCalledTimes(1);
    expect(mocks.recordLocalStoreStreamRow).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'msg_first_1', text: 'Kick off review' }),
    );
    // Draft is cleared after successful send.
    expect(readNewTopicDraft()).toBe('');

    // Switching to another signed-in reader invalidates the route seed immediately.
    setLocalSnapshotPrincipal('reader-b');
    expect(readNewTopicRouteSeed('ses_created_1')).toBeNull();
  });

  it('keeps words and staged files on failed send, and surfaces uncertain result without duplicating chat on double tap', async () => {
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

    renderNewTopic();
    await waitFor(() => expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).disabled).toBe(false));

    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Keep my draft' } });
    fireEvent.click(screen.getByTestId('send-btn'));

    // Failed send preserves words and files.
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Keep my draft');
    expect(screen.getByTestId('staged-files-count').textContent).toBe('1');

    // Network loss produces unknown/uncertain result with inspect link and disables resend.
    mocks.apiFetch.mockRejectedValueOnce(new Error('network lost'));
    fireEvent.click(screen.getByTestId('send-btn'));

    await waitFor(() => expect(screen.getByRole('link')).toBeTruthy());
    expect(screen.getByRole('link').getAttribute('href')).toBe('/chat/ses_created_1');
    expect((screen.getByTestId('send-btn') as HTMLButtonElement).disabled).toBe(true);
  });

  it('double tap during in-flight send creates only one chat', async () => {
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockImplementation(
      () =>
        new Promise<WorkbenchSession>((resolve) => {
          resolveCreate = resolve;
        }),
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

  it('preserves draft when leaving the page and returning', async () => {
    writeNewTopicDraft('Saved before leaving');
    renderNewTopic();

    await waitFor(() =>
      expect((screen.getByLabelText('message-input') as HTMLTextAreaElement).value).toBe('Saved before leaving'),
    );
    fireEvent.change(screen.getByLabelText('message-input'), { target: { value: 'Updated draft' } });
    expect(readNewTopicDraft()).toBe('Updated draft');
  });
});
