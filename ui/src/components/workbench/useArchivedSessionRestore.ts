import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi, type WorkbenchSession } from '../../context/ApiContext';
import { isSessionRestorableShape } from './sessionArchived';

const ARCHIVE_UNFINISHED_COOLDOWN_MS = 3_000;

type ArchivedRouteHint = {
  projectName: string | null;
  restorable: boolean | null;
  code: string | null;
};

type RestoreSessionState = {
  sessionId: string;
  busy: boolean;
  archiveUnfinished: boolean;
  unfinishedCleared: boolean;
  projectArchived: boolean;
  forbidden: boolean;
  error: string | null;
};

function readArchivedRouteHint(locationState: unknown, sessionId: string | undefined): ArchivedRouteHint | null {
  if (!sessionId || !locationState || typeof locationState !== 'object') return null;
  const raw = (locationState as { archivedChat?: unknown }).archivedChat;
  if (!raw || typeof raw !== 'object') return null;
  const row = raw as { id?: unknown; project_name?: unknown; restorable?: unknown; code?: unknown };
  if (row.id !== sessionId) return null;
  return {
    projectName: typeof row.project_name === 'string' ? row.project_name : null,
    restorable: typeof row.restorable === 'boolean' ? row.restorable : null,
    code: typeof row.code === 'string' ? row.code : null,
  };
}

export interface UseArchivedSessionRestoreOptions {
  sessionId: string | undefined;
  session: WorkbenchSession | null;
  isArchived: boolean;
  canChat: boolean;
  locationState: unknown;
  onRestored: (restored: WorkbenchSession) => void;
}

/**
 * Owns the archived-chat Bring back action, scoped by ``sessionId`` so route
 * changes across reused ChatPage instances never inherit a prior session's
 * state. Handles ``archive_unfinished`` (temporary disabled button, no
 * automatic retry loop) and ``project_archived`` (explanatory copy).
 */
export function useArchivedSessionRestore({
  sessionId,
  session,
  isArchived,
  canChat,
  locationState,
  onRestored,
}: UseArchivedSessionRestoreOptions) {
  const { t } = useTranslation();
  const api = useApi();
  const [state, setState] = useState<RestoreSessionState | null>(null);
  const inFlightRef = useRef<string | null>(null);
  const cooldownTimerRef = useRef<number | null>(null);
  const sessionIdRef = useRef(sessionId);
  const onRestoredRef = useRef(onRestored);

  useEffect(() => {
    sessionIdRef.current = sessionId;
    onRestoredRef.current = onRestored;
  }, [sessionId, onRestored]);

  const clearCooldown = useCallback(() => {
    if (cooldownTimerRef.current !== null) {
      window.clearTimeout(cooldownTimerRef.current);
      cooldownTimerRef.current = null;
    }
  }, []);

  const scheduleUnfinishedCooldown = useCallback(
    (targetSessionId: string) => {
      clearCooldown();
      cooldownTimerRef.current = window.setTimeout(() => {
        cooldownTimerRef.current = null;
        setState((prev) => {
          if (prev && prev.sessionId !== targetSessionId) return prev;
          return {
            sessionId: targetSessionId,
            busy: false,
            archiveUnfinished: false,
            unfinishedCleared: true,
            projectArchived: prev?.projectArchived ?? false,
            forbidden: prev?.forbidden ?? false,
            error: prev?.error ?? null,
          };
        });
      }, ARCHIVE_UNFINISHED_COOLDOWN_MS);
    },
    [clearCooldown],
  );

  const hint = readArchivedRouteHint(locationState, sessionId);
  const active = state && state.sessionId === sessionId ? state : null;
  const projectArchived = active?.projectArchived === true || hint?.code === 'project_archived';
  const archiveUnfinished =
    active?.archiveUnfinished === true ||
    (hint?.code === 'archive_unfinished' && active?.unfinishedCleared !== true);
  const forbidden =
    active?.forbidden === true ||
    hint?.code === 'forbidden' ||
    hint?.code === 'not_chat' ||
    hint?.code === 'reserved_session' ||
    (hint?.restorable === false &&
      hint.code !== 'archive_unfinished' &&
      hint.code !== 'project_archived');

  useEffect(() => {
    if (!sessionId || !archiveUnfinished) return;
    scheduleUnfinishedCooldown(sessionId);
    return clearCooldown;
  }, [sessionId, archiveUnfinished, scheduleUnfinishedCooldown, clearCooldown]);

  useEffect(() => clearCooldown, [clearCooldown]);

  const markUnfinishedSettled = useCallback(
    (targetSessionId: string) => {
      clearCooldown();
      setState((prev) =>
        prev && prev.sessionId === targetSessionId && prev.archiveUnfinished
          ? { ...prev, archiveUnfinished: false, unfinishedCleared: true }
          : prev,
      );
    },
    [clearCooldown],
  );

  const clearForSession = useCallback(
    (targetSessionId: string) => {
      clearCooldown();
      setState((prev) => (prev?.sessionId === targetSessionId ? null : prev));
    },
    [clearCooldown],
  );

  const restore = useCallback(async () => {
    const sid = sessionIdRef.current;
    if (!sid || inFlightRef.current === sid) return;
    inFlightRef.current = sid;
    clearCooldown();
    setState({
      sessionId: sid,
      busy: true,
      archiveUnfinished: false,
      unfinishedCleared: false,
      projectArchived: false,
      forbidden: false,
      error: null,
    });
    try {
      const { session: restored } = await api.restoreSession(sid);
      if (sid !== sessionIdRef.current) return;
      setState(null);
      onRestoredRef.current(restored);
    } catch (err) {
      if (sid !== sessionIdRef.current) return;
      const code = (err as { code?: unknown } | null | undefined)?.code;
      if (code === 'archive_unfinished') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: true,
          unfinishedCleared: false,
          projectArchived: false,
          forbidden: false,
          error: null,
        });
        scheduleUnfinishedCooldown(sid);
      } else if (code === 'project_archived') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: false,
          projectArchived: true,
          forbidden: false,
          error: null,
        });
      } else if (code === 'forbidden' || code === 'not_chat' || code === 'reserved_session') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: false,
          projectArchived: false,
          forbidden: true,
          error: null,
        });
      } else {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: false,
          projectArchived: false,
          forbidden: false,
          error: t('chat.archived.restoreFailed'),
        });
      }
    } finally {
      if (inFlightRef.current === sid) inFlightRef.current = null;
    }
  }, [api, clearCooldown, scheduleUnfinishedCooldown, t]);

  return {
    canRestore: isArchived && isSessionRestorableShape(session) && canChat && !forbidden,
    restoring: active?.busy ?? false,
    archiveUnfinished,
    projectArchived,
    projectName: hint?.projectName ?? null,
    error: active?.error ?? null,
    restore,
    markUnfinishedSettled,
    clearForSession,
  };
}
