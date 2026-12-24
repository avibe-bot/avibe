// Shared fake-server runtime for `/api/mail/mailboxes*` and `/api/mail/friends*` fixtures:
// persistent & queued refusals, broken-200 injection, delays, pause gates (before or after
// computing a response so read-race tests deliver genuinely stale snapshots), and multi-window events.
import { LettersApiError } from '@/components/workbench/letters/lettersWire';

export interface HeldRequestHandle {
  /** Resolves once the paused request reaches its hold point. */
  entered: Promise<void>;
  /** Releases the held request so it finishes and responds. */
  release: () => void;
}

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      'Content-Type': 'application/json',
      'Cache-Control': 'private, no-store',
    },
  });
}

export function parseRequestJsonBody(init?: RequestInit): Record<string, unknown> {
  return typeof init?.body === 'string'
    ? (JSON.parse(init.body) as Record<string, unknown>)
    : {};
}

export function createLettersFakeRuntime<TAction extends string, TRefusal extends { error: string }>(
  statusForRefusal: (refusal: TRefusal) => number,
  initialListener?: () => void,
) {
  const listeners = new Set<() => void>();
  if (initialListener) listeners.add(initialListener);

  const persistentRefusals = new Map<TAction, TRefusal>();
  const queuedRefusals = new Map<TAction, TRefusal[]>();
  const broken200Queue = new Map<TAction, string[]>();
  const delays = new Map<TAction, number>();
  const heldGates = new Map<TAction, Array<{ resolveEntered: () => void; gate: Promise<void> }>>();

  const waitGateAndDelay = async (action: TAction): Promise<void> => {
    const heldList = heldGates.get(action);
    if (heldList && heldList.length > 0) {
      const next = heldList.shift()!;
      next.resolveEntered();
      await next.gate;
    }
    const ms = delays.get(action) ?? 0;
    if (ms > 0) await new Promise((resolve) => setTimeout(resolve, ms));
  };

  const takeRefusal = (action: TAction): TRefusal | null => {
    const queued = queuedRefusals.get(action);
    if (queued && queued.length > 0) return queued.shift()!;
    return persistentRefusals.get(action) ?? null;
  };

  const checkRefusal = (
    action: TAction,
    makeError: (status: number, refusal: TRefusal) => LettersApiError<TRefusal>,
  ): void => {
    const refusal = takeRefusal(action);
    if (refusal) throw makeError(statusForRefusal(refusal), refusal);
  };

  const execute = async (
    action: TAction,
    fn: () => Promise<unknown>,
    opts?: { holdAfterCompute?: boolean },
  ): Promise<Response> => {
    const brokenList = broken200Queue.get(action);
    if (brokenList && brokenList.length > 0) {
      await waitGateAndDelay(action);
      return new Response(brokenList.shift()!, {
        status: 200,
        headers: { 'Content-Type': 'application/json', 'Cache-Control': 'private, no-store' },
      });
    }
    try {
      if (opts?.holdAfterCompute) {
        const result = await fn();
        await waitGateAndDelay(action);
        return jsonResponse(result, 200);
      }
      await waitGateAndDelay(action);
      return jsonResponse(await fn(), 200);
    } catch (err) {
      if (err instanceof LettersApiError) return jsonResponse(err.refusal, err.status);
      return jsonResponse({ error: 'later' }, 503);
    }
  };

  return {
    checkRefusal,
    execute,
    emitMutated: () => {
      for (const listener of listeners) listener();
    },
    subscribe: (listener: () => void): (() => void) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    setRefusal: (action: TAction, refusal: TRefusal | null) => {
      if (refusal === null) persistentRefusals.delete(action);
      else persistentRefusals.set(action, refusal);
    },
    queueRefusal: (action: TAction, refusal: TRefusal) => {
      const list = queuedRefusals.get(action) ?? [];
      list.push(refusal);
      queuedRefusals.set(action, list);
    },
    queueBroken200: (action: TAction, rawBody = 'truncated-not-json') => {
      const list = broken200Queue.get(action) ?? [];
      list.push(rawBody);
      broken200Queue.set(action, list);
    },
    setDelay: (action: TAction, ms: number) => {
      if (ms <= 0) delays.delete(action);
      else delays.set(action, ms);
    },
    pauseNext: (action: TAction): HeldRequestHandle => {
      let resolveEntered!: () => void;
      const entered = new Promise<void>((resolve) => {
        resolveEntered = resolve;
      });
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const list = heldGates.get(action) ?? [];
      list.push({ resolveEntered, gate });
      heldGates.set(action, list);
      return { entered, release };
    },
  };
}
