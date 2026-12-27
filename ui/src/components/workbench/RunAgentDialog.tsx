import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, Loader2, Play } from 'lucide-react';

import { useApi } from '../../context/ApiContext';
import type { VibeAgentFull, WorkbenchProject } from '../../context/ApiContext';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';
import { Select } from '../ui/select';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { errorMessage } from '@/lib/errorMessage';

interface RunAgentDialogProps {
  agent: VibeAgentFull;
  onClose: () => void;
}

// Lightweight project picker that spins up a session under the picked
// project bound to the given Agent, then routes the user straight into
// the Chat page. Mirrors the Harness create-via-chat flow but skips the
// seed-prompt step — Run means "start a clean chat using this agent",
// not "ask the agent to set itself up".
export const RunAgentDialog: React.FC<RunAgentDialogProps> = ({ agent, onClose }) => {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const [retryNonce, setRetryNonce] = useState(0);
  const [loadState, setLoadState] = useState<{
    attempt: number;
    failed: boolean;
    projects: WorkbenchProject[] | null;
  }>({ attempt: -1, failed: false, projects: null });
  const [projectId, setProjectId] = useState<string>('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    api
      .listProjects(false, { quiet: true })
      .then((result) => {
        if (cancelled) return;
        const chatProjects = result.projects.filter((project) => project.capabilities.can_chat);
        const sorted = [...chatProjects].sort((a, b) => {
          const aTs = a.last_active_at || a.created_at;
          const bTs = b.last_active_at || b.created_at;
          return bTs.localeCompare(aTs);
        });
        setLoadState({ attempt: retryNonce, failed: false, projects: chatProjects });
        setProjectId((cur) => (cur && chatProjects.some((p) => p.id === cur) ? cur : (sorted[0]?.id ?? '')));
      })
      .catch((err) => {
        if (cancelled) return;
        const refused = isAuthorizationRefusal(err);
        if (refused) setProjectId('');
        setLoadState((prev) => ({
          attempt: retryNonce,
          failed: true,
          projects: refused ? null : prev.projects,
        }));
      });
    return () => {
      cancelled = true;
    };
  }, [api, retryNonce]);

  const open = async () => {
    if (!projectId || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const session = await api.createSession({
        project_id: projectId,
        agent_backend: agent.backend,
        agent_name: agent.name,
        agent_id: agent.id,
        model: agent.model || undefined,
        reasoning_effort: agent.reasoning_effort || undefined,
      });
      navigate(`/chat/${encodeURIComponent(session.id)}`);
    } catch (err) {
      setError(errorMessage(err) ?? String(err));
      setSubmitting(false);
    }
  };

  const projects = loadState.projects;
  const loading = loadState.attempt !== retryNonce;
  const loadFailed = loadState.attempt === retryNonce && loadState.failed;
  const noProjects = !loading && !loadFailed && projects !== null && projects.length === 0;

  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        closeLabel={t('common.close')}
        className="flex min-w-0 max-h-[calc(100dvh-2rem)] w-full max-w-md flex-col gap-4 overflow-y-auto rounded-2xl p-5"
      >
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-9 items-center justify-center rounded-lg border border-mint/30 bg-mint-soft text-mint-ink">
            <Play className="size-4" />
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <DialogTitle className="text-[14px] font-bold text-foreground">{t('agents.runDialog.title')}</DialogTitle>
            <DialogDescription className="text-[11.5px] leading-relaxed text-muted">
              {t('agents.runDialog.description')}
            </DialogDescription>
          </div>
        </div>

        <div className="flex flex-col gap-1.5">
          <label className="font-mono text-[10px] font-bold uppercase tracking-[0.16em] text-muted">
            {t('agents.runDialog.projectLabel')}
          </label>
          {loading && projects === null ? (
            <div className="flex items-center gap-2 rounded-md border border-edge bg-surface-2 px-3 py-2 text-[12px] text-muted shadow-elevation-0">
              <Loader2 className="size-3 animate-spin" />
              {t('common.loading')}
            </div>
          ) : loadFailed && projects === null ? (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
            >
              <span>{t('waits.loadErrorInitial')}</span>
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={() => setRetryNonce((n) => n + 1)}
              >
                {t('common.retry')}
              </Button>
            </div>
          ) : noProjects ? (
            <div className="rounded-md border border-dashed border-border bg-foreground/[0.02] px-3 py-2 text-[12px] text-muted">
              {t('agents.runDialog.noProject')}
            </div>
          ) : (
            <Select
              value={projectId}
              onChange={(e) => setProjectId(e.target.value)}
              className="text-[12.5px]"
            >
              {(projects ?? []).map((p) => (
                <option key={p.id} value={p.id}>
                  {p.display_name}
                </option>
              ))}
            </Select>
          )}
        </div>

        {error && (
          <div className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            {error}
          </div>
        )}

        <div className="flex items-center justify-end gap-2">
          <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={submitting}>
            {t('agents.runDialog.cancel')}
          </Button>
          <Button
            type="button"
            variant="brand"
            size="sm"
            onClick={open}
            disabled={!projectId || submitting || loading || loadFailed || noProjects}
          >
            {submitting ? (
              <>
                <Loader2 className="size-3.5 animate-spin" />
                {t('agents.runDialog.opening')}
              </>
            ) : (
              <>
                {t('agents.runDialog.open')}
                <ArrowRight className="size-3.5" />
              </>
            )}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};
