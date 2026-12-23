// Owner-only hook for Settings › Experimental › Letters between Bots (C5-2,
// contract-own-state.md draft 5, ui/design mail/own-state/* @ 4099ee9512).
import { useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { ApiContext } from '@/context/apiContextInstance';
import type { AvaultAuthorizationStatus } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { CONNECTION_PATH, CONNECTION_REBIND_HASH, DEVICES_PATH } from '@/components/devices/paths';
import { onPageReactivated, useDocumentVisible } from '@/lib/pageActivity';
import { useLatestRef } from '@/lib/useLatestRef';
import {
  isLoopbackPageHost,
  MailOwnStateApiError,
  MailOwnStateLostAnswerError,
  mailOwnStateApi,
  type MailOwnState,
  type MailOwnStateLine,
} from './mailOwnStateApi';

const WORKING_POLL_MS = 3000;
const AVAULT_POLL_MS = 1500;
const INITIAL_RETRY_DELAY_MS = 250;
const LOAD_FAILED_POLL_MS = 5000;
const NEW_KEY_CONFIRM_MIN_OPEN_MS = 800;

export type NewKeyLine = 'key_gone' | 'letters_left';

export interface ConfirmSnapshot {
  line: NewKeyLine;
  seen: string;
  openedAt: number;
}

type LoadPhase = 'loading' | 'ready' | 'forbidden' | 'failed';

type FeedbackNotice =
  | { kind: 'load_failed' }
  | { kind: 'save_failed'; wanted: boolean }
  | { kind: 'save_no_response'; wanted: boolean }
  | { kind: 'unchanged' }
  | { kind: 'new_key_conflict' }
  | { kind: 'new_key_later' }
  | { kind: 'new_key_failed' }
  | { kind: 'new_key_no_response' }
  | { kind: 'allow_stale_login_session' }
  | { kind: 'allow_failed'; reason: string | null; detail: string | null };

export interface MailExperimentFeedback {
  kind: FeedbackNotice['kind'];
  text: string;
  detail: string | null;
}

export interface MailOwnStateController {
  visible: boolean;
  state: MailOwnState | null;
  toggling: boolean;
  atTheMac: boolean;
  allowRunning: boolean;
  allowBusy: boolean;
  newKeyBusy: boolean;
  activeConfirm: ConfirmSnapshot | null;
  /** Preserves the question's line while the ConfirmDialog plays its close transition. */
  confirmDialogLine: NewKeyLine;
  feedback: MailExperimentFeedback | null;
  onToggle: () => void;
  onPair: () => void;
  onPairAgain: () => void;
  onAllow: () => void;
  onOpenNewKeyConfirm: () => void;
  onCloseConfirm: () => void;
  onConfirmNewKey: () => Promise<void>;
}

export function isNewKeyLine(line: MailOwnStateLine | null): line is NewKeyLine {
  return line === 'key_gone' || line === 'letters_left';
}

function isForbiddenError(err: unknown): boolean {
  // Only our own answer says he is not the owner. A 403 of an edge, or a refused CSRF token, does not.
  return err instanceof MailOwnStateApiError && err.status === 403 && err.code === 'instance_access_forbidden';
}

function avaultFailureKey(reason: string | null) {
  switch (reason) {
    case 'not_completed':
      return 'vaults.avaultAuthorization.failed.not_completed';
    case 'no_gui_session':
      return 'vaults.avaultAuthorization.failed.no_gui_session';
    case 'timed_out':
      return 'vaults.avaultAuthorization.failed.timed_out';
    case 'avault_missing':
      return 'vaults.avaultAuthorization.failed.avault_missing';
    case 'avault_upgrade_required':
      return 'vaults.avaultAuthorization.failed.avault_upgrade_required';
    default:
      return 'vaults.avaultAuthorization.failed.failed';
  }
}

export function useMailOwnState(owner: boolean): MailOwnStateController {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const api = useContext(ApiContext);
  const { remote } = useInstanceAuthorization();
  const documentVisible = useDocumentVisible();

  const [loadPhase, setLoadPhase] = useState<LoadPhase>('loading');
  const [state, setState] = useState<MailOwnState | null>(null);
  const [toggling, setToggling] = useState(false);
  const [confirmSnapshot, setConfirmSnapshot] = useState<ConfirmSnapshot | null>(null);
  const [confirmDialogLine, setConfirmDialogLine] = useState<NewKeyLine>('key_gone');
  const [newKeySubmitting, setNewKeySubmitting] = useState(false);
  const [allowSubmitting, setAllowSubmitting] = useState(false);
  const [avaultStatus, setAvaultStatus] = useState<AvaultAuthorizationStatus | null>(null);
  const [feedback, setFeedback] = useState<FeedbackNotice | null>(null);

  const liveRef = useRef(true);
  const readSeqRef = useRef(0);
  const mutationChainRef = useRef<Promise<void>>(Promise.resolve());
  const pendingMutationsRef = useRef(0);
  const newKeySubmittingRef = useRef(false);
  const allowSubmittingRef = useRef(false);
  const allowRequestedRef = useRef(false);
  const stateRef = useLatestRef(state);

  const atTheMac = !remote && isLoopbackPageHost();
  const visible = owner && (loadPhase === 'ready' || loadPhase === 'failed');
  const activeReady = owner && loadPhase === 'ready';

  const markForbidden = useCallback(() => {
    setLoadPhase('forbidden');
    setState(null);
    setConfirmSnapshot(null);
    setAvaultStatus(null);
    setFeedback(null);
    allowRequestedRef.current = false;
  }, []);

  const applyState = useCallback((next: MailOwnState) => {
    setLoadPhase('ready');
    setState(next);
    // Invariant 2: if the line or `seen` changes (or mail turns off / starts working) while
    // the new-key question is open, close it immediately without sending anything.
    setConfirmSnapshot((current) => {
      if (!current) return null;
      if (!next.enabled || next.line !== current.line || next.seen !== current.seen || next.working) {
        return null;
      }
      return current;
    });
    if (next.line !== 'allow') {
      allowRequestedRef.current = false;
      setAvaultStatus(null);
    }
    setFeedback((prev) => {
      // What he asked for did not happen: say so until he acts or a read shows it did happen.
      if (prev?.kind === 'save_failed' || prev?.kind === 'save_no_response') {
        return next.enabled === prev.wanted ? null : prev;
      }
      if (!next.enabled) return null;
      if (next.result === 'unchanged') {
        return { kind: 'unchanged' };
      }
      // Retain one-shot `unchanged` until the owner acts, turns mail off, or leaves the page,
      // even if an immediate follow-up `mail.state.updated` GET returns `result: null`.
      if (prev?.kind === 'unchanged') {
        return prev;
      }
      if (next.line === null) {
        // Solved: clear stale line/action feedback so the quiet row returns cleanly.
        return null;
      }
      if (prev?.kind === 'new_key_no_response' && next.working) {
        // Re-read confirmed the click landed and the exchange is working on it.
        return null;
      }
      if ((prev?.kind === 'allow_failed' || prev?.kind === 'allow_stale_login_session') && next.line !== 'allow') {
        return null;
      }
      if (prev?.kind === 'load_failed') {
        return null;
      }
      return prev;
    });
  }, []);

  const observeStaleResult = useCallback((next: MailOwnState) => {
    // `result: "unchanged"` is one-shot from the server: never drop it merely because a newer
    // read started while this response was in flight.
    if (next.enabled && next.result === 'unchanged') {
      setFeedback((prev) => (prev?.kind === 'save_failed' || prev?.kind === 'save_no_response' ? prev : { kind: 'unchanged' }));
    }
  }, []);

  const refresh = useCallback((signal?: AbortSignal): void => {
    const seq = ++readSeqRef.current;
    mailOwnStateApi.get(signal).then(
      (next) => {
        if (!liveRef.current || signal?.aborted) return;
        if (seq !== readSeqRef.current) {
          observeStaleResult(next);
          return;
        }
        applyState(next);
      },
      (err: unknown) => {
        if (!liveRef.current || signal?.aborted || seq !== readSeqRef.current) return;
        if (isForbiddenError(err)) {
          markForbidden();
          return;
        }
        if (stateRef.current === null) {
          setLoadPhase('failed');
          setFeedback({ kind: 'load_failed' });
        }
      },
    );
  }, [applyState, markForbidden, observeStaleResult, stateRef]);

  // Initial probe for `is_instance_owner` viewers:
  // - Valid fields -> show the row (`ready`).
  // - HTTP 403 `instance_access_forbidden` -> not the owner -> stay hidden, no message, no further calls.
  // - Any other failure -> retry once automatically; if that also fails, show the row without
  //   a switch plus `load_failed`, and keep re-reading every 5s while the page is visible.
  useEffect(() => {
    if (!owner) return;
    liveRef.current = true;
    const controller = new AbortController();
    let retryTimer: number | null = null;

    const runInitialProbe = (canRetry: boolean) => {
      const seq = ++readSeqRef.current;
      mailOwnStateApi.get(controller.signal).then(
        (next) => {
          if (!liveRef.current || controller.signal.aborted) return;
          if (seq !== readSeqRef.current) {
            observeStaleResult(next);
            return;
          }
          applyState(next);
        },
        (err: unknown) => {
          if (!liveRef.current || controller.signal.aborted || seq !== readSeqRef.current) return;
          if (isForbiddenError(err)) {
            markForbidden();
            return;
          }
          if (canRetry) {
            retryTimer = window.setTimeout(() => {
              retryTimer = null;
              runInitialProbe(false);
            }, INITIAL_RETRY_DELAY_MS);
            return;
          }
          setLoadPhase('failed');
          setFeedback({ kind: 'load_failed' });
        },
      );
    };

    runInitialProbe(true);
    return () => {
      liveRef.current = false;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      controller.abort();
    };
  }, [applyState, markForbidden, observeStaleResult, owner]);

  // Listen from the start (P3-2) while not forbidden so an event arriving during the initial
  // read is never missed; unsubscribes immediately if the server answers `instance_access_forbidden`.
  const listening = owner && loadPhase !== 'forbidden';
  useEffect(() => {
    if (!listening) return;
    const stopReactivated = onPageReactivated(() => {
      refresh();
    });
    const unsubscribe = api?.connectWorkbenchEvents
      ? api.connectWorkbenchEvents({
          onMailStateUpdated: () => {
            refresh();
          },
          onConnected: () => {
            refresh();
          },
        })
      : undefined;
    return () => {
      stopReactivated();
      unsubscribe?.();
    };
  }, [api, listening, refresh]);

  // When the initial load failed (unknown state, no switch shown), poll every 5s while visible.
  const pollingUnknown = owner && loadPhase === 'failed' && documentVisible;
  useEffect(() => {
    if (!pollingUnknown) return;
    const timer = window.setInterval(() => {
      refresh();
    }, LOAD_FAILED_POLL_MS);
    return () => window.clearInterval(timer);
  }, [pollingUnknown, refresh]);

  // While a new-key operation is working, poll gently alongside SSE so completion or
  // `result: "unchanged"` always lands promptly even across stream reconnects.
  const isWorking = activeReady && state?.enabled === true && state.working === true;
  useEffect(() => {
    if (!isWorking) return;
    const timer = window.setInterval(() => {
      refresh();
    }, WORKING_POLL_MS);
    return () => window.clearInterval(timer);
  }, [isWorking, refresh]);

  // Sync avault authorization state when the line is `allow` (and poll while running).
  const applyAvaultStatus = useCallback((next: AvaultAuthorizationStatus, fromClick: boolean) => {
    setAvaultStatus(next);
    const attempt = next.attempt ?? null;
    if (next.login_session_state === 'stale_login_session') {
      allowRequestedRef.current = false;
      setFeedback({ kind: 'allow_stale_login_session' });
      return;
    }
    if (attempt?.state === 'running') {
      if (fromClick) allowRequestedRef.current = true;
      setFeedback((prev) =>
        prev?.kind === 'allow_failed' || prev?.kind === 'allow_stale_login_session' ? null : prev,
      );
      return;
    }
    if (attempt?.state === 'succeeded') {
      const wasRequested = allowRequestedRef.current || fromClick;
      allowRequestedRef.current = false;
      if (wasRequested) {
        setFeedback((prev) =>
          prev?.kind === 'allow_failed' || prev?.kind === 'allow_stale_login_session' ? null : prev,
        );
        refresh();
      }
      return;
    }
    if (attempt?.state === 'failed' && (allowRequestedRef.current || fromClick)) {
      allowRequestedRef.current = false;
      setFeedback({
        kind: 'allow_failed',
        reason: attempt.reason ?? 'failed',
        detail: attempt.detail ?? null,
      });
    }
  }, [refresh]);

  const showingAllowLine = activeReady && state?.enabled === true && state.line === 'allow';
  useEffect(() => {
    if (!showingAllowLine) return;
    const controller = new AbortController();
    mailOwnStateApi.getAvaultAuthorization(controller.signal).then(
      (next) => {
        if (!liveRef.current || controller.signal.aborted) return;
        applyAvaultStatus(next, false);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, [applyAvaultStatus, showingAllowLine]);

  const allowRunning = showingAllowLine && avaultStatus?.attempt?.state === 'running';
  useEffect(() => {
    if (!allowRunning) return;
    const timer = window.setInterval(() => {
      mailOwnStateApi.getAvaultAuthorization().then(
        (next) => {
          if (liveRef.current) applyAvaultStatus(next, false);
        },
        () => undefined,
      );
    }, AVAULT_POLL_MS);
    return () => window.clearInterval(timer);
  }, [allowRunning, applyAvaultStatus]);

  const onToggle = useCallback(() => {
    const current = stateRef.current;
    if (!current || !activeReady) return;
    const nextEnabled = !current.enabled;
    // Switching off does not ask: immediate offline PUT.
    pendingMutationsRef.current += 1;
    setToggling(true);
    setFeedback(null);
    const task = mutationChainRef.current.then(async () => {
      readSeqRef.current += 1;
      try {
        const next = await mailOwnStateApi.setEnabled(nextEnabled);
        if (!liveRef.current) return;
        // Advance the read sequence on commit so any GET that started concurrently with
        // this PUT cannot overwrite the canonical PUT response.
        readSeqRef.current += 1;
        applyState(next);
      } catch (err: unknown) {
        if (!liveRef.current) return;
        if (isForbiddenError(err)) {
          markForbidden();
          return;
        }
        const receivedInstanceError =
          err instanceof MailOwnStateApiError && !(err instanceof MailOwnStateLostAnswerError) && err.status > 0;
        if (receivedInstanceError) {
          setFeedback({ kind: 'save_failed', wanted: nextEnabled });
        } else {
          setFeedback({ kind: 'save_no_response', wanted: nextEnabled });
          refresh();
        }
      } finally {
        pendingMutationsRef.current -= 1;
        if (liveRef.current && pendingMutationsRef.current === 0) {
          setToggling(false);
        }
      }
    });
    mutationChainRef.current = task.then(() => undefined, () => undefined);
  }, [activeReady, applyState, markForbidden, refresh, stateRef]);

  const onPair = useCallback(() => {
    navigate(DEVICES_PATH);
  }, [navigate]);

  const onPairAgain = useCallback(() => {
    navigate(`${CONNECTION_PATH}${CONNECTION_REBIND_HASH}`);
  }, [navigate]);

  const onAllow = useCallback(() => {
    if (allowSubmittingRef.current || allowRunning) return;
    allowSubmittingRef.current = true;
    allowRequestedRef.current = true;
    setAllowSubmitting(true);
    setFeedback(null);
    void mailOwnStateApi.authorizeAvault().then(
      (next) => {
        if (!liveRef.current) return;
        applyAvaultStatus(next, true);
      },
      () => {
        if (!liveRef.current) return;
        allowRequestedRef.current = false;
        setFeedback({ kind: 'allow_failed', reason: 'failed', detail: null });
      },
    ).finally(() => {
      allowSubmittingRef.current = false;
      if (liveRef.current) setAllowSubmitting(false);
    });
  }, [allowRunning, applyAvaultStatus]);

  const onOpenNewKeyConfirm = useCallback(() => {
    const current = stateRef.current;
    if (!current || !current.enabled || current.working || newKeySubmittingRef.current) return;
    if (!isNewKeyLine(current.line) || !current.seen) return;
    setFeedback(null);
    setConfirmDialogLine(current.line);
    setConfirmSnapshot({ line: current.line, seen: current.seen, openedAt: performance.now() });
  }, [stateRef]);

  const onCloseConfirm = useCallback(() => {
    setConfirmSnapshot(null);
  }, []);

  const onConfirmNewKey = useCallback(async () => {
    if (newKeySubmittingRef.current) return;
    const snapshot = confirmSnapshot;
    const current = stateRef.current;
    if (
      !snapshot
      || !current
      || !current.enabled
      || current.working
      || current.line !== snapshot.line
      || current.seen !== snapshot.seen
    ) {
      setConfirmSnapshot(null);
      return;
    }
    // Quiet anti-double-tap guard: ignore confirmation within 800ms of opening (mouse, touch, or key)
    // while keeping the question open so two rapid taps cannot confirm unread.
    if (performance.now() - snapshot.openedAt < NEW_KEY_CONFIRM_MIN_OPEN_MS) {
      return;
    }
    newKeySubmittingRef.current = true;
    setConfirmSnapshot(null);
    setNewKeySubmitting(true);
    setFeedback(null);
    try {
      const outcome = await mailOwnStateApi.requestNewKey(snapshot.seen);
      if (!liveRef.current) return;
      if (outcome.kind === 'accepted') {
        setState((prev) => (prev ? { ...prev, working: true } : prev));
        refresh();
      } else if (outcome.kind === 'conflict') {
        setFeedback({ kind: 'new_key_conflict' });
        refresh();
      } else {
        setFeedback({ kind: 'new_key_later' });
      }
    } catch (err: unknown) {
      if (!liveRef.current) return;
      if (isForbiddenError(err)) {
        markForbidden();
        return;
      }
      // An instance HTTP error response proves the new key was not started; a lost connection,
      // gateway error (502-504/520-530 without instance error), or unreadable body may still
      // have delivered the click, so say Avibe didn't answer and re-read.
      const receivedInstanceError =
        err instanceof MailOwnStateApiError && !(err instanceof MailOwnStateLostAnswerError) && err.status > 0;
      if (receivedInstanceError) {
        setFeedback({ kind: 'new_key_failed' });
      } else {
        setFeedback({ kind: 'new_key_no_response' });
        refresh();
      }
    } finally {
      newKeySubmittingRef.current = false;
      if (liveRef.current) setNewKeySubmitting(false);
    }
  }, [confirmSnapshot, markForbidden, refresh, stateRef]);

  // Derived check ensures zero render frame with a stale dialog if line/seen changed.
  const activeConfirm: ConfirmSnapshot | null =
    activeReady
    && confirmSnapshot
    && state?.enabled === true
    && state.line === confirmSnapshot.line
    && state.seen === confirmSnapshot.seen
    && !state.working
      ? confirmSnapshot
      : null;

  let resolvedFeedback: MailExperimentFeedback | null = null;
  if (visible && feedback) {
    switch (feedback.kind) {
      case 'load_failed':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.loadFailed'), detail: null };
        break;
      case 'save_failed':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.saveFailed'), detail: null };
        break;
      case 'save_no_response':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.noResponse'), detail: null };
        break;
      case 'unchanged':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.unchanged'), detail: null };
        break;
      case 'new_key_conflict':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.newKeyConflict'), detail: null };
        break;
      case 'new_key_later':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.later'), detail: null };
        break;
      case 'new_key_failed':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.newKeyFailed'), detail: null };
        break;
      case 'new_key_no_response':
        resolvedFeedback = { kind: feedback.kind, text: t('settings.experimental.mail.errors.noResponse'), detail: null };
        break;
      case 'allow_stale_login_session':
        resolvedFeedback = { kind: feedback.kind, text: t('errors.stale_login_session'), detail: null };
        break;
      case 'allow_failed':
        resolvedFeedback = { kind: feedback.kind, text: t(avaultFailureKey(feedback.reason)), detail: feedback.detail };
        break;
    }
  }

  return {
    visible,
    state,
    toggling,
    atTheMac,
    allowRunning,
    allowBusy: allowSubmitting || allowRunning,
    newKeyBusy: newKeySubmitting || state?.working === true,
    activeConfirm,
    confirmDialogLine,
    feedback: resolvedFeedback,
    onToggle,
    onPair,
    onPairAgain,
    onAllow,
    onOpenNewKeyConfirm,
    onCloseConfirm,
    onConfirmNewKey,
  };
}
