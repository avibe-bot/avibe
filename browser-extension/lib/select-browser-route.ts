import { TransportUnavailable } from './http-stream';
import type { InstancePin } from './manifest-trust';

export const loopbackBudgetMs = 750;

export async function selectBrowserRoute<T>(
  candidate: InstancePin['localCandidate'],
  connect: (port?: number, signal?: AbortSignal) => Promise<T>,
  stopped: () => boolean,
  now = () => Date.now() / 1000,
  budget = loopbackBudgetMs,
): Promise<T> {
  if (candidate && candidate.expires > now()) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), budget);
    try {
      return await connect(candidate.port, abort.signal);
    } catch (error) {
      if (!(error instanceof TransportUnavailable) || stopped()) throw error;
    } finally {
      clearTimeout(timer);
    }
  }
  if (stopped()) throw new TransportUnavailable('Connection stopped');
  return connect();
}
