// A partner's model, effort and speed, written one after the other. The queues live outside the page,
// so a choice he made just before leaving ("Open conversation" while a write is out) still arrives, and
// whichever page shows the partner by then is told.
import type { ApiContextType, VibeAgentFull, VibeAgentUpdatePayload } from '../../context/ApiContext';
import { patchLocalStoreSessionRoute } from '../../lib/localStore';
import { overwritesRefusedFields } from '../../lib/useCoalescedWrite';

type Waiter = {
  resolve: (agent: VibeAgentFull | undefined) => void;
  reject: (error: unknown) => void;
};
type Pending = { patch: VibeAgentUpdatePayload; waiters: Waiter[] };
type Queue = { inFlight: boolean; reconcileAfter: boolean; pending?: Pending };

/** The page that shows the partner. */
export type PartnerQueueHost = {
  beginMutation: (name: string) => number;
  onCommitted: (name: string, agent: VibeAgentFull) => void;
  onError: (name: string, error: unknown, seq: number) => void;
  onBurstDone: (name: string, shouldReconcile: boolean) => void;
};

const queues = new Map<string, Queue>();
let host: PartnerQueueHost | null = null;

const pendingOf = (queue: Queue): Pending | undefined => queue.pending;

/** Told about every write from now on, until the returned function is called. */
export function hostPartnerRouteWrites(next: PartnerQueueHost): () => void {
  host = next;
  return () => {
    if (host === next) host = null;
  };
}

/** True while a write of this partner is out; the page is then asked to read again once it is done. */
export function readAfterPartnerRouteWrite(name: string): boolean {
  const queue = queues.get(name);
  if (!queue?.inFlight) return false;
  queue.reconcileAfter = true;
  return true;
}

export function enqueuePartnerRoutePatch(
  api: Pick<ApiContextType, 'getVibeAgent' | 'updateVibeAgent'>,
  name: string,
  patch: VibeAgentUpdatePayload,
): Promise<VibeAgentFull | undefined> {
  const queue: Queue = queues.get(name) ?? { inFlight: false, reconcileAfter: false };
  queues.set(name, queue);
  const promise = new Promise<VibeAgentFull | undefined>((resolve, reject) => {
    if (queue.pending) {
      queue.pending.patch = { ...queue.pending.patch, ...patch };
      queue.pending.waiters.push({ resolve, reject });
    } else {
      queue.pending = { patch: { ...patch }, waiters: [{ resolve, reject }] };
    }
  });
  if (queue.inFlight) return promise;
  queue.inFlight = true;
  void (async () => {
    let hadFailure = false;
    try {
      while (queue.pending) {
        const { patch: currentPatch, waiters } = queue.pending;
        queue.pending = undefined;
        const seq = host?.beginMutation(name) ?? 0;
        try {
          const result = await api.updateVibeAgent(name, currentPatch);
          if (!result.ok) throw result;
          let settledAgent: VibeAgentFull | undefined = result.agent;
          if (!settledAgent) {
            try {
              const fresh = await api.getVibeAgent(name, {
                cache: false, expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
              });
              if (fresh.ok && fresh.agent?.name === name) settledAgent = fresh.agent;
            } catch {
              // The PATCH already succeeded; a transient follow-up read error must not fail it.
            }
          }
          if (settledAgent?.bot?.handle) {
            patchLocalStoreSessionRoute(`ses_${settledAgent.bot.handle}`, {
              agent_name: settledAgent.name,
              model: settledAgent.model,
              reasoning_effort: settledAgent.reasoning_effort,
              speed: settledAgent.speed ?? null,
            });
          }
          if (settledAgent) host?.onCommitted(name, settledAgent);
          for (const waiter of waiters) waiter.resolve(settledAgent);
        } catch (err) {
          hadFailure = true;
          host?.onError(name, err, seq);
          for (const waiter of waiters) waiter.reject(err);
          // A refused model drops any effort/speed chosen against it; a replacement that
          // overwrites the refused fields still runs so the newer choice wins.
          const next = pendingOf(queue);
          if (next && !overwritesRefusedFields(next.patch, currentPatch)) {
            queue.pending = undefined;
            for (const waiter of next.waiters) waiter.reject(err);
          }
        }
      }
    } finally {
      const shouldReconcile = hadFailure || queue.reconcileAfter;
      queue.inFlight = false;
      queue.reconcileAfter = false;
      if (!pendingOf(queue)) queues.delete(name);
      host?.onBurstDone(name, shouldReconcile);
    }
  })();
  return promise;
}
