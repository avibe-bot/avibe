// Executor and gateway order lists built on @dnd-kit. `SortableOrderList` serves the Models › Tools
// lists (with dnd-kit's own keyboard sensor and announcements). `PointerSortableList` / `PointerSortableRow`
// share the same pointer/touch sensors, vertical modifier, reduced-motion transitions, overlay portal and
// window drag cursor with the three gateway lists whose keyboard protocols and live regions stay their own.
import * as React from 'react';
import { createPortal } from 'react-dom';
import {
  DndContext, DragOverlay, KeyboardSensor, closestCenter,
  defaultDropAnimationSideEffects, useSensor, useSensors, type Announcements, type Modifier,
} from '@dnd-kit/core';
import { SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { useTranslation } from 'react-i18next';

import { CancelableMouseSensor, CancelableTouchSensor, cancelActivePointerSensors } from '@/lib/dndSensors';
import { DRAG_HANDLE_HOLD, useWindowDragCursor } from '@/lib/dragCursor';
import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { useReducedMotion } from '@/lib/motion';
import { useSortableItems } from '@/lib/sortableItems';
import { cn } from '@/lib/utils';

/** What the row's drag handle (its ordinal) spreads onto itself; null for a row that does not move. */
export type OrderDragHandle = React.ComponentPropsWithRef<'button'> | null;

/** Pointer/touch handle props for lists that own their own keyboard interaction and ARIA state. */
export type PointerSortableHandle = {
  ref: (node: HTMLButtonElement | null) => void;
  'data-drag-handle': typeof DRAG_HANDLE_HOLD;
  onMouseDown?: React.MouseEventHandler<HTMLButtonElement>;
  onTouchStart?: React.TouchEventHandler<HTMLButtonElement>;
  onPointerDown?: React.PointerEventHandler<HTMLButtonElement>;
};

const verticalOnly: Modifier = ({ transform }) => ({ ...transform, x: 0 });

const holdPress: React.PointerEventHandler<HTMLElement> = (event) => selectNothingWhileHeld(event);

const sortableTransition = (reducedMotion: boolean) => (reducedMotion ? null : { duration: 220, easing: 'ease' });

const SILENT_DND_ANNOUNCEMENTS: Announcements = {
  onDragStart: () => undefined,
  onDragOver: () => undefined,
  onDragEnd: () => undefined,
  onDragCancel: () => undefined,
};

function usePointerSortableSensors() {
  return useSensors(
    useSensor(CancelableMouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(CancelableTouchSensor, { activationConstraint: { delay: 300, tolerance: 8 } }),
  );
}

/**
 * Shared pointer/touch sortable list for dialogs that keep their own keyboard
 * navigation, roving focus, and polite live-region announcements.
 */
export const PointerSortableList: React.FC<{
  items: readonly string[];
  onDragStart?: (id: string) => void;
  onReorder: (from: number, to: number) => void;
  onDragEnd?: () => void;
  /** Synchronous ref held true while a pointer drag is active (and through the Escape
   *  tick that cancels it), so an enclosing Radix dialog stays open on Escape. */
  draggingRef?: React.MutableRefObject<boolean>;
  renderOverlay?: (activeId: string) => React.ReactNode;
  children: React.ReactNode;
}> = ({ items, onDragStart, onReorder, onDragEnd, draggingRef, renderOverlay, children }) => {
  const reducedMotion = useReducedMotion();
  const sensors = usePointerSortableSensors();
  const ids = useSortableItems(items);
  const [activeId, setActiveId] = React.useState<string | null>(null);
  const dragCursor = useWindowDragCursor(cancelActivePointerSensors);

  React.useEffect(() => () => {
    if (draggingRef) draggingRef.current = false;
  }, [draggingRef]);

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={closestCenter}
      modifiers={[verticalOnly]}
      accessibility={{
        container: typeof document !== 'undefined' ? document.body : undefined,
        announcements: SILENT_DND_ANNOUNCEMENTS,
        screenReaderInstructions: { draggable: '' },
        restoreFocus: false,
      }}
      onDragStart={({ active }) => {
        dragCursor.start();
        if (draggingRef) draggingRef.current = true;
        const id = String(active.id);
        setActiveId(id);
        onDragStart?.(id);
      }}
      onDragCancel={() => {
        dragCursor.end();
        setActiveId(null);
        if (draggingRef) {
          // Keep the guard across the synchronous Escape dispatch in case dnd-kit's
          // keydown listener ran before Radix's DismissableLayer listener.
          queueMicrotask(() => {
            if (!dragCursor.activeRef.current) draggingRef.current = false;
          });
        }
        onDragEnd?.();
      }}
      onDragEnd={({ active, over }) => {
        dragCursor.end();
        if (draggingRef) draggingRef.current = false;
        setActiveId(null);
        const from = ids.indexOf(String(active.id));
        const to = over ? ids.indexOf(String(over.id)) : -1;
        if (from >= 0 && to >= 0 && from !== to) onReorder(from, to);
        onDragEnd?.();
      }}
    >
      <SortableContext items={ids} strategy={verticalListSortingStrategy}>
        {children}
      </SortableContext>
      {renderOverlay && typeof document !== 'undefined' && createPortal(
        <DragOverlay
          className="pointer-events-none"
          transition={reducedMotion ? '' : undefined}
          dropAnimation={reducedMotion ? null : {
            duration: 220,
            easing: 'ease',
            sideEffects: defaultDropAnimationSideEffects({ styles: { active: { opacity: '0' } } }),
          }}
        >
          {activeId !== null ? renderOverlay(activeId) : null}
        </DragOverlay>,
        document.body,
      )}
    </DndContext>
  );
};

export const PointerSortableRow: React.FC<{
  id: string;
  disabled: boolean;
  as?: 'li' | 'div';
  className?: string;
  rowAttrs?: Record<`data-${string}`, string | boolean | undefined>;
  children: (handle: PointerSortableHandle, state: { isDragging: boolean }) => React.ReactNode;
}> = ({ id, disabled, as = 'li', className, rowAttrs, children }) => {
  const reducedMotion = useReducedMotion();
  const { listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({
    id,
    disabled,
    transition: sortableTransition(reducedMotion),
  });
  const handle: PointerSortableHandle = {
    ref: setActivatorNodeRef,
    'data-drag-handle': DRAG_HANDLE_HOLD,
    ...(disabled ? {} : {
      onMouseDown: listeners?.onMouseDown as React.MouseEventHandler<HTMLButtonElement> | undefined,
      onTouchStart: listeners?.onTouchStart as React.TouchEventHandler<HTMLButtonElement> | undefined,
      onPointerDown: holdPress,
    }),
  };
  const style: React.CSSProperties = { transform: CSS.Translate.toString(transform), transition };
  const classes = cn(className, isDragging && 'opacity-0');
  if (as === 'div') {
    return (
      <div ref={setNodeRef} {...rowAttrs} className={classes} style={style}>
        {children(handle, { isDragging })}
      </div>
    );
  }
  return (
    <li ref={setNodeRef} {...rowAttrs} className={classes} style={style}>
      {children(handle, { isDragging })}
    </li>
  );
};

const SortableRow: React.FC<{
  id: string;
  /** No drag can start now (a save is out); the handle stays mounted, so a keyboard user keeps their place. */
  disabled: boolean;
  /** The row has a handle at all: a list of one has nothing to reorder. */
  handled: boolean;
  className: string;
  attrs: Record<string, string>;
  children: (handle: OrderDragHandle) => React.ReactNode;
}> = ({ id, disabled, handled, className, attrs, children }) => {
  const reducedMotion = useReducedMotion();
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({
    id,
    disabled,
    transition: sortableTransition(reducedMotion),
  });
  return (
    <li
      ref={setNodeRef}
      {...attrs}
      className={cn(className, isDragging && 'is-dragging')}
      style={{ transform: CSS.Translate.toString(transform), transition }}
    >
      {/* Disabled, the handle keeps its node and focus with no listeners and aria-disabled set. */}
      {children(handled ? { ...attributes, ...listeners, onPointerDown: disabled ? undefined : holdPress, ref: setActivatorNodeRef } : null)}
    </li>
  );
};

export function SortableOrderList<Row>({
  rows, idOf, nameOf, isOn, pending, label, listRef, rowClassName, rowAttrs, onReorder, children,
}: {
  /** In the server's order, switched-off rows last. */
  rows: readonly Row[];
  idOf: (row: Row) => string;
  nameOf: (row: Row) => string;
  isOn: (row: Row) => boolean;
  /** A write for this list is out: nothing moves until the server answers it. */
  pending: boolean;
  label: string;
  listRef?: React.Ref<HTMLOListElement>;
  rowClassName: (row: Row) => string;
  rowAttrs: (row: Row) => Record<string, string>;
  /** A drop: the switched-on rows' ids before it, and the row's move within them. */
  onReorder: (shown: string[], from: number, to: number) => void;
  children: (row: Row, index: number, handle: OrderDragHandle) => React.ReactNode;
}) {
  const { t } = useTranslation();
  const dragLostRef = React.useRef(false);
  const dragCursor = useWindowDragCursor(() => {
    dragLostRef.current = true;
    cancelActivePointerSensors();
  });
  const sensors = useSensors(
    useSensor(CancelableMouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(CancelableTouchSensor, { activationConstraint: { delay: 300, tolerance: 8 } }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
      keyboardCodes: { start: ['Space'], cancel: ['Escape'], end: ['Space'] },
    }),
  );
  const on = rows.filter(isOn);
  const off = rows.filter((row) => !isOn(row));
  const served = on.map(idOf);
  // The dropped order, shown while its save is out, so the row does not jump back first. Once the server shows it,
  // or the save has been out and settled (refused, or answered with another order), the server's order is shown.
  const [dropped, setDropped] = React.useState<{ order: string[]; sent: boolean } | null>(null);
  if (dropped !== null) {
    if (dropped.order.join('\n') === served.join('\n')) setDropped(null);
    else if (pending && !dropped.sent) setDropped({ ...dropped, sent: true });
    else if (!pending && dropped.sent) setDropped(null);
  }
  const ids = useSortableItems(
    dropped !== null && dropped.order.length === served.length && dropped.order.every((id) => served.includes(id)) ? dropped.order : served,
  );
  const byId = new Map(on.map((row) => [idOf(row), row] as const));
  const name = (id: string | number) => {
    const row = byId.get(String(id));
    return row ? nameOf(row) : '';
  };
  const handled = ids.length >= 2;
  return (
    <DndContext
      sensors={sensors}
      collisionDetection={closestCenter}
      modifiers={[verticalOnly]}
      accessibility={{
        container: typeof document !== 'undefined' ? document.body : undefined,
        screenReaderInstructions: { draggable: t('settings.models.tools.order.dragInstructions') },
        announcements: {
          onDragStart: ({ active }) => t('settings.models.tools.order.dragPickedUp', { source: name(active.id) }),
          onDragOver: ({ active, over }) => over
            ? t('settings.models.tools.order.dragPosition', { source: name(active.id), position: ids.indexOf(String(over.id)) + 1, count: ids.length })
            : undefined,
          onDragEnd: ({ active }) => t('settings.models.tools.order.dragDropped', { source: name(active.id) }),
          onDragCancel: ({ active }) => t('settings.models.tools.order.dragCancelled', { source: name(active.id) }),
        },
      }}
      onDragStart={() => {
        dragLostRef.current = false;
        dragCursor.start();
      }}
      onDragCancel={() => {
        dragLostRef.current = false;
        dragCursor.end();
      }}
      onDragEnd={({ active, over }) => {
        const lost = dragLostRef.current;
        dragLostRef.current = false;
        dragCursor.end();
        if (lost) return;
        const from = ids.indexOf(String(active.id));
        const to = ids.indexOf(String(over?.id));
        if (from < 0 || to < 0 || from === to) return;
        const next = [...ids];
        next.splice(to, 0, ...next.splice(from, 1));
        setDropped({ order: next, sent: false });
        onReorder(ids, from, to);
      }}
    >
      <SortableContext items={ids} strategy={verticalListSortingStrategy}>
        <ol ref={listRef} className="flex flex-col gap-1.5" aria-label={label}>
          {ids.map((id, index) => {
            const row = byId.get(id)!;
            return (
              <SortableRow key={id} id={id} disabled={pending || !handled} handled={handled} className={rowClassName(row)} attrs={rowAttrs(row)}>
                {(handle) => children(row, index, handle)}
              </SortableRow>
            );
          })}
          {off.map((row, index) => (
            <li key={idOf(row)} {...rowAttrs(row)} className={rowClassName(row)}>{children(row, ids.length + index, null)}</li>
          ))}
        </ol>
      </SortableContext>
    </DndContext>
  );
}

/** A row's position: its ordinal, which is also its drag handle while the row can move. */
export const OrderOrdinal: React.FC<{ index: number; off: boolean; handle: OrderDragHandle; name: string }> = ({ index, off, handle, name }) => {
  const { t } = useTranslation();
  const className = cn('model-hub-order-ordinal', index === 0 && !off && 'is-first');
  if (off) return <span className={className}>{t('settings.models.tools.order.offPosition')}</span>;
  if (!handle) return <span className={className}>{index + 1}</span>;
  return (
    <button
      type="button"
      {...handle}
      data-drag-handle={DRAG_HANDLE_HOLD}
      className={cn(className, 'is-handle')}
      aria-label={t('settings.models.tools.order.dragHandle', { source: name, position: index + 1 }) as string}
    >
      {index + 1}
    </button>
  );
};
