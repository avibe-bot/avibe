import { useRef, useState } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { parseServerLocalizedRejection } from '../../context/apiErrorParse';
import { apiFetch } from '../../lib/apiFetch';
import { pendingQuotaContinuationId } from '../../lib/chatMessageTypes';
import { Button } from '../ui/button';
import { FAILURE_RETRY_ATTRIBUTE } from './FailureRetry';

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
  const [sending, setSending] = useState(false);
  // The continuation the server settled, hidden while the row reads the notice again.
  const [settlingId, setSettlingId] = useState<string | null>(null);
  const continuationId = pendingQuotaContinuationId(message);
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
      onClick={async () => {
        if (pending.current || disabled) return;
        pending.current = true;
        setSending(true);
        const self = button.current;
        const actions = self?.parentElement ?? null;
        let settled = false;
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
        // Focus follows the cancel only if it is still here: on the page (the button went), on this
        // button, or in this notice's actions. Never taken from anything the person moved to since.
        const active = document.activeElement;
        if (active && active !== document.body && active !== self && !actions?.contains(active)) return;
        // Retry is what the restored notice offers; without one it can press, its first other action.
        const next = actions?.querySelector<HTMLElement>(`[${FAILURE_RETRY_ATTRIBUTE}]:not(:disabled)`)
          ?? actions?.querySelector<HTMLElement>('button:not(:disabled), a[href]');
        next?.focus();
      }}
    >
      <X />
      {t('chat.quotaContinuation.cancel')}
    </Button>
  );
}
