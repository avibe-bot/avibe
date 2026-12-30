import { useLayoutEffect, useRef, useState } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { parseServerLocalizedRejection } from '../../context/apiErrorParse';
import { apiFetch } from '../../lib/apiFetch';
import { pendingQuotaContinuationId } from '../../lib/chatMessageTypes';
import { Button } from '../ui/button';
import { FAILURE_RETRY_ATTRIBUTE } from './FailureRetry';

const QUOTA_CONTINUATION_CANCEL_ATTRIBUTE = 'data-quota-continuation-cancel';
const NOTICE_ACTIONS_ATTRIBUTE = 'data-notice-actions';
// Bounded window to catch Retry mounting asynchronously or flipping from disabled to enabled
// shortly after cancel settles (for example while turn-settle / working grace clears).
const FOCUS_FOLLOW_TIMEOUT_MS = 5_000;

let cancelPendingFocusFollow: (() => void) | null = null;

function collectAncestors(row: HTMLElement | null, actions: HTMLElement | null): HTMLElement[] {
  const ancestors: HTMLElement[] = [];
  const start =
    row?.parentElement && row.parentElement !== document.body && row.parentElement !== document.documentElement
      ? row.parentElement
      : (row ?? actions);
  for (
    let node = start;
    node && node !== document.body && node !== document.documentElement;
    node = node.parentElement
  ) {
    ancestors.push(node);
  }
  return ancestors;
}

function liveScope(ancestors: readonly HTMLElement[]): HTMLElement | null {
  for (const node of ancestors) {
    if (node.isConnected) return node;
  }
  return null;
}

function resolveActions(
  initialActions: HTMLElement | null,
  messageId: string,
  ancestors: readonly HTMLElement[],
): HTMLElement | null {
  if (initialActions?.isConnected) return initialActions;
  const scope = liveScope(ancestors);
  if (!scope) return null;
  for (const row of scope.querySelectorAll<HTMLElement>('[data-message-id]')) {
    if (row.getAttribute('data-message-id') === messageId) {
      return row.querySelector<HTMLElement>(`[${NOTICE_ACTIONS_ATTRIBUTE}]`) ?? row;
    }
  }
  return null;
}

function focusStillHere(
  active: Element | null,
  self: HTMLElement | null,
  actions: HTMLElement | null,
): boolean {
  if (!active || active === document.body || active === document.documentElement) return true;
  if (active === self) return true;
  return Boolean(actions?.contains(active));
}

function findNextFocusTarget(actions: HTMLElement | null, stillPending: boolean): HTMLElement | null {
  if (!actions) return null;
  // Retry is what the restored notice offers; without one it can press, its first other action.
  const retry = actions.querySelector<HTMLElement>(`[${FAILURE_RETRY_ATTRIBUTE}]:not(:disabled)`);
  if (retry) return retry;
  // While the canceled continuation is still pending on this row, wait for the restored notice
  // instead of settling on another action or the cancel button itself.
  if (stillPending || actions.querySelector(`[${QUOTA_CONTINUATION_CANCEL_ATTRIBUTE}]`)) return null;
  return actions.querySelector<HTMLElement>(
    `button:not(:disabled):not([${QUOTA_CONTINUATION_CANCEL_ATTRIBUTE}]), a[href]`,
  );
}

function followCancelFocus({
  messageId,
  self,
  actions,
  ancestors,
  isStillPending,
}: {
  messageId: string;
  self: HTMLElement | null;
  actions: HTMLElement | null;
  ancestors: readonly HTMLElement[];
  isStillPending: () => boolean;
}): void {
  cancelPendingFocusFollow?.();
  cancelPendingFocusFollow = null;

  const tryFocus = (): 'focused' | 'abort' | 'wait' => {
    const scope = liveScope(ancestors);
    if (!scope) return 'abort';
    const liveActions = resolveActions(actions, messageId, ancestors);
    if (!focusStillHere(document.activeElement, self, liveActions)) return 'abort';
    const next = findNextFocusTarget(liveActions, isStillPending());
    if (!next) return 'wait';
    next.focus();
    return 'focused';
  };

  if (tryFocus() !== 'wait') return;

  const observedScope = liveScope(ancestors);
  if (!observedScope || typeof MutationObserver === 'undefined') return;

  let stopped = false;
  let observer: MutationObserver | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const stop = () => {
    if (stopped) return;
    stopped = true;
    observer?.disconnect();
    observer = null;
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    document.removeEventListener('focusin', onFocusIn, true);
    if (cancelPendingFocusFollow === stop) cancelPendingFocusFollow = null;
  };

  const onFocusIn = (event: FocusEvent) => {
    const scope = liveScope(ancestors);
    if (!scope) {
      stop();
      return;
    }
    const target = event.target instanceof Element ? event.target : null;
    const liveActions = resolveActions(actions, messageId, ancestors);
    if (!focusStillHere(target, self, liveActions)) stop();
  };

  cancelPendingFocusFollow = stop;
  document.addEventListener('focusin', onFocusIn, true);
  observer = new MutationObserver(() => {
    if (tryFocus() !== 'wait') stop();
  });
  observer.observe(observedScope, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['disabled', 'href', FAILURE_RETRY_ATTRIBUTE, QUOTA_CONTINUATION_CANCEL_ATTRIBUTE],
  });
  timer = setTimeout(stop, FOCUS_FOLLOW_TIMEOUT_MS);
}

/**
 * 「不用继续」 on a quota failure notice whose Session will continue by itself once
 * the quota is back (docs/plans/quota-auto-continue.md, Q4; ui/design:
 * chat/quota-continuation/*). The row mounts it only while that continuation is
 * pending. Pressing it cancels the continuation. The notice's text is the server's:
 * once the server has answered (canceled; 409 already gone; 404 feature off), the
 * row reads the notice again (`onSettled`, which resolves once the row shows it), and
 * focus moves to the notice's Retry (or its first other action) unless the person
 * has moved it elsewhere. The button stays hidden only for that read.
 * Any other failure keeps the button, with a toast.
 */
export function QuotaContinuationCancel({
  message,
  disabled,
  onSettled,
}: {
  message: WorkbenchMessage;
  disabled?: boolean;
  onSettled: (messageId: string) => Promise<void>;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const pending = useRef(false);
  const button = useRef<HTMLButtonElement>(null);
  const mounted = useRef(true);
  const [sending, setSending] = useState(false);
  // The continuation the server settled, hidden while the row reads the notice again.
  const [settlingId, setSettlingId] = useState<string | null>(null);
  const continuationId = pendingQuotaContinuationId(message);
  const currentContinuationId = useRef<string | null>(continuationId);
  useLayoutEffect(() => {
    currentContinuationId.current = continuationId;
  }, [continuationId]);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const sessionId = message.session_id;
  if (!sessionId || !continuationId || continuationId === settlingId) return null;
  const failed = (text?: string) => showToast(text ?? t('chat.quotaContinuation.cancelFailed'), 'warning');
  return (
    <Button
      ref={button}
      type="button"
      size="2xs"
      variant="secondary"
      disabled={disabled || sending}
      aria-busy={sending}
      {...{ [QUOTA_CONTINUATION_CANCEL_ATTRIBUTE]: '' }}
      onClick={async () => {
        if (pending.current || disabled) return;
        pending.current = true;
        setSending(true);
        const self = button.current;
        const actions = self?.parentElement ?? null;
        const row = actions?.closest<HTMLElement>('[data-message-id]') ?? null;
        const ancestors = collectAncestors(row, actions);
        let movedAway = false;
        const onEarlyFocusIn = (event: FocusEvent) => {
          const target = event.target instanceof Element ? event.target : null;
          const liveActions = resolveActions(actions, message.id, ancestors);
          if (!focusStillHere(target, self, liveActions)) {
            movedAway = true;
            document.removeEventListener('focusin', onEarlyFocusIn, true);
          }
        };
        document.addEventListener('focusin', onEarlyFocusIn, true);
        let settled = false;
        try {
          try {
            const response = await apiFetch(
              `/api/sessions/${encodeURIComponent(sessionId)}/quota-continuations/${encodeURIComponent(continuationId)}/cancel`,
              { method: 'POST' },
            );
            const body: unknown = response.ok ? null : await response.json().catch(() => null);
            // 409: already consumed or canceled; 404: the feature is off. Nothing is left to cancel.
            // But a topic whose server does not take the cancel at all still waits: that is a failure.
            const notTaken = (body as { code?: unknown } | null)?.code === 'topic_not_runnable';
            settled = response.ok || (response.status === 409 && !notTaken) || response.status === 404;
            if (!settled) failed(parseServerLocalizedRejection(body)?.message);
          } catch {
            failed();
          } finally {
            pending.current = false;
            setSending(false);
          }
          if (!settled) return;
          setSettlingId(continuationId);
          try {
            await onSettled(message.id);
          } catch {
            // A missed read leaves the row as it was; its message.updated still brings the notice.
          }
          setSettlingId(null);
        } finally {
          document.removeEventListener('focusin', onEarlyFocusIn, true);
        }
        if (movedAway) return;
        // Focus follows the cancel only if it is still here: on the page (the button went), on this
        // button, or in this notice's actions. Never taken from anything the person moved to since.
        followCancelFocus({
          messageId: message.id,
          self,
          actions,
          ancestors,
          isStillPending: () => mounted.current && currentContinuationId.current === continuationId,
        });
      }}
    >
      <X />
      {t('chat.quotaContinuation.cancel')}
    </Button>
  );
}
