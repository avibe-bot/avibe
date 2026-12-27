// Pointer sensors for @dnd-kit that cancel cleanly on window blur, hidden document,
// or pointer/touch loss without dispatching fake system events (such as `visibilitychange`
// on `window`, which lib/native.ts listens for as an App return).
import type * as React from 'react';
import type {
  AbstractPointerSensorOptions,
  Activators,
  Coordinates,
  SensorInstance,
  SensorProps,
} from '@dnd-kit/core';

type PointerEvents = {
  move: 'mousemove' | 'touchmove';
  end: 'mouseup' | 'touchend';
  cancel?: 'touchcancel';
};

const activeSensorCancels = new Set<() => void>();

/** Cancel every currently running pointer sensor directly, without synthetic DOM events. */
export function cancelActivePointerSensors(): void {
  for (const cancel of [...activeSensorCancels]) cancel();
}

function getCoordinates(event: Event): Coordinates | null {
  if ('touches' in event) {
    const touchEvent = event as TouchEvent;
    const point = touchEvent.touches[0] ?? touchEvent.changedTouches[0];
    return point ? { x: point.clientX, y: point.clientY } : null;
  }
  if ('clientX' in event && 'clientY' in event) {
    const mouse = event as MouseEvent;
    return { x: mouse.clientX, y: mouse.clientY };
  }
  return null;
}

function distanceOf(a: Coordinates, b: Coordinates): number {
  return Math.hypot(a.x - b.x, a.y - b.y);
}

function exceedsMeasurement(
  delta: Coordinates,
  limit: number | { x?: number; y?: number },
): boolean {
  if (typeof limit === 'number') return Math.hypot(delta.x, delta.y) >= limit;
  if (limit.x !== undefined && Math.abs(delta.x) >= limit.x) return true;
  if (limit.y !== undefined && Math.abs(delta.y) >= limit.y) return true;
  return false;
}

function preventDefault(event: Event): void {
  if (event.cancelable) event.preventDefault();
}

function stopPropagation(event: Event): void {
  event.stopPropagation();
}

class CancelablePointerSensor implements SensorInstance {
  public autoScrollEnabled = true;

  private readonly props: SensorProps<AbstractPointerSensorOptions>;
  private readonly doc: Document;
  private readonly win: Window;
  private readonly listenerTarget: EventTarget;
  private readonly events: PointerEvents;
  private readonly initialCoordinates: Coordinates | null;
  private readonly activeController = new AbortController();
  private readonly postStartController = new AbortController();
  private timeoutId: ReturnType<typeof setTimeout> | null = null;
  private activated = false;
  private ended = false;

  constructor(
    props: SensorProps<AbstractPointerSensorOptions>,
    events: PointerEvents,
    listenerTarget?: EventTarget,
  ) {
    this.props = props;
    this.events = events;
    const target = props.event.target as Node | null;
    this.doc = target?.ownerDocument ?? document;
    this.win = this.doc.defaultView ?? window;
    this.listenerTarget = listenerTarget ?? this.win;
    this.initialCoordinates = getCoordinates(props.event);
    this.attach();
  }

  private removeTextSelection = () => {
    this.doc.getSelection()?.removeAllRanges();
  };

  private attach(): void {
    const { signal } = this.activeController;
    const { activationConstraint, bypassActivationConstraint } = this.props.options;

    activeSensorCancels.add(this.handleCancel);

    this.listenerTarget.addEventListener(this.events.move, this.handleMove, { passive: false, signal });
    this.listenerTarget.addEventListener(this.events.end, this.handleEnd, { signal });
    if (this.events.cancel) {
      this.listenerTarget.addEventListener(this.events.cancel, this.handleCancel, { signal });
    }

    this.win.addEventListener('resize', this.handleCancel, { signal });
    this.win.addEventListener('blur', this.handleCancel, { signal });
    this.win.addEventListener('pointercancel', this.handleCancel, { capture: true, signal });
    this.win.addEventListener('dragstart', preventDefault, { signal });
    this.win.addEventListener('contextmenu', preventDefault, { signal });
    this.doc.addEventListener(
      'visibilitychange',
      () => {
        if (this.doc.hidden) this.handleCancel();
      },
      { signal },
    );
    this.doc.addEventListener('keydown', this.handleKeydown, { signal });

    if (activationConstraint) {
      if (
        bypassActivationConstraint?.({
          event: this.props.event,
          activeNode: this.props.activeNode,
          options: this.props.options,
        })
      ) {
        this.handleStart();
        return;
      }

      if ('delay' in activationConstraint) {
        this.timeoutId = setTimeout(this.handleStart, activationConstraint.delay);
        this.handlePending();
        return;
      }

      if ('distance' in activationConstraint) {
        this.handlePending();
        return;
      }
    }

    this.handleStart();
  }

  private detach(): void {
    activeSensorCancels.delete(this.handleCancel);
    this.activeController.abort();
    if (this.timeoutId !== null) {
      clearTimeout(this.timeoutId);
      this.timeoutId = null;
    }
    // Keep click/selection guards through the trailing click event after release.
    setTimeout(() => {
      this.postStartController.abort();
    }, 50);
  }

  private handlePending(offset?: Coordinates): void {
    const { activationConstraint } = this.props.options;
    if (!activationConstraint || !this.initialCoordinates) return;
    this.props.onPending(this.props.active, activationConstraint, this.initialCoordinates, offset);
  }

  private handleStart = () => {
    if (this.ended || this.activated || !this.initialCoordinates) return;
    this.activated = true;
    const { signal } = this.postStartController;
    this.doc.addEventListener('click', stopPropagation, { capture: true, signal });
    this.removeTextSelection();
    this.doc.addEventListener('selectionchange', this.removeTextSelection, { signal });
    this.props.onStart(this.initialCoordinates);
  };

  private handleMove = (event: Event) => {
    if (this.ended || !this.initialCoordinates) return;
    const coordinates = getCoordinates(event);
    if (!coordinates) return;
    const delta: Coordinates = {
      x: this.initialCoordinates.x - coordinates.x,
      y: this.initialCoordinates.y - coordinates.y,
    };

    const { activationConstraint } = this.props.options;
    if (!this.activated && activationConstraint) {
      if ('distance' in activationConstraint) {
        if (
          activationConstraint.tolerance !== undefined
          && exceedsMeasurement(delta, activationConstraint.tolerance)
        ) {
          this.handleCancel();
          return;
        }
        if (exceedsMeasurement(delta, activationConstraint.distance)) {
          this.handleStart();
          return;
        }
      } else if ('delay' in activationConstraint) {
        if (
          typeof activationConstraint.tolerance === 'number'
            ? distanceOf(this.initialCoordinates, coordinates) > activationConstraint.tolerance
            : exceedsMeasurement(delta, activationConstraint.tolerance)
        ) {
          this.handleCancel();
          return;
        }
      }
      this.handlePending(delta);
      return;
    }

    if (event.cancelable) event.preventDefault();
    this.props.onMove(coordinates);
  };

  private handleEnd = () => {
    if (this.ended) return;
    this.ended = true;
    this.detach();
    if (!this.activated) this.props.onAbort(this.props.active);
    this.props.onEnd();
  };

  private handleCancel = () => {
    if (this.ended) return;
    this.ended = true;
    this.detach();
    if (!this.activated) this.props.onAbort(this.props.active);
    this.props.onCancel();
  };

  private handleKeydown = (event: KeyboardEvent) => {
    if (event.code === 'Escape') this.handleCancel();
  };
}

export class CancelableMouseSensor extends CancelablePointerSensor {
  constructor(props: SensorProps<AbstractPointerSensorOptions>) {
    const target = props.event.target as Node | null;
    super(props, { move: 'mousemove', end: 'mouseup' }, target?.ownerDocument ?? document);
  }

  static activators: Activators<AbstractPointerSensorOptions> = [
    {
      eventName: 'onMouseDown',
      handler: ({ nativeEvent: event }: React.MouseEvent, { onActivation }) => {
        if (event.button === 2) return false;
        onActivation?.({ event });
        return true;
      },
    },
  ];
}

export class CancelableTouchSensor extends CancelablePointerSensor {
  constructor(props: SensorProps<AbstractPointerSensorOptions>) {
    super(props, { move: 'touchmove', end: 'touchend', cancel: 'touchcancel' });
  }

  static activators: Activators<AbstractPointerSensorOptions> = [
    {
      eventName: 'onTouchStart',
      handler: ({ nativeEvent: event }: React.TouchEvent, { onActivation }) => {
        if (event.touches.length > 1) return false;
        onActivation?.({ event });
        return true;
      },
    },
  ];

  static setup() {
    // Non-capture, non-passive touchmove listener required by iOS Safari so dynamic
    // touchmove handlers can call preventDefault() once a drag activates.
    const noop = () => {};
    window.addEventListener('touchmove', noop, { capture: false, passive: false });
    return () => {
      window.removeEventListener('touchmove', noop);
    };
  }
}
