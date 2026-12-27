import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, Clock, Eye, Loader2, Sparkles } from 'lucide-react';

import { useApi } from '../../context/ApiContext';
import type { WorkbenchProject } from '../../context/ApiContext';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';
import { Select } from '../ui/select';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { errorMessage } from '@/lib/errorMessage';
import { cn } from '@/lib/utils';

export type CreateViaChatKind = 'task' | 'watch';

interface CreateViaChatDialogProps {
  kind: CreateViaChatKind;
  /** When true, lets the user pick between 定时 and 等一件事 inside the dialog (starting on `kind`). */
  chooseKind?: boolean;
  onClose: () => void;
}

// ui/design: harness/create-via-chat/task — single 500px-wide violet-glow card that
// invites the user to describe a task/watch in natural language. The
// "Open chat" button creates a fresh session under the selected project
// and seeds it with an intent-shaped first user message; the agent
// finishes the job by calling `vibe task add` / `vibe watch add`.
export const CreateViaChatDialog: React.FC<CreateViaChatDialogProps> = ({ kind, chooseKind = false, onClose }) => {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const [selectedKind, setSelectedKind] = useState<CreateViaChatKind>(kind);
  const effectiveKind = chooseKind ? selectedKind : kind;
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
        // Default to the most recently active project so the user can
        // usually just hit "Open chat" without touching the picker.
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
      const titleKey = effectiveKind === 'task' ? 'workbench.createDialog.kindTask' : 'workbench.createDialog.kindWatch';
      // Omit agent_backend so the server routes through the default Agent
      // rather than a hard-coded backend.
      const session = await api.createSession({
        project_id: projectId,
        title: t(`harness.createDialog.${effectiveKind === 'task' ? 'kindTask' : 'kindWatch'}`, {
          // titleKey is only here so the translation linter doesn't drop it
          defaultValue: t(titleKey, { defaultValue: 'Background work' }),
        }),
      });
      const prompt = t(
        effectiveKind === 'task' ? 'harness.createDialog.promptTask' : 'harness.createDialog.promptWatch',
      );
      // Hand the seed prompt to ChatPage as router state; it replays the
      // message through the fire-and-forget compose path (plain POST →
      // dispatch_async) so the agent turn actually starts and the reply arrives
      // over the session stream — otherwise the task/watch creation would sit
      // with a persisted prompt that no dispatch ever picks up.
      navigate(`/chat/${encodeURIComponent(session.id)}`, {
        state: { initialMessage: prompt },
      });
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
        closeLabel={t('harness.createDialog.cancel')}
        className="flex min-w-0 max-h-[calc(100dvh-2rem)] w-full max-w-[500px] flex-col items-center gap-5 overflow-y-auto rounded-2xl p-7"
      >
        {/* Hero icon — 64x64 violet-soft tile with glow */}
        <div className="flex size-16 items-center justify-center rounded-2xl border border-violet/30 bg-violet-soft text-violet-ink shadow-decor-md-violet">
          <Sparkles className="size-[30px]" />
        </div>

        <div className="flex min-w-0 flex-col gap-1.5 text-center">
          <DialogTitle className="text-[20px] font-bold text-foreground">{t('harness.createDialog.title')}</DialogTitle>
          <DialogDescription className="text-[12px] italic text-muted">{t('harness.createDialog.subtitle')}</DialogDescription>
        </div>

        <div className="flex w-full flex-col gap-2.5 rounded-xl border border-edge bg-foreground/[0.015] px-[18px] py-4 shadow-elevation-0">
          <p className="text-[12.5px] leading-[1.65] text-foreground">
            {t('harness.createDialog.body')}
          </p>
          <div className="h-px w-full bg-border" />
          <p className="text-[11.5px] leading-[1.65] text-muted">{t('harness.createDialog.example')}</p>
        </div>

        {chooseKind && (
          <div className="flex w-full flex-col gap-1.5">
            <span className="font-mono text-[10px] font-bold uppercase tracking-[0.16em] text-muted">
              {t('waits.createDialog.kindLabel')}
            </span>
            <div role="radiogroup" aria-label={t('waits.createDialog.kindLabel')} className="grid grid-cols-2 gap-2">
              {(['task', 'watch'] as const).map((option) => {
                const active = selectedKind === option;
                const Icon = option === 'task' ? Clock : Eye;
                return (
                  <button
                    key={option}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={submitting}
                    onClick={() => setSelectedKind(option)}
                    className={cn(
                      'flex items-center justify-center gap-2 rounded-lg border px-3 py-2 text-[13px] font-medium transition',
                      active
                        ? 'border-mint/50 bg-mint-soft text-mint-ink'
                        : 'border-edge bg-field text-muted hover:text-foreground',
                    )}
                  >
                    <Icon aria-hidden="true" className="size-4 shrink-0" />
                    <span>{t(`waits.kind.${option}`)}</span>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="flex w-full flex-col gap-1.5">
          <label className="font-mono text-[10px] font-bold uppercase tracking-[0.16em] text-muted">
            {t('harness.createDialog.projectLabel')}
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
              {t('harness.createDialog.noProject')}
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
          <div className="w-full rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            {error}
          </div>
        )}

        <div className="flex w-full items-center justify-end gap-2.5">
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            className="rounded-lg border border-edge px-4 py-2 text-[12px] font-medium text-foreground transition disabled:opacity-50 bg-field hover:bg-field-hover active:bg-field-hover"
          >
            {t('harness.createDialog.cancel')}
          </button>
          <Button
            type="button"
            variant="brand-violet"
            size="sm"
            onClick={open}
            disabled={submitting || loading || loadFailed || noProjects || !projectId}
          >
            {submitting ? (
              <>
                <Loader2 className="size-3.5 animate-spin" />
                {t('harness.createDialog.opening')}
              </>
            ) : (
              <>
                {t('harness.createDialog.open')}
                <ArrowRight className="size-3.5" />
              </>
            )}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
};
