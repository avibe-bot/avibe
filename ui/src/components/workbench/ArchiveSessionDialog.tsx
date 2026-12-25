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
   *  (e.g. a ``background`` session or while held back), keeps the shipped
   *  irreversible wording. */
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

type OpenSessionSnapshot = {
  sessionId: string;
  title: string | null | undefined;
  restorable: boolean;
  openSeq: number;
};

type PreviewSnapshot = {
  openSeq: number;
  data: ArchivePreview | null;
  error: boolean;
};

// Confirmation dialog for archiving a session. Keeps DialogContent mounted
// through close transitions (with the last title, mode, and preview held) so
// Radix's motion-dialog exit animation plays smoothly on desktop and phone.
export function ArchiveSessionDialog({
  sessionId,
  sessionTitle,
  restorable,
  open,
  onOpenChange,
  onConfirm,
}: ArchiveSessionDialogProps) {
  const { t } = useTranslation();
  const api = useApi();
  const defaultRestorable = useArchiveRestoreUiEnabled();
  const effectiveRestorable = restorable ?? defaultRestorable;
  const [busy, setBusy] = useState(false);

  // Retain the last open session's title, mode, and preview while the dialog is
  // closing so exit motion never blanks out; bump `openSeq` on each fresh open
  // so reopening the same session re-reads the preview without flashing stale data.
  const [wasOpen, setWasOpen] = useState(false);
  const [snapshot, setSnapshot] = useState<OpenSessionSnapshot | null>(null);
  const [previewState, setPreviewState] = useState<PreviewSnapshot | null>(null);

  if (open && sessionId) {
    const reopened = !wasOpen || snapshot?.sessionId !== sessionId;
    if (
      reopened ||
      snapshot?.title !== sessionTitle ||
      snapshot?.restorable !== effectiveRestorable
    ) {
      setWasOpen(true);
      setSnapshot({
        sessionId,
        title: sessionTitle,
        restorable: effectiveRestorable,
        openSeq: reopened ? (snapshot?.openSeq ?? 0) + 1 : snapshot.openSeq,
      });
    }
  } else if (wasOpen) {
    setWasOpen(false);
  }

  const activeSessionId = open && sessionId ? sessionId : null;
  const activeOpenSeq = snapshot?.openSeq ?? 0;

  useEffect(() => {
    if (!activeSessionId || activeOpenSeq === 0) return;
    let alive = true;
    const seq = activeOpenSeq;
    api
      .getArchivePreview(activeSessionId)
      .then((counts) => {
        if (alive) setPreviewState({ openSeq: seq, data: counts, error: false });
      })
      .catch(() => {
        if (alive) setPreviewState({ openSeq: seq, data: null, error: true });
      });
    return () => {
      alive = false;
    };
  }, [activeSessionId, activeOpenSeq, api]);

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

  const displayRestorable = snapshot ? snapshot.restorable : effectiveRestorable;
  const displayTitle = snapshot ? snapshot.title : sessionTitle;
  const label = displayTitle?.trim() || t('workbench.untitledSession');
  const settled = snapshot !== null && previewState?.openSeq === snapshot.openSeq;
  const loadingPreview = snapshot !== null && !settled;
  const preview = settled ? previewState.data : null;
  const previewError = settled ? previewState.error : false;

  const permanentReclaimItems = preview
    ? ([
        preview.tasks > 0 ? t('workbench.archiveSession.reclaimTasks', { n: preview.tasks }) : null,
        preview.watches > 0 ? t('workbench.archiveSession.reclaimWatches', { n: preview.watches }) : null,
        preview.runs > 0 ? t('workbench.archiveSession.reclaimRuns', { n: preview.runs }) : null,
        preview.queued > 0 ? t('workbench.archiveSession.reclaimQueued', { n: preview.queued }) : null,
      ].filter(Boolean) as string[])
    : [];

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
  const showReversibleDetailBox = loadingPreview || previewError || runningItems.length > 0;

  return (
    <Dialog open={open} onOpenChange={(next) => (busy ? undefined : onOpenChange(next))}>
      <DialogContent className="max-w-[420px]">
        {!displayRestorable ? (
          <>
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
              ) : permanentReclaimItems.length > 0 ? (
                <>
                  <p className="mb-1.5 font-medium text-destructive-ink">
                    {t('workbench.archiveSession.permanent.reclaimIntro')}
                  </p>
                  <ul className="list-disc space-y-0.5 pl-4 text-muted">
                    {permanentReclaimItems.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </>
              ) : (
                <span className="text-muted">{t('workbench.archiveSession.permanent.noReclaim')}</span>
              )}
            </div>

            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)} disabled={busy}>
                {t('common.cancel')}
              </Button>
              <Button
                type="button"
                variant="destructive"
                onClick={() => void confirm()}
                disabled={busy || loadingPreview}
              >
                {busy ? <Loader2 className="size-4 animate-spin" /> : null}
                {t('workbench.archiveSession.permanent.confirm')}
              </Button>
            </DialogFooter>
          </>
        ) : (
          <>
            <DialogHeader>
              <DialogTitle>{t('workbench.archiveSession.title', { name: label })}</DialogTitle>
              <DialogDescription>{description}</DialogDescription>
            </DialogHeader>

            {showReversibleDetailBox && (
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
                    <p className="mb-1.5 font-medium text-foreground">
                      {t('workbench.archiveSession.reclaimIntro')}
                    </p>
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
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)} disabled={busy}>
                {t('common.cancel')}
              </Button>
              <Button type="button" onClick={() => void confirm()} disabled={busy || loadingPreview}>
                {busy ? <Loader2 className="size-4 animate-spin" /> : null}
                {t('workbench.archiveSession.confirm')}
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
