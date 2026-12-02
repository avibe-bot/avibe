import { useCallback, useState } from 'react';
import { useStatus } from '@/context/StatusContext';

export interface ServiceControlHandlers {
  onBefore?: () => void;
  onError?: (error: unknown) => void;
}

/**
 * Shared service control action runner and pending state for Settings > Service,
 * the desktop sidebar refusal notice, and the phone drawer.
 *
 * Uses `StatusProvider`'s shared `controlPending` when mounted inside the real
 * provider so every Start/Stop/Restart button reflects the same in-flight state,
 * with a local fallback for isolated component tests that mock `useStatus`
 * without `controlPending`.
 */
export function useServiceControlAction() {
  const { control, controlPending } = useStatus();
  const [localPendingAction, setLocalPendingAction] = useState<string | null>(null);
  const pendingAction = controlPending ?? localPendingAction;
  const isPending = Boolean(pendingAction);

  const runAction = useCallback(
    async (action: string, handlers?: ServiceControlHandlers) => {
      if (pendingAction) return;
      handlers?.onBefore?.();
      setLocalPendingAction(action);
      try {
        await control(action);
      } catch (error) {
        console.error('Service control action failed', error);
        handlers?.onError?.(error);
      } finally {
        setLocalPendingAction(null);
      }
    },
    [control, pendingAction],
  );

  return {
    runAction,
    pendingAction,
    isPending,
    isStarting: pendingAction === 'start',
  };
}
