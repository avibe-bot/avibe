import { TransportUnavailable } from './http-stream';
import type { InstancePin } from './manifest-trust';

export const loopbackBudgetMs = 750;
export const lanBudgetMs = 600;

export async function selectBrowserRoute<T>(
  candidate: InstancePin['localCandidate'],
  connect: (port?: number, signal?: AbortSignal, host?: string) => Promise<T>,
  stopped: () => boolean,
  now = () => Date.now() / 1000,
  budget = loopbackBudgetMs,
  lan: InstancePin['lanCandidates'] = [],
): Promise<T> {
  const local = candidate ? [{ ...candidate, host: undefined }] : [];
  for (const route of [...local, ...lan]) {
    if (stopped()) throw new TransportUnavailable('Connection stopped');
    if (route.expires <= now()) continue;
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), route.host === undefined ? budget : lanBudgetMs);
    try {
      return await (route.host === undefined ? connect(route.port, abort.signal) : connect(route.port, abort.signal, route.host));
    } catch (error) {
      if (!(error instanceof TransportUnavailable) || stopped()) throw error;
    } finally {
      clearTimeout(timer);
    }
  }
  if (stopped()) throw new TransportUnavailable('Connection stopped');
  return connect();
}
