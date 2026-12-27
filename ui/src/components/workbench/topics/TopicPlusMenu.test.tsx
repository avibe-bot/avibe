// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import '@/i18n';
import i18n from '@/i18n';
import type { ApiContextType, WorkbenchProject } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import type { Bot } from '@/lib/bots';
import { useRef } from 'react';
import { resetPendingTopicsForTests } from '@/lib/pendingTopicCreate';
import { NewTopicPicker, type NewTopicPickerHandle } from './NewTopicPicker';
import { TopicPlusMenu } from './TopicPlusMenu';

const mocks = vi.hoisted(() => ({
  capabilities: { can_chat: true, can_manage_projects: true, can_use_files: true },
  bots: [] as Bot[],
  loaded: true,
  owner: true,
  mainBotUnavailable: null as string | null,
  authorize: vi.fn(() => ({ runNavigation: (go: () => void) => go() }) as { runNavigation: (go: () => void) => void } | null),
  carry: vi.fn(),
  createSession: vi.fn(async (payload: Record<string, unknown>) => ({
    id: payload.partner ? `top_${String(payload.partner)}` : 'ses_temp_1',
    project_id: (payload.project_id as string | null) ?? null,
    partner: (payload.partner as string | undefined) ?? undefined,
    visibility: payload.partner ? 'topic' : 'foreground',
    metadata: { opened_empty_by: 'local' },
  })),
  discardEmptySession: vi.fn(async () => ({ ok: true, deleted: true })),
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: mocks.capabilities }),
}));
vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({
    bots: mocks.bots,
    loaded: mocks.loaded,
    canManage: mocks.owner,
    mainBotUnavailable: mocks.mainBotUnavailable,
    displayName: (bot: Bot) => bot.display_name,
  }),
}));
vi.mock('@/context/useUnsavedChangesActionGuard', () => ({ useUnsavedChangesActionGuard: () => mocks.authorize }));
vi.mock('@/lib/routeSurfaceActivity', () => ({ useRouteSurfaceActive: () => true }));
vi.mock('@/lib/softKeyboard', async (original) => ({
  ...await original<typeof import('@/lib/softKeyboard')>(),
  carrySoftKeyboard: () => mocks.carry(document.querySelector('[data-new-topic-picker][data-state="open"]') !== null),
}));
vi.mock('../LazyNewProjectDialog', () => {
  const Dialog = ({ onCreated }: { onCreated: (project: WorkbenchProject) => void }) => (
    <div role="dialog" aria-label="mock-new-project">
      <button type="button" onClick={() => onCreated({ id: 'proj_created' } as WorkbenchProject)}>Confirm create</button>
    </div>
  );
  return { LazyNewProjectDialog: Object.assign(Dialog, { preload: vi.fn(async () => undefined) }) };
});

const bot = (handle: string, name: string, added = '2026-11-01T00:00:00Z') =>
  ({ handle, display_name: name, avatar: null, builtin: handle === 'main', session_id: `ses_${handle}`, created_at: added } as Bot);

function Where() {
  const location = useLocation();
  return <output data-testid="where">{location.pathname + location.search}</output>;
}

const show = (plus: React.ReactNode) =>
  render(
    <ApiContext.Provider value={{ createSession: mocks.createSession, discardEmptySession: mocks.discardEmptySession } as unknown as ApiContextType}>
      <MemoryRouter initialEntries={['/projects']}>
        <Where />
        <Routes>
          <Route path="/projects" element={plus} />
          <Route path="/chat/:sessionId" element={null} />
        </Routes>
      </MemoryRouter>
    </ApiContext.Provider>,
  );

const where = () => screen.getByTestId('where').textContent;
const faces = () => [...document.querySelectorAll('[data-new-topic-with]')].map((face) => face.textContent);
const face = (handle: string) => document.querySelector(`[data-new-topic-with="${handle}"]`)!;
const pressPlus = () => fireEvent.click(document.querySelector('[data-topics-plus]')!);

function ProjectPlus() {
  const picker = useRef<NewTopicPickerHandle>(null);
  return (
    <>
      <button type="button" onClick={(event) => picker.current?.open({ project: { id: 'proj_a', display_name: 'Avibe' }, anchor: event.currentTarget })}>
        project plus
      </button>
      <NewTopicPicker ref={picker} presentation="popover" />
    </>
  );
}

describe('the plus of the one list', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    resetPendingTopicsForTests();
    mocks.capabilities = { can_chat: true, can_manage_projects: true, can_use_files: true };
    // As the server lists them: by when he last wrote to each.
    mocks.bots = [bot('main', 'Main', '2026-12-01T00:00:00Z'), bot('cso', 'Security', '2026-11-20T00:00:00Z'), bot('product', 'Product', '2026-11-08T00:00:00Z')];
    mocks.loaded = true;
    mocks.owner = true;
    mocks.mainBotUnavailable = null;
    await i18n.changeLanguage('zh');
  });
  afterEach(cleanup);

  it.each(['phone', 'sidebar'] as const)('asks with whom, the main partner first and then as they were added, and one tap on a face leads to the topic (%s)', (variant) => {
    show(<TopicPlusMenu variant={variant} />);
    pressPlus();
    expect(screen.getByRole('dialog', { name: '和谁聊' })).toBeTruthy();
    expect(faces()).toEqual([expect.stringContaining('Main'), expect.stringContaining('Product'), expect.stringContaining('Security'), '临时 Agent']);

    fireEvent.click(face('product'));
    expect(where()).toMatch(/^\/chat\/__new_/);
    expect(mocks.createSession).toHaveBeenCalledWith(
      { partner: 'product', project_id: null, reuse_empty: true },
      { handleError: false },
    );
  });

  it('keeps every face at its place, whoever he spoke with last', () => {
    show(<TopicPlusMenu />);
    pressPlus();
    const before = faces();
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    mocks.bots = [mocks.bots[0], mocks.bots[2], mocks.bots[1]];
    pressPlus();
    expect(faces()).toEqual(before);
  });

  it.each(['phone', 'sidebar'] as const)('raises the keyboard within the tap, once the picker has let go of focus (%s)', (variant) => {
    show(<TopicPlusMenu variant={variant} />);
    pressPlus();
    fireEvent.click(face('main'));
    expect(mocks.carry.mock.calls).toEqual([[false]]);
  });

  it('gives focus back to the plus only when it has nowhere to be', async () => {
    show(<><TopicPlusMenu variant="sidebar" /><textarea aria-label="composer" /></>);
    const plus = document.querySelector<HTMLElement>('[data-topics-plus]')!;
    await userEvent.click(plus);
    await userEvent.keyboard('{Escape}');
    await waitFor(() => expect(document.activeElement).toBe(plus));

    await userEvent.click(plus);
    await userEvent.click(screen.getByLabelText('composer'));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(document.querySelector('[data-new-topic-picker]')).toBeNull();
    expect(document.activeElement).toBe(screen.getByLabelText('composer'));
  });

  it('leads to a temporary Agent, creating it immediately', () => {
    show(<TopicPlusMenu />);
    pressPlus();
    fireEvent.click(face(''));
    expect(where()).toMatch(/^\/chat\/__new_/);
    expect(mocks.createSession).toHaveBeenCalledWith(
      { project_id: null, reuse_empty: true },
      { handleError: false },
    );
  });

  it('beside a Project says so, puts the topic there, and offers no new Project', () => {
    show(<ProjectPlus />);
    fireEvent.click(screen.getByText('project plus'));
    expect(screen.getByRole('dialog', { name: '在 Avibe 里新开' })).toBeTruthy();
    expect(screen.queryByText('新项目')).toBeNull();
    fireEvent.click(face('cso'));
    expect(where()).toMatch(/^\/chat\/__new_/);
    expect(mocks.createSession).toHaveBeenCalledWith(
      { partner: 'cso', project_id: 'proj_a', reuse_empty: true },
      { handleError: false },
    );
  });

  it('closes with a second press of the same plus', async () => {
    show(<ProjectPlus />);
    await userEvent.click(screen.getByText('project plus'));
    expect(faces()).toHaveLength(4);
    // The whole press, whose first half already counts as one outside the popover.
    await userEvent.click(screen.getByText('project plus'));
    expect(document.querySelector('[data-new-topic-picker][data-state="open"]')).toBeNull();
    expect(where()).toBe('/projects');
  });

  it('opens the new-Project dialog from the row below the faces', () => {
    const created = vi.fn();
    show(<TopicPlusMenu onProjectCreated={created} />);
    pressPlus();
    fireEvent.click(screen.getByText('新项目'));
    fireEvent.click(screen.getByText('Confirm create'));
    expect(created).toHaveBeenCalledWith(expect.objectContaining({ id: 'proj_created' }));
    expect(where()).toBe('/projects');
  });

  it('goes straight to the page where there is nobody to choose from', () => {
    mocks.owner = false;
    mocks.capabilities = { can_chat: true, can_manage_projects: false, can_use_files: false };
    show(<TopicPlusMenu />);
    pressPlus();
    expect(where()).toMatch(/^\/chat\/__new_/);
    expect(mocks.createSession).toHaveBeenCalledWith(
      { project_id: null, reuse_empty: true },
      { handleError: false },
    );
  });

  it('keeps places while the partners are not read yet, and offers no main partner that cannot answer', async () => {
    mocks.loaded = false;
    const view = show(<TopicPlusMenu />);
    pressPlus();
    expect(document.querySelectorAll('[data-new-topic-face-pending]').length).toBeGreaterThan(0);
    expect(faces()).toEqual([]);
    view.unmount();

    mocks.loaded = true;
    mocks.mainBotUnavailable = 'builtin_agent_unavailable';
    show(<TopicPlusMenu />);
    pressPlus();
    expect(document.querySelector('[data-new-topic-with="main"]')).toBeNull();
    await act(async () => undefined);
  });

  it('stays where it is when he would rather keep his unsaved changes', async () => {
    mocks.authorize.mockReturnValueOnce(null);
    show(<TopicPlusMenu />);
    pressPlus();
    fireEvent.click(face('main'));
    expect(where()).toBe('/projects');
    expect(faces()).toHaveLength(4);
    await waitFor(() => expect(mocks.carry).not.toHaveBeenCalled());
  });

  it('is not there for a reader who cannot chat', () => {
    mocks.capabilities = { can_chat: false, can_manage_projects: false, can_use_files: false };
    show(<TopicPlusMenu />);
    expect(document.querySelector('[data-topics-plus]')).toBeNull();
  });
});
