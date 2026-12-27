// Thin subclasses of @dnd-kit's MouseSensor and TouchSensor that remember the
// running instance so window blur / hidden document / lost pointer can cancel
// it through its own `handleCancel` without dispatching fake system events.
import {
  MouseSensor,
  TouchSensor,
  type MouseSensorOptions,
  type PointerSensorProps,
  type SensorProps,
} from '@dnd-kit/core';

type InternalCancelable = { handleCancel?: () => void };

const activeSensorCancels = new Set<() => void>();

/** Cancel every currently running pointer sensor directly, without synthetic DOM events. */
export function cancelActivePointerSensors(): void {
  for (const cancel of [...activeSensorCancels]) cancel();
}

function registerSensor<T extends { onEnd: () => void; onCancel: () => void }>(props: T) {
  let cancel: (() => void) | null = null;
  let finished = false;
  const unregister = () => {
    finished = true;
    if (cancel) activeSensorCancels.delete(cancel);
  };
  const wrapped: T = {
    ...props,
    onEnd: () => {
      unregister();
      props.onEnd();
    },
    onCancel: () => {
      unregister();
      props.onCancel();
    },
  };
  const attach = (instance: InternalCancelable) => {
    cancel = () => {
      if (typeof instance.handleCancel !== 'function') {
        throw new Error('dnd-kit pointer sensor no longer exposes handleCancel');
      }
      instance.handleCancel();
    };
    if (!finished) activeSensorCancels.add(cancel);
  };
  return { wrapped, attach };
}

export class CancelableMouseSensor extends MouseSensor {
  constructor(props: SensorProps<MouseSensorOptions>) {
    const { wrapped, attach } = registerSensor(props);
    super(wrapped);
    attach(this as unknown as InternalCancelable);
  }
}

export class CancelableTouchSensor extends TouchSensor {
  constructor(props: PointerSensorProps) {
    const { wrapped, attach } = registerSensor(props);
    super(wrapped);
    attach(this as unknown as InternalCancelable);
  }
}
