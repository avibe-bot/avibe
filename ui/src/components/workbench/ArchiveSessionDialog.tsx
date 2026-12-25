import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2 } from 'lucide-react';

import { useApi, type ArchivePreview } from '../../context/ApiContext';
import { useArchiveRestoreUiEnabled } from './sessionArchived';
import { Button } from '../ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../ui/dialog';

export interface ArchiveSessionDialogProps {
  /** The session to archive; ``null`` keeps the dialog inert (no preview fetch). */
  sessionId: string | null;
  sessionTitle?: string | null;
  /** Whether the session can be brought back after archiving (same predicate as
   *  the Bring back button: ``isSessionRestorableAfterArchive``). When false
   *  (e.g. a ``background`` session), keeps the shipped irreversible wording. */
  restorable?: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Perform the archive (+ any caller-side state update / navigation). The
   *  dialog closes on success; on throw it stays open so the user can retry. */
  onConfirm: () => Promise<void>;
}

type ArchiveEndsDetailKey =
  | 'workbench.archiveSession.endsTasks'
  | 'workbench.archiveSession.endsWatches'
  | 'workbench.archiveSession.endsShowPage'
  | 'workbench.archiveSession.endsTasksWatches'
  | 'workbench.archiveSession.endsTasksShowPage'
  | 'workbench.archiveSession.endsWatchesShowPage'
  | 'workbench.archiveSession.endsTasksWatchesShowPage';

function archiveEndsDetailKey(preview: ArchivePreview | null): ArchiveEndsDetailKey | null {
  if (!preview) return null;
  const hasTasks = preview.tasks > 0;
  const hasWatches = preview.watches > 0;
  const hasShowPage = preview.show_page_online === true;
  if (hasTasks && hasWatches && hasShowPage) return 'workbench.archiveSession.endsTasksWatchesShowPage';
  if (hasTasks && hasWatches) return 'workbench.archiveSession.endsTasksWatches';
  if (hasTasks && hasShowPage) return 'workbench.archiveSession.endsTasksShowPage';
  if (hasWatches && hasShowPage) return 'workbench.archiveSession.endsWatchesShowPage';
  if (hasTasks) return 'workbench.archiveSession.endsTasks';
  if (hasWatches) return 'workbench.archiveSession.endsWatches';
  if (hasShowPage) return 'workbench.archiveSession.endsShowPage';
  return null;
}

function ArchiveSessionDialogContent({
  sessionId,
  sessionTitle,
  restorable,
  busy,
  onCancel,
  onConfirm,
}: {
  sessionId: string;
  sessionTitle?: string | null;
  restorable: boolean;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const [previewState, setPreviewState] = useState<{
    data: ArchivePreview | null;
    error: boolean;
  } | null>(null);

  // Fetch the archive preview whenever the dialog opens for a session. While it
  // is in flight the confirm button stays disabled so the user sees what will
  // end before confirming; on failure show an honest warning rather than assuming none.
  useEffect(() => {
    let alive = true;
    api
      .getArchivePreview(sessionId)
      .then((counts) => {
        if (alive) setPreviewState({ data: counts, error: false });
      })
      .catch(() => {
        if (alive) setPreviewState({ data: null, error: true });
      });
    return () => {
      alive = false;
    };
  }, [sessionId, api]);

  const loadingPreview = previewState === null;
  const preview = previewState?.data ?? null;
  const previewError = previewState?.error ?? false;
  const label = sessionTitle?.trim() || t('workbench.untitledSession');

  if (!restorable) {
    const reclaimItems = preview
      ? ([
          preview.tasks > 0 ? t('workbench.archiveSession.reclaimTasks', { n: preview.tasks }) : null,
          preview.watches > 0 ? t('workbench.archiveSession.reclaimWatches', { n: preview.watches }) : null,
          preview.runs > 0 ? t('workbench.archiveSession.reclaimRuns', { n: preview.runs }) : null,
          preview.queued > 0 ? t('workbench.archiveSession.reclaimQueued', { n: preview.queued }) : null,
        ].filter(Boolean) as string[])
      : [];

    return (
      <DialogContent className="max-w-[420px]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <span className="grid size-7 shrink-0 place-items-center rounded-full bg-destructive/12 text-destructive-ink">
              <AlertTriangle className="size-4" />
            </span>
            {t('workbench.archiveSession.permanent.title')}
          </DialogTitle>
          <DialogDescription>
            {t('workbench.archiveSession.permanent.body', { name: label })}
          </DialogDescription>
        </DialogHeader>

        <div className="rounded-lg border border-destructive/25 bg-destructive/[0.05] px-3.5 py-3 text-[13px] leading-relaxed text-foreground">
          {loadingPreview ? (
            <span className="flex items-center gap-2 text-muted">
              <Loader2 className="size-3.5 animate-spin" />
              {t('workbench.archiveSession.checking')}
            </span>
          ) : previewError ? (
            <span className="text-pink-ink">{t('workbench.archiveSession.permanent.previewError')}</span>
          ) : reclaimItems.length > 0 ? (
            <>
              <p className="mb-1.5 font-medium text-destructive-ink">{t('workbench.archiveSession.permanent.reclaimIntro')}</p>
              <ul className="list-disc space-y-0.5 pl-4 text-muted">
                {reclaimItems.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </>
          ) : (
            <span className="text-muted">{t('workbench.archiveSession.permanent.noReclaim')}</span>
          )}
        </div>

        <DialogFooter>
          <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button type="button" variant="destructive" onClick={() => void onConfirm()} disabled={busy || loadingPreview}>
            {busy ? <Loader2 className="size-4 animate-spin" /> : null}
            {t('workbench.archiveSession.permanent.confirm')}
          </Button>
        </DialogFooter>
      </DialogContent>
    );
  }

  const detailKey = archiveEndsDetailKey(preview);
  const runningItems = preview
    ? ([
        preview.runs > 0 ? t('workbench.archiveSession.reclaimRuns', { n: preview.runs }) : null,
        preview.queued > 0 ? t('workbench.archiveSession.reclaimQueued', { n: preview.queued }) : null,
      ].filter(Boolean) as string[])
    : [];

  const description = detailKey
    ? t('workbench.archiveSession.bodyWithDetail', { detail: t(detailKey) })
    : t('workbench.archiveSession.body');
  const showDetailBox = loadingPreview || previewError || runningItems.length > 0;

  return (
    <DialogContent className="max-w-[420px]">
      <DialogHeader>
        <DialogTitle>
          {t('workbench.archiveSession.title', { name: label })}
        </DialogTitle>
        <DialogDescription>
          {description}
        </DialogDescription>
      </DialogHeader>

      {showDetailBox && (
        <div className="rounded-lg border border-edge bg-wash/60 px-3.5 py-3 text-[13px] leading-relaxed text-foreground">
          {loadingPreview ? (
            <span className="flex items-center gap-2 text-muted">
              <Loader2 className="size-3.5 animate-spin" />
              {t('workbench.archiveSession.checking')}
            </span>
          ) : previewError ? (
            <span className="text-pink-ink">{t('workbench.archiveSession.previewError')}</span>
          ) : (
            <>
              <p className="mb-1.5 font-medium text-foreground">{t('workbench.archiveSession.reclaimIntro')}</p>
              <ul className="list-disc space-y-0.5 pl-4 text-muted">
                {runningItems.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}

      <DialogFooter>
        <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
          {t('common.cancel')}
        </Button>
        <Button type="button" onClick={() => void onConfirm()} disabled={busy || loadingPreview}>
          {busy ? <Loader2 className="size-4 animate-spin" /> : null}
          {t('workbench.archiveSession.confirm')}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}

// Confirmation dialog for archiving a session. Archiving can be undone (the
// transcript stays intact) for restorable chats and partner topics, while
// non-restorable sessions (e.g. background sessions) keep the permanent warning.
export function ArchiveSessionDialog({
  sessionId,
  sessionTitle,
  restorable,
  open,
  onOpenChange,
  onConfirm,
}: ArchiveSessionDialogProps) {
  const defaultRestorable = useArchiveRestoreUiEnabled();
  const effectiveRestorable = restorable ?? defaultRestorable;
  const [busy, setBusy] = useState(false);

  const confirm = async () => {
    if (busy) return;
    setBusy(true);
    try {
      await onConfirm();
      onOpenChange(false);
    } catch {
      // apiFetch already surfaced the error toast; keep the dialog open for retry.
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (busy ? undefined : onOpenChange(next))}>
      {open && sessionId ? (
        <ArchiveSessionDialogContent
          key={`${sessionId}:${effectiveRestorable ? 'r' : 'p'}`}
          sessionId={sessionId}
          sessionTitle={sessionTitle}
          restorable={effectiveRestorable}
          busy={busy}
          onCancel={() => onOpenChange(false)}
          onConfirm={confirm}
        />
      ) : null}
    </Dialog>
  );
}
