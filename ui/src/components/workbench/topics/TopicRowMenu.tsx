import * as React from 'react';
import { isValidElement, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft, ChevronRight, FolderInput, Loader2 } from 'lucide-react';
import clsx from 'clsx';

import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicList, TopicPlace, TopicRowData } from '@/lib/topicList/types';
import type { SessionActionDescriptor } from '../sessionActions';
import { isSessionReadOnly } from '../sessionArchived';
import { useSessionActions } from '../useSessionActions';
import { MovePlacesList } from './MovePlacesList';
import { MoveSharedConfirmDialog } from './MoveSharedConfirmDialog';
import { TopicFace } from './TopicFace';
import type { TopicMenuHandler, TopicMenuMode } from './topicMenuTypes';
import { useSheetBackClose } from './useSheetBackClose';

export type { TopicMenuHandler, TopicMenuMode };

/**
 * Whether opening a row menu for `topic` will have at least one actionable entry.
 * Callers can check this before opening, and `TopicRowMenu` also enforces it so an
 * empty menu can never hold the list or push a sheet history entry.
 */
export function hasTopicRowMenuActions(topic: TopicRowData | null): boolean {
  if (!topic || isSessionReadOnly(topic)) return false;
  return Boolean(topic.capabilities.can_move || topic.capabilities.can_edit);
}

export interface TopicRowMenuProps {
  /** Active topic whose menu is open, or null when closed. */
  topic: TopicRowData | null;
  /** Row / trigger element: popover anchor on desktop, and focus-return target on close. */
  anchorEl: HTMLElement | null;
  /** 'sheet' for phone & no-hover (iPad) long press (P6/P7); 'popover' for desktop ⋯ / right click (D4/D5). */
  mode: TopicMenuMode;
  /** Projects in their fixed display order. */
  projects: readonly WorkbenchProject[];
  /** Move action from useTopicList(). */
  move: TopicList['move'];
  /** Close the menu host (clears the active topic). */
  onClose: () => void;
  /** Start inline rename for this topic; omit to hide Rename. */
  onRenameStart?: (topic: TopicRowData) => void;
  /** Navigate to a session (passed to shipped useSessionActions). */
  onOpenSession: (sessionId: string) => void;
  /** Called after archive commits. */
  onArchived?: (topic: TopicRowData) => void;
  /** Called after move commits. */
  onMoved?: (sessionId: string, to: TopicPlace) => void;
  /** Reports whether any menu/move/confirm overlay is open (feeds heldOrder). */
  onOpenChange?: (open: boolean) => void;
  /** Fires when the user performs an own action (move / pin / archive) so heldOrder never holds it back. */
  onOwnAction?: () => void;
}

type MenuStep = 'actions' | 'move' | 'shared' | 'archive';

interface PendingSharedMove {
  projectId: string;
  projectName: string;
}

/**
 * Row menu for the one list of topics (ui/design: topics/one-list/phone-row-menu,
 * topics/one-list/phone-move, topics/one-list/phone-move-ask,
 * topics/one-list/desktop-menu, topics/one-list/desktop-move, topics/one-list/desktop-move-ask).
 *
 * Mounts its inner `useSessionActions` host ONLY while a row menu is open, so idle
 * rows keep zero hook subscriptions.
 */
export const TopicRowMenu: React.FC<TopicRowMenuProps> = (props) => {
  const { topic, onClose, onOpenChange, onOwnAction } = props;
  const commitOwnAction = useCommitOwnTopicAction();
  const canOpen = hasTopicRowMenuActions(topic);

  useHoldTopicList(canOpen);

  useEffect(() => {
    onOpenChange?.(canOpen);
  }, [canOpen, onOpenChange]);

  useEffect(() => {
    if (topic !== null && !canOpen) {
      onClose();
    }
  }, [canOpen, onClose, topic]);

  useEffect(() => () => {
    onOpenChange?.(false);
  }, [onOpenChange]);

  const handleOwnAction = useCallback(() => {
    commitOwnAction();
    onOwnAction?.();
  }, [commitOwnAction, onOwnAction]);

  if (!topic || !canOpen) return null;
  return <TopicRowMenuSession {...props} topic={topic} onOwnAction={handleOwnAction} />;
};

const TopicRowMenuSession: React.FC<TopicRowMenuProps & { topic: TopicRowData }> = ({
  topic,
  anchorEl,
  mode,
  projects,
  move,
  onClose,
  onRenameStart,
  onOpenSession,
  onArchived,
  onMoved,
  onOwnAction,
}) => {
  const { t } = useTranslation();
  const [step, setStep] = useState<MenuStep>('actions');
  const [moving, setMoving] = useState(false);
  const [pendingShared, setPendingShared] = useState<PendingSharedMove | null>(null);
  const movingRef = useRef(false);
  const mountedRef = useRef(true);
  const suppressFocusReturnRef = useRef(false);
  const archiveTriggeredRef = useRef(false);
  const actionButtonsRef = useRef<Array<HTMLButtonElement | null>>([]);
  const anchorRef = useRef<HTMLElement | null>(anchorEl);
  anchorRef.current = anchorEl;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Reset step when opening on a different topic.
  useEffect(() => {
    setStep('actions');
    setPendingShared(null);
    setMoving(false);
    movingRef.current = false;
    suppressFocusReturnRef.current = false;
    archiveTriggeredRef.current = false;
  }, [topic.id]);

  const restoreFocusToRow = useCallback(() => {
    if (suppressFocusReturnRef.current) {
      suppressFocusReturnRef.current = false;
      return;
    }
    const target = anchorRef.current;
    if (!target?.isConnected) return;
    queueMicrotask(() => {
      const focusedDialog =
        document.activeElement instanceof HTMLElement
          ? document.activeElement.closest('[role="dialog"][data-state="open"]')
          : null;
      if (!focusedDialog && target.isConnected) target.focus();
    });
  }, []);

  const closeMenu = useCallback(
    (options?: { suppressFocusReturn?: boolean }) => {
      if (movingRef.current) return;
      if (options?.suppressFocusReturn) {
        suppressFocusReturnRef.current = true;
      }
      setPendingShared(null);
      onClose();
      if (!options?.suppressFocusReturn) {
        restoreFocusToRow();
      }
    },
    [onClose, restoreFocusToRow],
  );

  const handleRenameStart = useCallback(() => {
    suppressFocusReturnRef.current = true;
    onRenameStart?.(topic);
  }, [onRenameStart, topic]);

  const handleArchived = useCallback(() => {
    suppressFocusReturnRef.current = true;
    onOwnAction?.();
    onArchived?.(topic);
    onClose();
  }, [onArchived, onClose, onOwnAction, topic]);

  const onOwnActionRef = useRef(onOwnAction);
  onOwnActionRef.current = onOwnAction;

  const handleSessionPatched = useCallback(() => {
    // Re-sync held order after async writes (e.g. setSessionPinned) commit,
    // even if the menu closed before the network call finished.
    onOwnActionRef.current?.();
  }, []);

  const { actions: sessionActions, archiveDialog } = useSessionActions({
    session: topic,
    writable: topic.capabilities.can_edit,
    lifecycleWritable: topic.capabilities.can_edit && topic.capabilities.can_chat,
    projectId: topic.project_id,
    onRenameStart: onRenameStart ? handleRenameStart : undefined,
    onOpenSession,
    onArchived: handleArchived,
    onSessionPatched: handleSessionPatched,
  });

  // Track the shipped ArchiveSessionDialog lifecycle: keep this component mounted
  // while the user is deciding on Archive, and close once the dialog dismisses.
  const archiveDialogOpen =
    isValidElement<{ open?: boolean }>(archiveDialog) && Boolean(archiveDialog.props.open);

  useEffect(() => {
    if (step !== 'archive') return;
    if (archiveDialogOpen) {
      archiveTriggeredRef.current = true;
    } else if (archiveTriggeredRef.current) {
      archiveTriggeredRef.current = false;
      onClose();
      restoreFocusToRow();
    }
  }, [archiveDialogOpen, onClose, restoreFocusToRow, step]);

  // Exact four entries in Product's order: 移到…, rename, pin, archive.
  // Everything else (reference, fork, visibility, ...) stays under ⋯ inside the chat.
  const orderedEntries = useMemo<SessionActionDescriptor[]>(() => {
    const entries: SessionActionDescriptor[] = [];
    if (topic.capabilities.can_move && !isSessionReadOnly(topic)) {
      entries.push({
        id: 'move',
        group: 'organize',
        icon: FolderInput,
        label: t('topics.menu.move'),
        onSelect: () => setStep('move'),
      });
    }
    const byId = new Map(sessionActions.map((action) => [action.id, action]));
    const rename = byId.get('rename');
    const pin = byId.get('pin');
    const archive = byId.get('archive');

    if (rename) {
      entries.push({
        ...rename,
        onSelect: () => {
          suppressFocusReturnRef.current = true;
          rename.onSelect();
          onClose();
        },
      });
    }
    if (pin) {
      entries.push({
        ...pin,
        onSelect: () => {
          onOwnAction?.();
          pin.onSelect();
          closeMenu();
        },
      });
    }
    if (archive) {
      entries.push({
        ...archive,
        onSelect: () => {
          setStep('archive');
          archive.onSelect();
        },
      });
    }
    return entries;
  }, [closeMenu, onClose, onOwnAction, sessionActions, t, topic]);

  const hasVisibleSheet = step === 'move' || step === 'shared' || (step === 'actions' && orderedEntries.length > 0);
  // Browser Back closes an open sheet (actions, move list, or shared confirm) without
  // leaving the page, and returns focus to the triggering row.
  useSheetBackClose(mode === 'sheet' && hasVisibleSheet, () => closeMenu());

  useEffect(() => {
    if (step === 'actions' && orderedEntries.length === 0) {
      onClose();
    }
  }, [onClose, orderedEntries.length, step]);

  const handleSelectPlace = useCallback(
    async (place: TopicPlace) => {
      if (movingRef.current || place === topic.project_id) return;
      movingRef.current = true;
      setMoving(true);
      onOwnAction?.();
      try {
        const result = await move(topic.id, place);
        if (!mountedRef.current) return;
        if (result === 'ask-shared' && place !== null) {
          const project = projects.find((entry) => entry.id === place);
          setPendingShared({
            projectId: place,
            projectName: project?.display_name ?? place,
          });
          setStep('shared');
          return;
        }
        if (result === 'moved') {
          onOwnAction?.();
          onMoved?.(topic.id, place);
        }
        setPendingShared(null);
        onClose();
        restoreFocusToRow();
      } finally {
        if (mountedRef.current) {
          movingRef.current = false;
          setMoving(false);
        }
      }
    },
    [move, onClose, onMoved, onOwnAction, projects, restoreFocusToRow, topic.id, topic.project_id],
  );

  const handleConfirmShared = useCallback(async () => {
    if (!pendingShared || movingRef.current) return;
    movingRef.current = true;
    setMoving(true);
    const { projectId } = pendingShared;
    onOwnAction?.();
    try {
      const result = await move(topic.id, projectId, { confirmShared: true });
      if (!mountedRef.current) return;
      if (result === 'moved') {
        onOwnAction?.();
        onMoved?.(topic.id, projectId);
      }
      setPendingShared(null);
      onClose();
      restoreFocusToRow();
    } finally {
      if (mountedRef.current) {
        movingRef.current = false;
        setMoving(false);
      }
    }
  }, [move, onClose, onMoved, onOwnAction, pendingShared, restoreFocusToRow, topic.id]);

  const moveActionFocus = (from: number, delta: number) => {
    if (orderedEntries.length === 0) return;
    const next = (from + delta + orderedEntries.length) % orderedEntries.length;
    actionButtonsRef.current[next]?.focus();
  };

  const renderActionRows = (variant: 'sheet' | 'popover') => {
    const isSheet = variant === 'sheet';
    return (
      <div role="group" aria-label={t('workbench.sessionActions')} className="flex flex-col">
        {orderedEntries.map((entry, index) => {
          const Icon = entry.icon;
          const isMove = entry.id === 'move';
          return (
            <button
              key={entry.id}
              ref={(node) => {
                actionButtonsRef.current[index] = node;
              }}
              type="button"
              disabled={entry.disabled}
              data-topic-action={entry.id}
              onClick={() => {
                if (entry.disabled) return;
                entry.onSelect();
              }}
              onKeyDown={(event) => {
                if (event.key === 'ArrowDown') {
                  event.preventDefault();
                  moveActionFocus(index, 1);
                } else if (event.key === 'ArrowUp') {
                  event.preventDefault();
                  moveActionFocus(index, -1);
                } else if (event.key === 'Home') {
                  event.preventDefault();
                  actionButtonsRef.current[0]?.focus();
                } else if (event.key === 'End') {
                  event.preventDefault();
                  actionButtonsRef.current[orderedEntries.length - 1]?.focus();
                } else if (event.key === 'ArrowRight' && isMove && !isSheet) {
                  event.preventDefault();
                  setStep('move');
                }
              }}
              className={clsx(
                isSheet
                  ? 'flex w-full items-center gap-3 rounded-lg px-3 py-3 text-left text-sm'
                  : 'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-sentence',
                'transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                entry.disabled
                  ? 'cursor-not-allowed text-muted'
                  : entry.danger
                    ? 'text-pink-ink hover:bg-pink/[0.08] active:bg-pink/[0.12]'
                    : 'text-foreground hover:bg-wash active:bg-wash-press',
              )}
            >
              {entry.pending ? (
                <Loader2
                  className={clsx(isSheet ? 'size-4.5' : 'size-3.5', 'shrink-0 animate-spin text-muted')}
                  aria-hidden="true"
                />
              ) : (
                <Icon
                  className={clsx(
                    isSheet ? 'size-4.5' : 'size-3.5',
                    'shrink-0',
                    entry.danger && !entry.disabled ? '' : 'text-muted',
                  )}
                  aria-hidden="true"
                />
              )}
              <span className="min-w-0 flex-1 truncate">{entry.label}</span>
              {isMove && !isSheet ? (
                <ChevronRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
              ) : null}
            </button>
          );
        })}
      </div>
    );
  };

  if (orderedEntries.length === 0 && step === 'actions') {
    return null;
  }

  const displayTitle = topic.title?.trim() || t('workbench.untitledSession');

  return (
    <>
      {mode === 'sheet' && (step === 'actions' || step === 'move') ? (
        <Dialog
          open
          onOpenChange={(next) => {
            if (!next) closeMenu();
          }}
        >
          <DialogContent
            className="max-w-sm gap-1 max-md:px-3 max-md:pt-3"
            aria-describedby={undefined}
            closeLabel={t('common.close')}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              restoreFocusToRow();
            }}
          >
            {step === 'actions' ? (
              <>
                <DialogTitle className="flex items-center gap-2.5 px-3 pb-1.5 text-sm font-semibold">
                  <TopicFace topic={topic} size={24} />
                  <span className="min-w-0 truncate">{displayTitle}</span>
                </DialogTitle>
                {renderActionRows('sheet')}
              </>
            ) : (
              <>
                <DialogTitle className="px-3 pb-1.5 text-sm font-semibold">
                  {t('topics.menu.moveTitle')}
                </DialogTitle>
                <MovePlacesList
                  projects={projects}
                  currentPlace={topic.project_id}
                  busy={moving}
                  variant="sheet"
                  onSelect={(place) => void handleSelectPlace(place)}
                />
              </>
            )}
          </DialogContent>
        </Dialog>
      ) : null}

      {mode === 'popover' && (step === 'actions' || step === 'move') ? (
        <Popover
          open
          onOpenChange={(next) => {
            if (!next) closeMenu();
          }}
        >
          {anchorEl ? (
            <PopoverAnchor virtualRef={anchorRef} />
          ) : (
            <PopoverAnchor asChild>
              <span className="sr-only" />
            </PopoverAnchor>
          )}
          <PopoverContent
            align="start"
            side="right"
            sideOffset={8}
            data-settings-interaction-owner="true"
            className="w-44 p-1"
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              restoreFocusToRow();
            }}
            onKeyDown={(event) => {
              if (step === 'move' && event.key === 'ArrowLeft') {
                event.preventDefault();
                setStep('actions');
              }
            }}
          >
            {step === 'actions' ? (
              renderActionRows('popover')
            ) : (
              <div className="flex flex-col">
                <button
                  type="button"
                  onClick={() => setStep('actions')}
                  className="flex w-full items-center gap-1 rounded px-1 pb-1 pt-0.5 text-left text-[11.5px] font-semibold text-muted transition hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <ChevronLeft className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="truncate">{t('topics.menu.moveTitle')}</span>
                </button>
                <MovePlacesList
                  projects={projects}
                  currentPlace={topic.project_id}
                  busy={moving}
                  variant="menu"
                  onSelect={(place) => void handleSelectPlace(place)}
                />
              </div>
            )}
          </PopoverContent>
        </Popover>
      ) : null}

      {step === 'shared' && pendingShared ? (
        <MoveSharedConfirmDialog
          open
          projectName={pendingShared.projectName}
          onConfirm={handleConfirmShared}
          onCancel={() => closeMenu()}
        />
      ) : null}

      {step === 'archive' ? archiveDialog : null}
    </>
  );
};
