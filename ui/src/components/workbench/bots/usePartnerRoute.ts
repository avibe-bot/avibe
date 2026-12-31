import { useCallback, useEffect, useRef, useState } from 'react';

import { useApi, type SessionSpeed, type VibeAgentBrief, type WorkbenchSession, type WorkbenchSessionUpdate } from '../../../context/ApiContext';
import { MAIN_BOT_SESSION_ID, botSessionIdForHandle } from '../../../lib/bots';
import { useRouteSurfaceActive } from '../../../lib/routeSurfaceActivity';
import { useCoalescedWrite } from '../../../lib/useCoalescedWrite';
import type { AgentRoutePatch } from '../AgentRoutePicker';
import {
  bySessionWriteGroup,
  commitSessionRowWrite,
  createSessionRowRefreshGate,
  mergeSessionPatchWrites,
  recordSessionRowWrite,
  releaseSessionRowWrite,
  sessionPatchWriteStandsAlone,
  useChatSessionRow,
  type SessionPatchWrite,
  type SessionWriteGroup,
} from '../sessionRowRefresh';

/** What the composer's picker changes: the model and effort (the Agent is the partner's), or the speed. */
export type PartnerRouteChange = AgentRoutePatch | { speed: SessionSpeed };

type Write = SessionPatchWrite<WorkbenchSession>;

export interface PartnerRoute {
  /** The partner's conversation as last read (its route: model, effort, speed), with this
   *  document's unanswered writes on top; null until read. */
  session: WorkbenchSession | null;
  /** The partner's own Agent; null until read. */
  agent: VibeAgentBrief | null;
  /** A change is being saved. */
  saving: boolean;
  /** Apply a change at once and save it to the partner's conversation. */
  change: (patch: PartnerRouteChange) => void;
}

/**
 * The route a composer shows before there is a chat to show it for: that of the partner it writes to, on the
 * home and for a new topic. Read while the page is on screen, and again when it is uncovered, since Settings
 * or a chat with the partner may have moved it.
 *
 * A change goes through the same per-session writers the conversation's own picker uses
 * (`session-route`, `session-meta`, with its payload, merge and refusal rule): one request per
 * Session in flight, the clicks behind it folded into one, and whichever of the two surfaces is on
 * screen serving the burst. So a pick made here cannot race one made in the conversation, even
 * when the conversation opens before this one is answered.
 */
export function usePartnerRoute(sessionId: string | null): PartnerRoute {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const { session: held, installFromServer, applyLocal } = useChatSessionRow<WorkbenchSession>();
  const session = held?.id === sessionId ? held : null;
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  // Orders this surface's reads of the row against its own writes.
  const [gate] = useState(createSessionRowRefreshGate);

  const read = useCallback(async () => {
    if (!sessionId) return;
    const isCurrent = await gate.begin();
    const [row, list] = await Promise.all([
      // The main Bot's own read, which creates the Bot and its conversation on first use: on a
      // fresh instance the home can ask before anything else has.
      sessionId === MAIN_BOT_SESSION_ID
        ? api.getMainSession().then((main) => main?.session ?? null).catch(() => null)
        : api.getSession(sessionId, { cache: false, handleError: false }).catch(() => null),
      api.listVibeAgents({ includeDisabled: false, cache: false }).catch(() => null),
    ]);
    // A refusal is answered as a body too. It is no row, and the one shown stays.
    if (row?.id === sessionId) installFromServer((prev) => (isCurrent() ? row : prev));
    if (list) setAgents(list.agents);
  }, [api, gate, installFromServer, sessionId]);

  const scheduledReadRef = useRef(false);
  const scheduleRead = useCallback(() => {
    gate.invalidate();
    if (scheduledReadRef.current) return;
    scheduledReadRef.current = true;
    queueMicrotask(() => {
      scheduledReadRef.current = false;
      void read();
    });
  }, [gate, read]);

  const readable = sessionId !== null && surfaceActive;
  useEffect(() => {
    if (!readable) return;
    queueMicrotask(() => void read());
    return api.connectWorkbenchEvents?.({
      onConnected: scheduleRead,
      onBotsChanged: ({ handle, order_only }) => {
        if (!order_only && handle && botSessionIdForHandle(handle) === sessionId) scheduleRead();
      },
      onSessionActivity: (data) => { if (data.session_id === sessionId && data.event === 'updated') scheduleRead(); },
    });
  }, [api, readable, read, scheduleRead, sessionId]);

  const send = useCallback(async ({ changes, gate: writeGate, group }: Write, target: string) => {
    const finish = writeGate.beginMutation();
    try {
      await api.updateSession(target, changes as Partial<WorkbenchSessionUpdate>);
      commitSessionRowWrite<WorkbenchSession>(target, changes, group);
      return true;
    } catch {
      return false;
    } finally {
      finish();
    }
  }, [api]);
  // Once per burst: a committed one is read back; a refused one puts back what it replaced, then
  // reads, since only a read can show a field someone else moved.
  const settle = useCallback((target: string, committed: boolean, group: SessionWriteGroup) => {
    const base = releaseSessionRowWrite<WorkbenchSession>(target, group);
    if (target !== sessionId) return;
    if (committed) return read();
    if (base) {
      gate.invalidate();
      applyLocal((prev) => (prev && prev.id === target ? { ...prev, ...base } : prev));
    }
    void read();
  }, [applyLocal, gate, read, sessionId]);
  const routeWriter = useCoalescedWrite<Write>('session-route', send, {
    merge: mergeSessionPatchWrites<WorkbenchSession>,
    standsAlone: sessionPatchWriteStandsAlone<WorkbenchSession>,
    onSettled: useCallback((target: string, committed: boolean) => settle(target, committed, 'route'), [settle]),
  });
  const metaWriter = useCoalescedWrite<Write>('session-meta', send, {
    merge: mergeSessionPatchWrites<WorkbenchSession>,
    standsAlone: sessionPatchWriteStandsAlone<WorkbenchSession>,
    onSettled: useCallback((target: string, committed: boolean) => settle(target, committed, 'meta'), [settle]),
  });

  const change = useCallback((patch: PartnerRouteChange) => {
    if (!session) return;
    const changes = patch as Partial<WorkbenchSession>;
    // A row read already in flight must not re-install the route this pick replaces.
    gate.invalidate();
    applyLocal((prev) => (prev && prev.id === session.id ? { ...prev, ...changes } : prev));
    for (const [group, groupChanges] of bySessionWriteGroup(changes)) {
      const writer = group === 'route' ? routeWriter : metaWriter;
      const opened = writer.write(session.id, { changes: groupChanges, gate, group });
      recordSessionRowWrite(session, groupChanges, opened, group);
    }
    if ('speed' in patch) {
      // The latest choice is where the next new Session starts, as in the conversation's picker.
      void api.setFastModeDefault(patch.speed === 'fast').catch(() => undefined);
    }
  }, [api, applyLocal, gate, metaWriter, routeWriter, session]);

  const agent = session?.agent_name ? agents.find((each) => each.name === session.agent_name) ?? null : null;
  const saving = sessionId !== null && (routeWriter.isSaving(sessionId) || metaWriter.isSaving(sessionId));
  return { session, agent, saving, change };
}
