import * as React from 'react';
import { useEffect, useState } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { FileText } from 'lucide-react';

import { useApi } from '../../context/ApiContext';
import type { ProjectDefaultAgent, VibeAgentBrief, WorkbenchProject } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useWorkbenchProjectsActions } from '../../context/WorkbenchProjectsContext';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '../ui/dialog';
import { InfoHint } from '../ui/info-hint';
import { AgentRoutePicker } from './AgentRoutePicker';
import type { AgentRoutePatch } from './AgentRoutePicker';
import { ProjectAgentsMdDialog } from './ProjectAgentsMdDialog';

// Per-project settings. Four sections:
//   1. Working directory (read-only) — where the Agent runs.
//   2. Default Agent (backend + model + effort) — new sessions in this project
//      inherit it; cleared = follow the global default. Reuses the same
//      AgentRoutePicker as the chat header, persisting each pick immediately
//      (no Save button), matching how the chat header patches a session.
//   3. A button that opens the existing "Edit AGENTS.md" editor (the project's
//      guidance prompt), which lives as a file in the project folder.
const ProjectDescriptionField: React.FC<{
  projectId: string;
  description?: string;
  updateProjectDescription: (projectId: string, description: string) => Promise<void>;
  t: TFunction;
}> = ({ projectId, description, updateProjectDescription, t }) => {
  const [draft, setDraft] = useState(description ?? '');

  return (
    <section className="flex flex-col gap-1.5">
      <span className="text-[12px] font-semibold text-foreground">{t('projectSettings.descriptionField.label')}</span>
      <Input
        value={draft}
        placeholder={t('projectSettings.descriptionField.placeholder')}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={() => {
          if (draft !== (description ?? '')) {
            void updateProjectDescription(projectId, draft.trim());
          }
        }}
      />
      <span className="text-[11px] leading-relaxed text-muted">{t('projectSettings.descriptionField.hint')}</span>
    </section>
  );
};

export interface ProjectSettingsDialogProps {
  project: WorkbenchProject;
  open: boolean;
  onClose: () => void;
  /** Optional shared handler so callers that already host ProjectAgentsMdDialog avoid mounting a duplicate. */
  onEditAgentsMd?: () => void;
}

export const ProjectSettingsDialog: React.FC<ProjectSettingsDialogProps> = ({
  project,
  open,
  onClose,
  onEditAgentsMd,
}) => {
  // Stay unmounted until first opened so closed project rows pay zero dialog/hook cost,
  // then remain mounted so Radix <Presence> plays the M6 close animation on open: true -> false.
  const [hasOpened, setHasOpened] = useState(open);
  if (open && !hasOpened) setHasOpened(true);
  if (!hasOpened) return null;
  return (
    <ProjectSettingsDialogInner
      project={project}
      open={open}
      onClose={onClose}
      onEditAgentsMd={onEditAgentsMd}
    />
  );
};

const ProjectSettingsDialogInner: React.FC<{
  project: WorkbenchProject;
  open: boolean;
  onClose: () => void;
  onEditAgentsMd?: () => void;
}> = ({ project, open, onClose, onEditAgentsMd }) => {
  const { t } = useTranslation();
  const api = useApi();
  const { setProjectDefaultAgent, isSavingDefaultAgent, updateProjectDescription } = useWorkbenchProjectsActions();
  const { capabilities } = useInstanceAuthorization();
  const canManageProjects = capabilities.can_manage_projects;
  const canEditAgentsMd = canManageProjects;
  const canEditDefaultAgent = canManageProjects;
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [agentsMdOpen, setAgentsMdOpen] = useState(false);
  const [agentsMdMounted, setAgentsMdMounted] = useState(false);
  if (agentsMdOpen && !agentsMdMounted) setAgentsMdMounted(true);

  // Agents feed the picker; fetch once per open (they rarely change).
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    api
      .listVibeAgents({ includeDisabled: false, includeArchived: true })
      .then((res) => {
        if (!cancelled) setAgents(res.agents);
      })
      .catch(() => {
        if (!cancelled) setAgents([]);
      });
    return () => {
      cancelled = true;
    };
  }, [api, open]);

  // The cache (via the project prop) is the single source of truth for the
  // current default, so the picker reflects a save as soon as it lands.
  const current = project.default_agent ?? null;

  const handleRouteChange = (patch: AgentRoutePatch) => {
    // The picker emits partial patches (a model-only pick is just {model}), so
    // merge onto the stored default and persist the full 5-field route. A field
    // PRESENT in the patch wins (incl. an explicit null that clears it); an
    // absent field keeps its stored value.
    const merged: ProjectDefaultAgent = {
      agent_backend: null,
      agent_id: 'agent_id' in patch ? patch.agent_id ?? null : current?.agent_id ?? null,
      agent_name: 'agent_name' in patch ? patch.agent_name ?? null : current?.agent_name ?? null,
      agent_variant: 'agent_variant' in patch ? patch.agent_variant ?? null : current?.agent_variant ?? null,
      model: 'model' in patch ? patch.model ?? null : current?.model ?? null,
      reasoning_effort:
        'reasoning_effort' in patch ? patch.reasoning_effort ?? null : current?.reasoning_effort ?? null,
    };
    // Applied to the shared cache within the click (which re-renders `current`
    // here), persisted behind it: nothing to await, nothing to catch. The
    // compare-and-set token is the provider's business — `current` is the
    // optimistic route, which is exactly what it must not expect.
    setProjectDefaultAgent(project.id, merged);
  };

  return (
    <>
      <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
        <DialogContent keepOnOutsideClick className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('projectSettings.title')}</DialogTitle>
            <DialogDescription>{t('projectSettings.description')}</DialogDescription>
          </DialogHeader>

          <div className="flex flex-col gap-5">
            {/* 1. Working directory (read-only). */}
            <section className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-foreground">{t('projectSettings.workdir.label')}</span>
              <div className="break-all rounded-lg border border-edge bg-surface-2 px-3 py-2 font-mono text-[12px] text-foreground shadow-elevation-0">
                {project.folder_path || t('projectSettings.workdir.unset')}
              </div>
              <span className="text-[11px] leading-relaxed text-muted">{t('projectSettings.workdir.hint')}</span>
            </section>

            {/* 2. Short description, included in Bot Project catalogs. */}
            {canManageProjects ? (
              <ProjectDescriptionField
                key={`${project.id}:${open ? 'open' : 'closed'}`}
                projectId={project.id}
                description={project.description}
                updateProjectDescription={updateProjectDescription}
                t={t}
              />
            ) : null}

            {/* 3. Default Agent (backend + model + effort). */}
            {canEditDefaultAgent ? (
            <section className="flex flex-col gap-1.5">
              <div className="flex items-center gap-1.5">
                <span className="text-[12px] font-semibold text-foreground">
                  {t('projectSettings.defaultAgent.label')}
                </span>
                <InfoHint
                  label={t('projectSettings.defaultAgent.label')}
                  content={t('projectSettings.defaultAgent.hint')}
                />
              </div>
              <AgentRoutePicker
                value={current ?? {}}
                agents={agents}
                onChange={handleRouteChange}
                saving={isSavingDefaultAgent(project.id)}
                defaultLabel={t('projectSettings.defaultAgent.followGlobal')}
                align="start"
                modal
                triggerClassName="w-full"
                onNavigateAway={onClose}
              />
            </section>
            ) : null}

            {/* 4. Project guidance prompt → the existing AGENTS.md editor. */}
            {canEditAgentsMd ? (
            <section className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-foreground">{t('projectSettings.guidance.label')}</span>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="w-full justify-start gap-2"
                disabled={!project.folder_path}
                onClick={() => {
                  if (onEditAgentsMd) onEditAgentsMd();
                  else setAgentsMdOpen(true);
                }}
              >
                <FileText className="size-3.5 text-muted" />
                {t('projectSettings.guidance.button')}
              </Button>
              <span className="text-[11px] leading-relaxed text-muted">
                {project.folder_path ? t('projectSettings.guidance.hint') : t('projectSettings.guidance.noFolder')}
              </span>
            </section>
            ) : null}
          </div>
        </DialogContent>
      </Dialog>

      {/* Fallback host only when the caller did not supply a shared AGENTS.md opener. */}
      {canEditAgentsMd && !onEditAgentsMd && agentsMdMounted ? (
        <ProjectAgentsMdDialog project={project} open={agentsMdOpen} onClose={() => setAgentsMdOpen(false)} />
      ) : null}
    </>
  );
};
