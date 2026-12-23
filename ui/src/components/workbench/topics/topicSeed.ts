import type { WorkbenchMessage, WorkbenchSession } from '@/context/ApiContext';
import {
  getLocalSnapshotEpoch,
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotEpoch,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from '@/lib/localSnapshots';

/**
 * In-memory, reader-scoped hand-off from NewTopicPage to ChatPage right after the
 * first message POST succeeds, so ChatPage paints the created session and first
 * user message on its very first commit with zero empty-page flash.
 *
 * Never stored in persistent router history state: bound to the originating reader's
 * principal + authorization epoch, and wiped immediately on any principal change,
 * authorization change, or snapshot forget so another account revisiting a history
 * entry can never see the previous reader's message.
 */
export interface NewTopicRouteSeed {
  session: WorkbenchSession;
  message: WorkbenchMessage | null;
}

interface ScopedSeed extends NewTopicRouteSeed {
  principal: string | null;
  epoch: number;
}

const pendingSeeds = new Map<string, ScopedSeed>();

export function clearNewTopicRouteSeeds(): void {
  pendingSeeds.clear();
}

subscribeLocalSnapshotPrincipal(clearNewTopicRouteSeeds);
subscribeLocalSnapshotEpoch(clearNewTopicRouteSeeds);
subscribeLocalSnapshotForget(clearNewTopicRouteSeeds);

export function setNewTopicRouteSeed(sessionId: string, seed: NewTopicRouteSeed): void {
  if (!sessionId || seed.session.id !== sessionId) return;
  const principal = getLocalSnapshotPrincipal();
  const epoch = getLocalSnapshotEpoch();
  pendingSeeds.set(sessionId, {
    session: seed.session,
    message: seed.message,
    principal,
    epoch,
  });
}

export function readNewTopicRouteSeed(sessionId: string): NewTopicRouteSeed | null {
  const entry = pendingSeeds.get(sessionId);
  if (!entry) return null;
  if (
    entry.principal !== getLocalSnapshotPrincipal()
    || entry.epoch !== getLocalSnapshotEpoch()
  ) {
    pendingSeeds.delete(sessionId);
    return null;
  }
  return {
    session: entry.session,
    message: entry.message,
  };
}
