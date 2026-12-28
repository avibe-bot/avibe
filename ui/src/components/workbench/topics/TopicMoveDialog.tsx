import * as React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { RotateCw } from 'lucide-react';

import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import type { WorkbenchProject } from '@/context/ApiContext';
import type { TopicList, TopicPlace } from '@/lib/topicList/types';
import { MovePlacesList } from './MovePlacesList';
import { MoveSharedConfirmDialog } from './MoveSharedConfirmDialog';
import { useSheetBackClose } from './useSheetBackClose';

export interface TopicMoveDialogProps {
  open: boolean;
  sessionId: string;
  currentPlace: TopicPlace;
  /** null while the topic list is still loading. */
  projects: readonly WorkbenchProject[] | null;
  projectsError?: string | null;
  onReloadProjects?: () => void;
  move: TopicList['move'];
  onClose: () => void;
  onMoved?: (sessionId: string, to: TopicPlace) => void;
  onOwnAction?: () => void;
  returnFocusEl?: HTMLElement | null;
}

interface PendingSharedMove {
  projectId: string;
  projectName: string;
}

/**
 * Standalone "Move to…" sheet/dialog with the shared-Project confirmation step
 * (ui/design: topics/one-list/phone-move, topics/one-list/phone-move-ask). Used from the chat header's ⋯ menu.
 */
export const TopicMoveDialog: React.FC<TopicMoveDialogProps> = (props) => {
  if (!props.open) return null;
  return <TopicMoveDialogSession key={props.sessionId} {...props} />;
};

const TopicMoveDialogSession: React.FC<TopicMoveDialogProps> = ({
  sessionId,
  currentPlace,
  projects,
  projectsError = null,
  onReloadProjects,
  move,
  onClose,
  onMoved,
  onOwnAction,
  returnFocusEl,
}) => {
  const { t } = useTranslation();
  const [moving, setMoving] = useState(false);
  const [pendingShared, setPendingShared] = useState<PendingSharedMove | null>(null);
  const movingRef = useRef(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const restoreFocus = useCallback(() => {
    const target = returnFocusEl;
    if (!target?.isConnected) return;
    queueMicrotask(() => {
      const focusedDialog =
        document.activeElement instanceof HTMLElement
          ? document.activeElement.closest('[role="dialog"][data-state="open"]')
          : null;
      if (!focusedDialog && target.isConnected) target.focus();
    });
  }, [returnFocusEl]);

  const closeAll = useCallback((): boolean => {
    if (movingRef.current) return false;
    setPendingShared(null);
    onClose();
    restoreFocus();
    return true;
  }, [onClose, restoreFocus]);

  useSheetBackClose(true, closeAll);

  const handleSelectPlace = useCallback(
    async (place: TopicPlace) => {
      if (movingRef.current || place === currentPlace) return;
      movingRef.current = true;
      setMoving(true);
      try {
        const result = await move(sessionId, place);
        if (!mountedRef.current) return;
        if (result === 'ask-shared' && place !== null) {
          const project = (projects ?? []).find((entry) => entry.id === place);
          setPendingShared({
            projectId: place,
            projectName: project?.display_name ?? place,
          });
          return;
        }
        if (result === 'moved') {
          onOwnAction?.();
          onMoved?.(sessionId, place);
        }
        setPendingShared(null);
        onClose();
        restoreFocus();
      } finally {
        if (mountedRef.current) {
          movingRef.current = false;
          setMoving(false);
        }
      }
    },
    [currentPlace, move, onClose, onMoved, onOwnAction, projects, restoreFocus, sessionId],
  );

  const handleConfirmShared = useCallback(async () => {
    if (!pendingShared || movingRef.current) return;
    movingRef.current = true;
    setMoving(true);
    const { projectId } = pendingShared;
    try {
      const result = await move(sessionId, projectId, { confirmShared: true });
      if (!mountedRef.current) return;
      if (result === 'moved') {
        onOwnAction?.();
        onMoved?.(sessionId, projectId);
      }
      setPendingShared(null);
      onClose();
      restoreFocus();
    } finally {
      if (mountedRef.current) {
        movingRef.current = false;
        setMoving(false);
      }
    }
  }, [move, onClose, onMoved, onOwnAction, pendingShared, restoreFocus, sessionId]);

  if (pendingShared) {
    return (
      <MoveSharedConfirmDialog
        open
        projectName={pendingShared.projectName}
        onConfirm={handleConfirmShared}
        onCancel={closeAll}
      />
    );
  }

  const loadingProjects = projects === null && !projectsError;
  const loadFailed = projects === null && Boolean(projectsError);

  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) closeAll();
      }}
    >
      <DialogContent
        className="max-w-sm gap-1 max-md:px-3 max-md:pt-3"
        aria-describedby={undefined}
        closeLabel={t('common.close')}
        onCloseAutoFocus={(event) => {
          if (!returnFocusEl?.isConnected) return;
          event.preventDefault();
          restoreFocus();
        }}
      >
        <DialogTitle className="px-3 pb-1.5 text-sm font-semibold">
          {t('topics.menu.moveTitle')}
        </DialogTitle>
        {loadingProjects ? (
          <div data-topic-move-skeleton="" className="flex flex-col gap-1 px-1 py-1" aria-busy="true">
            {[0, 1, 2, 3].map((row) => (
              <div
                key={row}
                className="flex h-11 items-center gap-3 rounded-lg px-2"
              >
                <span className="size-4.5 shrink-0 animate-pulse rounded bg-wash" />
                <span className="h-3.5 flex-1 animate-pulse rounded bg-wash" />
              </div>
            ))}
          </div>
        ) : loadFailed ? (
          <button
            type="button"
            data-topic-move-retry=""
            onClick={() => onReloadProjects?.()}
            className="flex w-full items-center justify-center gap-2 rounded-lg px-3 py-6 text-sm text-muted transition hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <RotateCw className="size-4 shrink-0" aria-hidden="true" />
            <span>{t('projects.loadFailed')}</span>
          </button>
        ) : (
          <MovePlacesList
            projects={projects ?? []}
            currentPlace={currentPlace}
            busy={moving}
            variant="sheet"
            onSelect={(place) => void handleSelectPlace(place)}
          />
        )}
      </DialogContent>
    </Dialog>
  );
};
