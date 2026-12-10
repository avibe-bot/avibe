/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchProject } from '../../context/ApiContext';
import { ProjectSettingsDialog } from './ProjectSettingsDialog';

const api = vi.hoisted(() => ({
  listVibeAgents: vi.fn(),
}));
const agentsMdSpy = vi.hoisted(() => vi.fn());

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsActions: () => ({
    setProjectDefaultAgent: vi.fn(),
    isSavingDefaultAgent: () => false,
    updateProjectDescription: vi.fn(),
  }),
}));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_projects: true },
  }),
}));
vi.mock('./AgentRoutePicker', () => ({
  AgentRoutePicker: () => <div data-testid="agent-route-picker" />,
}));
vi.mock('./ProjectAgentsMdDialog', () => ({
  ProjectAgentsMdDialog: (props: { open: boolean }) => {
    agentsMdSpy(props.open);
    return props.open ? <div data-testid="agents-md-dialog" /> : null;
  },
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const project: WorkbenchProject = {
  id: 'proj_1',
  scope_id: 'avibe::project::proj_1',
  display_name: 'Alpha',
  folder_path: '/tmp/alpha',
  created_at: '2026-11-01T00:00:00Z',
  last_active_at: null,
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

beforeEach(() => {
  api.listVibeAgents.mockResolvedValue({ agents: [] });
  agentsMdSpy.mockClear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('ProjectSettingsDialog lazy mount and AGENTS.md delegation', () => {
  it('short-circuits before effects and dialogs when closed', () => {
    const { container } = render(
      <ProjectSettingsDialog project={project} open={false} onClose={vi.fn()} />,
    );
    expect(container.innerHTML).toBe('');
    expect(api.listVibeAgents).not.toHaveBeenCalled();
    expect(agentsMdSpy).not.toHaveBeenCalled();
  });

  it('delegates AGENTS.md editing to the caller without mounting a duplicate dialog', async () => {
    const onEditAgentsMd = vi.fn();
    render(
      <ProjectSettingsDialog
        project={project}
        open
        onClose={vi.fn()}
        onEditAgentsMd={onEditAgentsMd}
      />,
    );

    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalledTimes(1));
    expect(agentsMdSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'projectSettings.guidance.button' }));
    expect(onEditAgentsMd).toHaveBeenCalledTimes(1);
    expect(agentsMdSpy).not.toHaveBeenCalled();
  });

  it('stays mounted after first open for close animation and refetches with a fresh draft on reopen', async () => {
    const view = render(
      <ProjectSettingsDialog project={{ ...project, description: 'Saved desc' }} open={false} onClose={vi.fn()} />,
    );
    expect(api.listVibeAgents).not.toHaveBeenCalled();

    view.rerender(
      <ProjectSettingsDialog project={{ ...project, description: 'Saved desc' }} open onClose={vi.fn()} />,
    );
    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalledTimes(1));

    const input = screen.getByPlaceholderText('projectSettings.descriptionField.placeholder') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'Unsaved draft' } });
    expect(input.value).toBe('Unsaved draft');

    // Closing does not re-fetch; reopening re-fetches and resets the unsaved draft.
    view.rerender(
      <ProjectSettingsDialog project={{ ...project, description: 'Saved desc' }} open={false} onClose={vi.fn()} />,
    );
    expect(api.listVibeAgents).toHaveBeenCalledTimes(1);

    view.rerender(
      <ProjectSettingsDialog project={{ ...project, description: 'Saved desc' }} open onClose={vi.fn()} />,
    );
    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalledTimes(2));
    const reopenedInput = screen.getByPlaceholderText('projectSettings.descriptionField.placeholder') as HTMLInputElement;
    expect(reopenedInput.value).toBe('Saved desc');
  });
});
