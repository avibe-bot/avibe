import * as React from 'react';
import { Fragment, isValidElement, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CheckCheck, ChevronLeft, ChevronRight, FolderInput, Loader2, Mail } from 'lucide-react';
import clsx from 'clsx';

import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicList, TopicPlace, TopicRowData } from '@/lib/topicList/types';
import { useTopicUnread } from '@/lib/topicList/useTopicUnread';
import { useLatestRef } from '@/lib/useLatestRef';
import type { SessionActionDescriptor } from '../sessionActions';
import { isSessionReadOnly } from '../sessionArchived';
import { useSessionActions } from '../useSessionActions';
import { MovePlacesList } from './MovePlacesList';
import { MoveSharedConfirmDialog } from './MoveSharedConfirmDialog';
import { TopicFace } from './TopicFace';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import type { TopicMenuHandler, TopicMenuMode } from './topicMenuTypes';
import { topicMark, useMarkTopic } from './useMarkTopic';
import { useSheetBackClose } from './useSheetBackClose';

function escapeTopicSelector(id: string): string {
  if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
    return CSS.escape(id);
  }
  return id.replace(/["\\]/g, '\\$&');
}

export type { TopicMenuHandler, TopicMenuMode };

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
  /** Fires after the user's own write commits (move / pin / archive) so heldOrder re-places only that topic. */
  onOwnAction?: (topicId: string) => void;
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

  const handleOwnAction = useCallback(
    (topicId: string) => {
      commitOwnAction({ topic: topicId });
      onOwnAction?.(topicId);
    },
    [commitOwnAction, onOwnAction],
  );

  if (!topic || !canOpen) return null;
  return <TopicRowMenuSession key={topic.id} {...props} topic={topic} onOwnAction={handleOwnAction} />;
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
  const anchorRef = useLatestRef(anchorEl);
  const onOwnActionRef = useLatestRef(onOwnAction);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const restoreFocusToRow = useCallback(() => {
    if (suppressFocusReturnRef.current) {
      suppressFocusReturnRef.current = false;
      return;
    }
    const topicId = topic.id;
    queueMicrotask(() => {
      const focusedDialog =
        document.activeElement instanceof HTMLElement
          ? document.activeElement.closest('[role="dialog"][data-state="open"]')
          : null;
      if (focusedDialog) return;
      const target = anchorRef.current?.isConnected
        ? anchorRef.current
        : document.querySelector<HTMLElement>(`[data-topic="${escapeTopicSelector(topicId)}"]`);
      if (target?.isConnected) target.focus();
    });
  }, [anchorRef, topic.id]);

  const closeMenu = useCallback(
    (options?: { suppressFocusReturn?: boolean }): boolean => {
      if (movingRef.current) return false;
      if (options?.suppressFocusReturn) {
        suppressFocusReturnRef.current = true;
      }
      setPendingShared(null);
      onClose();
      if (!options?.suppressFocusReturn) {
        restoreFocusToRow();
      }
      return true;
    },
    [onClose, restoreFocusToRow],
  );

  const handleRenameStart = useCallback(() => {
    suppressFocusReturnRef.current = true;
    onRenameStart?.(topic);
  }, [onRenameStart, topic]);

  const handleArchived = useCallback(() => {
    suppressFocusReturnRef.current = true;
    onOwnAction?.(topic.id);
    onArchived?.(topic);
    onClose();
  }, [onArchived, onClose, onOwnAction, topic]);

  const handleSessionPatched = useCallback(
    (_changes: unknown, patchedSessionId: string) => {
      // Re-sync held order for ONLY this topic after async writes (e.g. setSessionPinned) commit,
      // even if the menu closed before the network call finished.
      onOwnActionRef.current?.(patchedSessionId);
    },
    [onOwnActionRef],
  );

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

  const mark = topicMark(topic, useTopicUnread().of(topic.id));
  const markTopic = useMarkTopic();

  // Product's order: read or unread, end a partner's topic, 移到…, rename, pin, archive; under a hairline fork and hide,
  // which the row's menu had before the one list. The rest stays under ⋯ inside the chat.
  const orderedEntries = useMemo<SessionActionDescriptor[]>(() => {
    const byId = new Map(sessionActions.map((action) => [action.id, action]));
    const end = byId.get('end');
    const entries: SessionActionDescriptor[] = [];
    if (mark) {
      entries.push({
        id: 'mark',
        group: 'organize',
        icon: mark === 'read' ? CheckCheck : Mail,
        label: t(mark === 'read' ? 'workbench.inbox.markRead' : 'workbench.inbox.markUnread'),
        onSelect: () => markTopic(topic, mark),
      });
    }
    if (end) entries.push(end);
    if (topic.capabilities.can_move && !isSessionReadOnly(topic)) {
      entries.push({
        id: 'move',
        group: 'organize',
        icon: FolderInput,
        label: t('topics.menu.move'),
        onSelect: () => undefined,
      });
    }
    const rename = byId.get('rename');
    const pin = byId.get('pin');
    const archive = byId.get('archive');
    const fork = byId.get('fork');
    const visibility = byId.get('visibility');

    for (const entry of [rename, pin, archive, fork, visibility]) if (entry) entries.push(entry);
    return entries;
  }, [mark, markTopic, sessionActions, t, topic]);

  const handleSelectAction = useCallback(
    (entry: SessionActionDescriptor) => {
      if (entry.disabled) return;
      if (entry.id === 'move') {
        setStep('move');
        return;
      }
      if (entry.id === 'rename') {
        suppressFocusReturnRef.current = true;
        entry.onSelect();
        onClose();
        return;
      }
      if (entry.id === 'mark' || entry.id === 'end' || entry.id === 'pin' || entry.id === 'fork' || entry.id === 'visibility') {
        entry.onSelect();
        closeMenu();
        return;
      }
      if (entry.id === 'archive') {
        setStep('archive');
        entry.onSelect();
        return;
      }
      entry.onSelect();
    },
    [closeMenu, onClose],
  );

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
          onOwnAction?.(topic.id);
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
    try {
      const result = await move(topic.id, projectId, { confirmShared: true });
      if (!mountedRef.current) return;
      if (result === 'moved') {
        onOwnAction?.(topic.id);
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
            className="max-w-sm gap-1 outline-none max-md:px-3 max-md:pt-3"
            aria-describedby={undefined}
            closeLabel={t('common.close')}
            // Only the keyboard lands on the first action. After a press the sheet itself takes the focus:
            // on a page nobody has touched yet, the browser would ring the first action as if it were chosen.
            onOpenAutoFocus={(event) => {
              if (document.activeElement?.matches(':focus-visible')) return;
              event.preventDefault();
              (event.currentTarget as HTMLElement).focus();
            }}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              restoreFocusToRow();
            }}
          >
            {step === 'actions' ? (
              <>
                <DialogTitle className="flex items-center gap-2.5 pl-3 pr-9 pb-1.5 text-sm font-semibold">
                  <TopicFace topic={topic} size={24} />
                  <span className="min-w-0 truncate">{displayTitle}</span>
                </DialogTitle>
                <TopicActionRows
                  entries={orderedEntries}
                  variant="sheet"
                  label={t('workbench.sessionActions')}
                  onSelect={handleSelectAction}
                  onEnterMove={() => setStep('move')}
                />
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
            collisionPadding={8}
            data-settings-interaction-owner="true"
            className="max-h-[45vh] w-44 overflow-y-auto p-1"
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
              <TopicActionRows
                entries={orderedEntries}
                variant="popover"
                label={t('workbench.sessionActions')}
                onSelect={handleSelectAction}
                onEnterMove={() => setStep('move')}
              />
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

const TopicActionRows: React.FC<{
  entries: readonly SessionActionDescriptor[];
  variant: 'sheet' | 'popover';
  label: string;
  onSelect: (entry: SessionActionDescriptor) => void;
  onEnterMove: () => void;
}> = ({ entries, variant, label, onSelect, onEnterMove }) => {
  const buttonsRef = useRef<Array<HTMLButtonElement | null>>([]);
  const isSheet = variant === 'sheet';
  const reasonId = useId();
  const [reasonShown, setReasonShown] = useState(false);

  const moveFocus = (from: number, delta: number) => {
    if (entries.length === 0) return;
    const next = (from + delta + entries.length) % entries.length;
    buttonsRef.current[next]?.focus();
  };

  return (
    <div role="group" aria-label={label} className="flex flex-col">
      {entries.map((entry, index) => {
        const Icon = entry.icon;
        const isMove = entry.id === 'move';
        const reason = entry.disabled ? entry.title : undefined;
        const below = index > 0 && entry.group === 'continue' && entries[index - 1].group !== 'continue';
        return (
          <Fragment key={entry.id}>
          {below && <div aria-hidden="true" className="my-1 h-px shrink-0 bg-border" />}
          <button
            ref={(node) => {
              buttonsRef.current[index] = node;
            }}
            type="button"
            // Greyed, it can still be reached and says why when it is pressed.
            aria-disabled={entry.disabled || undefined}
            aria-describedby={reason ? reasonId : undefined}
            data-topic-action={entry.id}
            onClick={() => (entry.disabled ? setReasonShown(Boolean(reason)) : onSelect(entry))}
            onKeyDown={(event) => {
              if (event.key === 'ArrowDown') {
                event.preventDefault();
                moveFocus(index, 1);
              } else if (event.key === 'ArrowUp') {
                event.preventDefault();
                moveFocus(index, -1);
              } else if (event.key === 'Home') {
                event.preventDefault();
                buttonsRef.current[0]?.focus();
              } else if (event.key === 'End') {
                event.preventDefault();
                buttonsRef.current[entries.length - 1]?.focus();
              } else if (event.key === 'ArrowRight' && isMove && !isSheet) {
                event.preventDefault();
                onEnterMove();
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
                  : entry.mint
                    ? 'text-mint-ink hover:bg-mint-soft active:bg-mint-soft'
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
                  (entry.danger || entry.mint) && !entry.disabled ? '' : 'text-muted',
                )}
                aria-hidden="true"
              />
            )}
            <span className="min-w-0 flex-1 truncate">{entry.label}</span>
            {isMove && !isSheet ? (
              <ChevronRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            ) : null}
          </button>
          {reason && (
            <span id={reasonId} role="note" className={reasonShown ? clsx('text-muted', isSheet ? 'px-3 pb-2 text-[12px]' : 'px-2 pb-1.5 text-[11px]') : 'sr-only'}>
              {reason}
            </span>
          )}
          </Fragment>
        );
      })}
    </div>
  );
};
