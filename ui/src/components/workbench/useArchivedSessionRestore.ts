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
  /** ``null`` = fall back to route hint; ``true``/``false`` = server answered a press,
   *  which always outranks a stale history-state hint. */
  projectArchived: boolean | null;
  /** ``true`` after the server refused a press with ``forbidden``/``not_chat``/``reserved_session``. */
  refused: boolean;
  /** ``true`` after the server answered ``404 not_found`` to a press. */
  notFound: boolean;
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
  /** Optional error callback for surfaces that do not mount ArchivedChatBar (e.g. an ended topic's ⋯ menu). */
  onError?: (message: string) => void;
}

/**
 * Owns the archived-chat Bring back action, scoped by ``sessionId`` so route
 * changes across reused ChatPage instances never inherit a prior session's
 * state. Handles ``archive_unfinished`` (temporary disabled button + copy, no
 * automatic retry loop), ``project_archived`` (explanatory copy with the button
 * kept beside it so a press after reopening the Project outranks the row hint),
 * and terminal refusals (``forbidden``/``not_chat``/``reserved_session``, ``not_found``).
 */
export function useArchivedSessionRestore({
  sessionId,
  session,
  isArchived,
  canChat,
  locationState,
  onRestored,
  onError,
}: UseArchivedSessionRestoreOptions) {
  const { t } = useTranslation();
  const api = useApi();
  const [state, setState] = useState<RestoreSessionState | null>(null);
  const inFlightRef = useRef<string | null>(null);
  const cooldownTimerRef = useRef<number | null>(null);
  const sessionIdRef = useRef(sessionId);
  const onRestoredRef = useRef(onRestored);
  const onErrorRef = useRef(onError);

  useEffect(() => {
    sessionIdRef.current = sessionId;
    onRestoredRef.current = onRestored;
    onErrorRef.current = onError;
  }, [sessionId, onRestored, onError]);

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
          if (prev && prev.sessionId !== targetSessionId && prev.busy) return prev;
          const same = prev?.sessionId === targetSessionId ? prev : null;
          return {
            sessionId: targetSessionId,
            busy: false,
            archiveUnfinished: false,
            unfinishedCleared: true,
            projectArchived: same?.projectArchived ?? null,
            refused: same?.refused ?? false,
            notFound: same?.notFound ?? false,
            error: same?.error ?? null,
          };
        });
      }, ARCHIVE_UNFINISHED_COOLDOWN_MS);
    },
    [clearCooldown],
  );

  const hint = readArchivedRouteHint(locationState, sessionId);
  const liveRestorable = Boolean(session && session.id === sessionId && session.restorable === true);
  const active = state && state.sessionId === sessionId ? state : null;
  const projectArchived =
    active && active.projectArchived !== null
      ? active.projectArchived
      : session?.project_archived === true || (!liveRestorable && hint?.code === 'project_archived');
  const archiveUnfinished =
    active?.archiveUnfinished === true ||
    (hint?.code === 'archive_unfinished' && active?.unfinishedCleared !== true);
  const refused = active?.refused === true;
  const notFound = active?.notFound === true;
  const hintBlocked =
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

  // Settle an in-progress archive when turn.end arrives — works both when the
  // grey state came from a 409 answer and when it came from the row hint (where
  // ``state`` is still null), replacing another chat's non-busy state so a
  // visit to chat B never leaves chat A stuck grey on Back.
  const markUnfinishedSettled = useCallback(
    (targetSessionId: string) => {
      clearCooldown();
      setState((prev) => {
        if (prev && prev.sessionId !== targetSessionId && prev.busy) return prev;
        const same = prev?.sessionId === targetSessionId ? prev : null;
        if (same && !same.archiveUnfinished && same.unfinishedCleared) return prev;
        return {
          sessionId: targetSessionId,
          busy: same?.busy ?? false,
          archiveUnfinished: false,
          unfinishedCleared: true,
          projectArchived: same?.projectArchived ?? null,
          refused: same?.refused ?? false,
          notFound: same?.notFound ?? false,
          error: same?.error ?? null,
        };
      });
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
    setState((prev) => ({
      sessionId: sid,
      busy: true,
      archiveUnfinished: false,
      unfinishedCleared: true,
      projectArchived: prev?.sessionId === sid ? prev.projectArchived : null,
      refused: false,
      notFound: false,
      error: null,
    }));
    try {
      const { session: restored } = await api.restoreSession(sid);
      // Always clear busy for ``sid`` even if the user switched away while the
      // request was in flight, so returning to ``sid`` never shows a stuck spinner.
      setState((prev) => (prev?.sessionId === sid ? null : prev));
      if (sid !== sessionIdRef.current) return;
      onRestoredRef.current(restored);
    } catch (err) {
      if (sid !== sessionIdRef.current) {
        setState((prev) => (prev?.sessionId === sid ? null : prev));
        return;
      }
      const code = (err as { code?: unknown } | null | undefined)?.code;
      const status = (err as { status?: unknown } | null | undefined)?.status;
      if (code === 'archive_unfinished') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: true,
          unfinishedCleared: false,
          projectArchived: false,
          refused: false,
          notFound: false,
          error: null,
        });
        scheduleUnfinishedCooldown(sid);
        onErrorRef.current?.(t('chat.archived.archiveUnfinished'));
      } else if (code === 'project_archived') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: true,
          projectArchived: true,
          refused: false,
          notFound: false,
          error: null,
        });
        const name = hint?.projectName?.trim() || null;
        onErrorRef.current?.(
          name ? t('chat.archived.projectArchived', { name }) : t('chat.archived.projectArchivedUnnamed'),
        );
      } else if (code === 'forbidden' || code === 'not_chat' || code === 'reserved_session') {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: true,
          projectArchived: false,
          refused: true,
          notFound: false,
          error: null,
        });
        onErrorRef.current?.(t('chat.archived.cannotRestore'));
      } else if (code === 'not_found' || status === 404) {
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: true,
          projectArchived: false,
          refused: false,
          notFound: true,
          error: null,
        });
        onErrorRef.current?.(t('chat.archived.notFound'));
      } else {
        const message = t('chat.archived.restoreFailed');
        setState({
          sessionId: sid,
          busy: false,
          archiveUnfinished: false,
          unfinishedCleared: true,
          projectArchived: false,
          refused: false,
          notFound: false,
          error: message,
        });
        onErrorRef.current?.(message);
      }
    } finally {
      if (inFlightRef.current === sid) inFlightRef.current = null;
    }
  }, [api, clearCooldown, hint?.projectName, scheduleUnfinishedCooldown, t]);

  return {
    canRestore: isArchived && isSessionRestorableShape(session) && canChat && !hintBlocked && !refused && !notFound,
    restoring: active?.busy ?? false,
    archiveUnfinished,
    projectArchived,
    projectName: hint?.projectName ?? null,
    refused,
    notFound,
    error: active?.error ?? null,
    restore,
    markUnfinishedSettled,
    clearForSession,
  };
}
