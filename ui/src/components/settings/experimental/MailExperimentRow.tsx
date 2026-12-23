// Settings › Experimental › Letters between Bots (ui/design: mail/own-state/*,
// kit/mail-own-state.tsx @ 4099ee9512, contract-own-state.md draft 3).
// Owner-only switch; when on and this Avibe itself cannot exchange letters with other
// Avibes, one quiet line stands under the row with the one thing to do. Switching off
// is immediate and never asks; making a new key asks once with a destructive dialog
// pinned to the `seen` that was on screen when the question opened. Failures (including
// `result: "unchanged"`) render under the list via `MailExperimentAlert`, matching how
// this page reports that a switch could not be saved.
import React, { useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Loader2, Mail } from 'lucide-react';

import { ApiContext } from '@/context/apiContextInstance';
import type { AvaultAuthorizationStatus } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { CONNECTION_PATH, CONNECTION_REBIND_HASH, DEVICES_PATH } from '@/components/devices/paths';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { onPageReactivated } from '@/lib/pageActivity';
import { useLatestRef } from '@/lib/useLatestRef';
import { ToggleSwitch } from '../SettingsPrimitives';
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

type NewKeyLine = 'key_gone' | 'letters_left';

interface ConfirmSnapshot {
  line: NewKeyLine;
  seen: string;
}

type FeedbackNotice =
  | { kind: 'load_failed' }
  | { kind: 'save_failed' }
  | { kind: 'save_no_response' }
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
  owner: boolean;
  state: MailOwnState | null;
  toggling: boolean;
  atTheMac: boolean;
  allowRunning: boolean;
  allowBusy: boolean;
  newKeyBusy: boolean;
  activeConfirm: ConfirmSnapshot | null;
  feedback: MailExperimentFeedback | null;
  onToggle: () => void;
  onPair: () => void;
  onPairAgain: () => void;
  onAllow: () => void;
  onOpenNewKeyConfirm: () => void;
  onCloseConfirm: () => void;
  onConfirmNewKey: () => Promise<void>;
}

function isNewKeyLine(line: MailOwnStateLine | null): line is NewKeyLine {
  return line === 'key_gone' || line === 'letters_left';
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

function lineTextKey(line: MailOwnStateLine, allowRunning: boolean) {
  switch (line) {
    case 'pair':
      return 'settings.experimental.mail.line.pair';
    case 'pair_again':
      return 'settings.experimental.mail.line.pairAgain';
    case 'not_offered':
      return 'settings.experimental.mail.line.notOffered';
    case 'allow':
      return allowRunning
        ? 'settings.experimental.mail.line.allowAsked'
        : 'settings.experimental.mail.line.allow';
    case 'unreadable':
      return 'settings.experimental.mail.line.unreadable';
    case 'key_gone':
      return 'settings.experimental.mail.line.keyGone';
    case 'letters_left':
      return 'settings.experimental.mail.line.lettersLeft';
  }
}

export function useMailOwnState(owner: boolean): MailOwnStateController {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const api = useContext(ApiContext);
  const { remote } = useInstanceAuthorization();

  const [state, setState] = useState<MailOwnState | null>(null);
  const [toggling, setToggling] = useState(false);
  const [confirmSnapshot, setConfirmSnapshot] = useState<ConfirmSnapshot | null>(null);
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

  const applyState = useCallback((next: MailOwnState) => {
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
      if (!next.enabled) {
        return prev?.kind === 'save_failed' || prev?.kind === 'save_no_response' ? prev : null;
      }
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

  const refresh = useCallback(async (signal?: AbortSignal): Promise<void> => {
    const seq = ++readSeqRef.current;
    try {
      const next = await mailOwnStateApi.get(signal);
      if (!liveRef.current || signal?.aborted || seq !== readSeqRef.current) return;
      applyState(next);
    } catch {
      if (!liveRef.current || signal?.aborted || seq !== readSeqRef.current) return;
      if (stateRef.current === null) {
        setFeedback({ kind: 'load_failed' });
      }
    }
  }, [applyState, stateRef]);

  // Initial load + page reactivation refresh (owner only).
  useEffect(() => {
    if (!owner) return;
    liveRef.current = true;
    const controller = new AbortController();
    void refresh(controller.signal);
    const stopReactivated = onPageReactivated(() => {
      void refresh();
    });
    return () => {
      liveRef.current = false;
      controller.abort();
      stopReactivated();
    };
  }, [owner, refresh]);

  // Live SSE updates (`mail.state.updated`, no content) when ApiProvider is mounted.
  useEffect(() => {
    if (!owner || !api?.connectWorkbenchEvents) return;
    return api.connectWorkbenchEvents({
      onMailStateUpdated: () => {
        void refresh();
      },
    });
  }, [api, owner, refresh]);

  // While a new-key operation is working, poll gently alongside SSE so completion or
  // `result: "unchanged"` always lands promptly even across stream reconnects.
  const isWorking = owner && state?.enabled === true && state.working === true;
  useEffect(() => {
    if (!isWorking) return;
    const timer = window.setInterval(() => {
      void refresh();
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
        void refresh();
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

  const showingAllowLine = owner && state?.enabled === true && state.line === 'allow';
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
    if (!current || !owner) return;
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
        if (liveRef.current) {
          const receivedInstanceError =
            err instanceof MailOwnStateApiError && !(err instanceof MailOwnStateLostAnswerError) && err.status > 0;
          if (receivedInstanceError) {
            setFeedback({ kind: 'save_failed' });
          } else {
            setFeedback({ kind: 'save_no_response' });
            void refresh();
          }
        }
      } finally {
        pendingMutationsRef.current -= 1;
        if (liveRef.current && pendingMutationsRef.current === 0) {
          setToggling(false);
        }
      }
    });
    mutationChainRef.current = task.then(() => undefined, () => undefined);
  }, [applyState, owner, stateRef]);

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
    setConfirmSnapshot({ line: current.line, seen: current.seen });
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
    newKeySubmittingRef.current = true;
    setConfirmSnapshot(null);
    setNewKeySubmitting(true);
    setFeedback(null);
    try {
      const outcome = await mailOwnStateApi.requestNewKey(snapshot.seen);
      if (!liveRef.current) return;
      if (outcome.kind === 'accepted') {
        setState((prev) => (prev ? { ...prev, working: true } : prev));
        void refresh();
      } else if (outcome.kind === 'conflict') {
        setFeedback({ kind: 'new_key_conflict' });
        void refresh();
      } else {
        setFeedback({ kind: 'new_key_later' });
      }
    } catch (err: unknown) {
      if (liveRef.current) {
        // An instance HTTP error response proves the new key was not started; a lost connection,
        // gateway error (502-504/520-530 without instance error), or unreadable body may still
        // have delivered the click, so say Avibe didn't answer and re-read.
        const receivedInstanceError =
          err instanceof MailOwnStateApiError && !(err instanceof MailOwnStateLostAnswerError) && err.status > 0;
        if (receivedInstanceError) {
          setFeedback({ kind: 'new_key_failed' });
        } else {
          setFeedback({ kind: 'new_key_no_response' });
          void refresh();
        }
      }
    } finally {
      newKeySubmittingRef.current = false;
      if (liveRef.current) setNewKeySubmitting(false);
    }
  }, [confirmSnapshot, refresh, stateRef]);

  // Derived check ensures zero render frame with a stale dialog if line/seen changed.
  const activeConfirm: ConfirmSnapshot | null =
    owner
    && confirmSnapshot
    && state?.enabled === true
    && state.line === confirmSnapshot.line
    && state.seen === confirmSnapshot.seen
    && !state.working
      ? confirmSnapshot
      : null;

  let resolvedFeedback: MailExperimentFeedback | null = null;
  if (owner && feedback) {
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
    owner,
    state,
    toggling,
    atTheMac,
    allowRunning,
    allowBusy: allowSubmitting || allowRunning,
    newKeyBusy: newKeySubmitting || state?.working === true,
    activeConfirm,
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

export const MailExperimentRow: React.FC<{ controller: MailOwnStateController }> = ({ controller }) => {
  const { t } = useTranslation();
  const {
    owner,
    state,
    toggling,
    atTheMac,
    allowRunning,
    allowBusy,
    newKeyBusy,
    activeConfirm,
    onToggle,
    onPair,
    onPairAgain,
    onAllow,
    onOpenNewKeyConfirm,
    onCloseConfirm,
    onConfirmNewKey,
  } = controller;

  if (!owner) return null;

  const activeLine = state?.enabled === true ? state.line : null;
  // Key the action block on line + seen so if the cause or `seen` changes while a pointer
  // or keyboard press is held down, the old button unmounts and cannot activate the next state.
  const actionBlockKey = activeLine ? `${activeLine}:${state?.seen ?? ''}` : '';

  let actionButton: React.ReactNode = null;
  if (activeLine === 'pair') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        onClick={onPair}
      >
        {t('settings.experimental.mail.action.pair')}
      </Button>
    );
  } else if (activeLine === 'pair_again') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        onClick={onPairAgain}
      >
        {t('settings.experimental.mail.action.pairAgain')}
      </Button>
    );
  } else if (activeLine === 'allow') {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        disabled={allowBusy}
        aria-busy={allowBusy}
        onClick={onAllow}
      >
        {allowBusy ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
        {atTheMac
          ? t('settings.experimental.mail.action.allow')
          : t('settings.experimental.mail.action.allowOnMac')}
      </Button>
    );
  } else if (isNewKeyLine(activeLine)) {
    actionButton = (
      <Button
        type="button"
        variant="secondary"
        size="xs"
        className="shrink-0 self-start md:self-center"
        disabled={newKeyBusy || !state?.seen}
        aria-busy={newKeyBusy}
        onClick={onOpenNewKeyConfirm}
      >
        {newKeyBusy ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
        {t('settings.experimental.mail.action.newKey')}
      </Button>
    );
  }

  return (
    <div data-experiment="mail" className="flex flex-col gap-2.5 border-t border-border px-4 py-3.5 md:px-5">
      <div className="flex min-h-9 items-center gap-3">
        <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
          <Mail aria-hidden="true" className="size-4 text-mint-ink" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.mail.title')}</span>
          <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.mail.description')}</span>
        </span>
        <ToggleSwitch
          enabled={state?.enabled ?? false}
          disabled={state === null || toggling}
          onClick={onToggle}
          label={t('settings.experimental.mail.title')}
        />
      </div>
      {activeLine ? (
        <div
          key={actionBlockKey}
          data-mail-block={activeLine}
          className="flex flex-col gap-2 pl-12 md:flex-row md:items-center md:gap-4"
        >
          <span className="min-w-0 flex-1 text-xs leading-relaxed text-foreground">
            {t(lineTextKey(activeLine, allowRunning))}
          </span>
          {actionButton}
        </div>
      ) : null}
      <ConfirmDialog
        open={activeConfirm !== null}
        onOpenChange={(open) => {
          if (!open) onCloseConfirm();
        }}
        onConfirm={onConfirmNewKey}
        destructive
        title={t('settings.experimental.mail.confirmNewKey.title')}
        description={
          activeConfirm?.line === 'letters_left'
            ? t('settings.experimental.mail.confirmNewKey.descriptionLettersLeft')
            : t('settings.experimental.mail.confirmNewKey.descriptionKeyGone')
        }
        confirmLabel={t('settings.experimental.mail.confirmNewKey.confirm')}
        cancelLabel={t('settings.experimental.mail.confirmNewKey.cancel')}
      />
    </div>
  );
};

/** Renders row failures (including `unchanged`) under the Experimental list, matching restore-points. */
export const MailExperimentAlert: React.FC<{ feedback: MailExperimentFeedback | null }> = ({ feedback }) => {
  if (!feedback) return null;
  return (
    <div role="alert" data-mail-feedback={feedback.kind} className="flex flex-col gap-0.5 text-xs text-destructive">
      <p>{feedback.text}</p>
      {feedback.detail ? <p className="break-words font-mono text-[11px] text-muted">{feedback.detail}</p> : null}
    </div>
  );
};
