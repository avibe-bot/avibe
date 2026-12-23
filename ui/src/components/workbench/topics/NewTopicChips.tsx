import * as React from 'react';
import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, Folder, FolderPlus } from 'lucide-react';
import clsx from 'clsx';

import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { BackendAvatar } from '@/components/visual/BackendIcon';
import type { VibeAgentBrief, WorkbenchProject } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { agentDisplayLabel } from '@/lib/agentBackends';
import { canCreateLocalProject } from '@/lib/sessionInfo';

type Backend = Parameters<typeof BackendAvatar>[0]['backend'];

const AgentChipFace: React.FC<{ backend: string | null | undefined; size: number }> = ({
  backend,
  size,
}) => (
  <span
    aria-hidden="true"
    className="grid shrink-0 place-items-center rounded-full bg-wash text-muted"
    style={{ width: size, height: size }}
  >
    <BackendAvatar backend={(backend || 'vibey') as Backend} size={Math.round(size * 0.62)} />
  </span>
);

export interface NewTopicChipsProps {
  /** Selectable Agents (Agents only in this step). */
  agents: readonly VibeAgentBrief[];
  /** Currently active Agent (resolved from user pick or project/global default). */
  selectedAgent: VibeAgentBrief | null;
  /** Fallback display name when agents are still loading. */
  fallbackAgentLabel: string;
  /** Fallback backend for the face circle when selectedAgent is null. */
  fallbackBackend?: string | null;
  onSelectAgent: (agent: VibeAgentBrief) => void;
  /** Writable Projects in recent-first order. */
  projects: readonly WorkbenchProject[];
  /** Currently selected Project (last used, or pre-selected from a Project's ＋). */
  selectedProject: WorkbenchProject | null;
  /** Label shown on the Project chip when no Project is currently selected (e.g. pinned Project went away). */
  emptyProjectLabel?: string;
  onSelectProject: (projectId: string) => void;
  onNewProject: () => void;
  disabled?: boolean;
}

const CHIP_CLASS =
  'inline-flex h-8 min-w-0 max-w-[48%] items-center gap-1.5 rounded-full border border-edge bg-surface pr-2 text-scope-sentence font-medium text-foreground shadow-elevation-0 transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60';

const ITEM_CLASS =
  'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-row text-foreground transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

/**
 * Two chips right above the new-topic composer (ui/design: topics/one-list/phone-new-topic):
 * 1. Who answers (Agents only in this step)
 * 2. The Project it works in (last used, or the Project whose ＋ opened this page)
 */
export const NewTopicChips: React.FC<NewTopicChipsProps> = ({
  agents,
  selectedAgent,
  fallbackAgentLabel,
  fallbackBackend,
  onSelectAgent,
  projects,
  selectedProject,
  emptyProjectLabel,
  onSelectProject,
  onNewProject,
  disabled = false,
}) => {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const canCreateProject = canCreateLocalProject(capabilities);
  const [agentOpen, setAgentOpen] = useState(false);
  const [projectOpen, setProjectOpen] = useState(false);
  const agentItemsRef = useRef<Array<HTMLButtonElement | null>>([]);
  const projectItemsRef = useRef<Array<HTMLButtonElement | null>>([]);

  const removedLabel = t('common.removedAssistant');
  const activeAgentLabel = selectedAgent
    ? agentDisplayLabel(selectedAgent, removedLabel)
    : fallbackAgentLabel;
  const activeBackend = selectedAgent?.backend ?? fallbackBackend ?? 'vibey';

  const moveFocus = (
    refs: React.MutableRefObject<Array<HTMLButtonElement | null>>,
    count: number,
    from: number,
    delta: number,
  ) => {
    if (count === 0) return;
    refs.current[(from + delta + count) % count]?.focus();
  };

  return (
    <div data-new-topic-who="" className="flex flex-wrap items-center gap-2">
      <Popover open={agentOpen} onOpenChange={setAgentOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            data-new-topic-agent-chip=""
            disabled={disabled || agents.length === 0}
            aria-label={t('topics.new.whoLabel')}
            className={clsx(CHIP_CLASS, 'pl-1')}
          >
            <AgentChipFace backend={activeBackend} size={24} />
            <span className="truncate">{activeAgentLabel}</span>
            <ChevronDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
          </button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          side="top"
          sideOffset={8}
          className="max-h-[45vh] w-56 overflow-y-auto p-1"
        >
          <div role="group" aria-label={t('topics.new.whoLabel')} className="flex flex-col">
            {agents.map((agent, index) => {
              const selected = selectedAgent?.name === agent.name;
              const label = agentDisplayLabel(agent, removedLabel);
              return (
                <button
                  key={agent.id || agent.name}
                  ref={(node) => {
                    agentItemsRef.current[index] = node;
                  }}
                  type="button"
                  data-new-topic-agent-option={agent.name}
                  aria-current={selected ? 'true' : undefined}
                  onClick={() => {
                    onSelectAgent(agent);
                    setAgentOpen(false);
                  }}
                  onKeyDown={(event) => {
                    if (event.key === 'ArrowDown') {
                      event.preventDefault();
                      moveFocus(agentItemsRef, agents.length, index, 1);
                    } else if (event.key === 'ArrowUp') {
                      event.preventDefault();
                      moveFocus(agentItemsRef, agents.length, index, -1);
                    } else if (event.key === 'Home') {
                      event.preventDefault();
                      agentItemsRef.current[0]?.focus();
                    } else if (event.key === 'End') {
                      event.preventDefault();
                      agentItemsRef.current[agents.length - 1]?.focus();
                    }
                  }}
                  className={ITEM_CLASS}
                >
                  <AgentChipFace backend={agent.backend} size={20} />
                  <span className="min-w-0 flex-1 truncate">{label}</span>
                  {selected ? <Check className="size-4 shrink-0 text-mint-ink" aria-hidden="true" /> : null}
                </button>
              );
            })}
          </div>
        </PopoverContent>
      </Popover>

      {(projects.length > 0 || canCreateProject) ? (
        <Popover open={projectOpen} onOpenChange={setProjectOpen}>
          <PopoverTrigger asChild>
            <button
              type="button"
              data-new-topic-project-chip=""
              disabled={disabled}
              aria-label={t('topics.new.projectLabel')}
              className={clsx(CHIP_CLASS, 'pl-2.5')}
            >
              <Folder className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
              <span className="truncate">
                {selectedProject?.display_name ?? emptyProjectLabel ?? t('newSession.newProject')}
              </span>
              <ChevronDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            </button>
          </PopoverTrigger>
          <PopoverContent
            align="start"
            side="top"
            sideOffset={8}
            className="max-h-[45vh] w-56 overflow-y-auto p-1"
          >
            <div role="group" aria-label={t('topics.new.projectLabel')} className="flex flex-col">
              {projects.map((project, index) => {
                const selected = selectedProject?.id === project.id;
                const totalItems = projects.length + (canCreateProject ? 1 : 0);
                return (
                  <button
                    key={project.id}
                    ref={(node) => {
                      projectItemsRef.current[index] = node;
                    }}
                    type="button"
                    data-new-topic-project-option={project.id}
                    aria-current={selected ? 'true' : undefined}
                    onClick={() => {
                      onSelectProject(project.id);
                      setProjectOpen(false);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'ArrowDown') {
                        event.preventDefault();
                        moveFocus(projectItemsRef, totalItems, index, 1);
                      } else if (event.key === 'ArrowUp') {
                        event.preventDefault();
                        moveFocus(projectItemsRef, totalItems, index, -1);
                      } else if (event.key === 'Home') {
                        event.preventDefault();
                        projectItemsRef.current[0]?.focus();
                      } else if (event.key === 'End') {
                        event.preventDefault();
                        projectItemsRef.current[totalItems - 1]?.focus();
                      }
                    }}
                    className={ITEM_CLASS}
                  >
                    <Folder className="size-4 shrink-0 text-muted" aria-hidden="true" />
                    <span className="min-w-0 flex-1 truncate">{project.display_name}</span>
                    {selected ? <Check className="size-4 shrink-0 text-mint-ink" aria-hidden="true" /> : null}
                  </button>
                );
              })}
              {canCreateProject ? (
                <button
                  ref={(node) => {
                    projectItemsRef.current[projects.length] = node;
                  }}
                  type="button"
                  data-new-topic-new-project=""
                  onClick={() => {
                    setProjectOpen(false);
                    onNewProject();
                  }}
                  onKeyDown={(event) => {
                    const index = projects.length;
                    const totalItems = projects.length + 1;
                    if (event.key === 'ArrowDown') {
                      event.preventDefault();
                      moveFocus(projectItemsRef, totalItems, index, 1);
                    } else if (event.key === 'ArrowUp') {
                      event.preventDefault();
                      moveFocus(projectItemsRef, totalItems, index, -1);
                    } else if (event.key === 'Home') {
                      event.preventDefault();
                      projectItemsRef.current[0]?.focus();
                    } else if (event.key === 'End') {
                      event.preventDefault();
                      projectItemsRef.current[totalItems - 1]?.focus();
                    }
                  }}
                  className={clsx(
                    ITEM_CLASS,
                    projects.length > 0 && 'mt-1 border-t border-border pt-2',
                    'text-muted hover:text-foreground',
                  )}
                >
                  <FolderPlus className="size-4 shrink-0" aria-hidden="true" />
                  <span className="min-w-0 flex-1 truncate">{t('topics.plus.newProject')}</span>
                </button>
              ) : null}
            </div>
          </PopoverContent>
        </Popover>
      ) : null}
    </div>
  );
};
