// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import '@/i18n';
import i18n from '@/i18n';
import type { WorkbenchProject } from '@/context/ApiContext';
import { NewSessionSheetContext } from '@/context/NewSessionSheetContext';
import { TopicPlusMenu } from './TopicPlusMenu';

const mocks = vi.hoisted(() => ({
  capabilities: {
    can_chat: true,
    can_manage_projects: true,
    can_use_files: true,
    can_manage_instance: true,
    can_manage_workspace: true,
  },
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: mocks.capabilities,
  }),
}));

vi.mock('@/lib/routeSurfaceActivity', () => ({
  useRouteSurfaceActive: () => true,
}));

vi.mock('../LazyNewProjectDialog', () => {
  const Dialog = ({
    onClose,
    onCreated,
  }: {
    onClose: () => void;
    onCreated: (project: WorkbenchProject) => void;
  }) => (
    <div role="dialog" aria-label="mock-new-project">
      <button
        type="button"
        onClick={() =>
          onCreated({
            id: 'proj_created',
            scope_id: 'avibe::project::proj_created',
            display_name: 'Created Project',
            folder_path: '/tmp/created',
            created_at: '2026-12-23T00:00:00Z',
            last_active_at: null,
            archived: false,
            capabilities: { can_chat: true, has_folder: true },
          })
        }
      >
        Confirm create
      </button>
      <button type="button" onClick={onClose}>
        Dismiss
      </button>
    </div>
  );
  return {
    LazyNewProjectDialog: Object.assign(Dialog, { preload: vi.fn(async () => undefined) }),
  };
});

describe('TopicPlusMenu', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    mocks.capabilities = {
      can_chat: true,
      can_manage_projects: true,
      can_use_files: true,
      can_manage_instance: true,
      can_manage_workspace: true,
    };
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
  });

  it('offers New topic and New project in order and opens shipped NewProjectDialog', () => {
    const onNewTopic = vi.fn();
    const onProjectCreated = vi.fn();

    render(<TopicPlusMenu variant="phone" onNewTopic={onNewTopic} onProjectCreated={onProjectCreated} />);

    fireEvent.click(screen.getByRole('button', { name: 'New' }));
    const items = screen
      .getAllByRole('button')
      .filter((el) => el.hasAttribute('data-topics-plus-item'));
    expect(items.map((el) => el.getAttribute('data-topics-plus-item'))).toEqual(['topic', 'project']);
    expect(items[0].textContent).toBe('New topic');
    expect(items[1].textContent).toBe('New project');

    fireEvent.click(items[0]);
    expect(onNewTopic).toHaveBeenCalledTimes(1);

    // Reopen and choose New project -> opens shipped NewProjectDialog.
    fireEvent.click(screen.getByRole('button', { name: 'New' }));
    fireEvent.click(screen.getByRole('button', { name: 'New project' }));
    expect(screen.getByRole('dialog', { name: 'mock-new-project' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Confirm create' }));
    expect(onProjectCreated).toHaveBeenCalledWith(expect.objectContaining({ id: 'proj_created' }));
  });

  it('falls back to the shipped new-session sheet when onNewTopic is omitted', () => {
    const openSheet = vi.fn();
    render(
      <NewSessionSheetContext.Provider value={openSheet}>
        <TopicPlusMenu variant="sidebar" />
      </NewSessionSheetContext.Provider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'New' }));
    fireEvent.click(screen.getByRole('button', { name: 'New topic' }));
    expect(openSheet).toHaveBeenCalledTimes(1);
  });

  it('renders nothing when the user can neither chat nor create projects', () => {
    mocks.capabilities = {
      can_chat: false,
      can_manage_projects: false,
      can_use_files: false,
      can_manage_instance: false,
      can_manage_workspace: false,
    };
    const { container } = render(<TopicPlusMenu onNewTopic={vi.fn()} />);
    expect(container.firstChild).toBeNull();
  });
});
