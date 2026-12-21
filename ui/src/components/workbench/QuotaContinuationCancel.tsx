import { useRef, useState } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { apiFetch } from '../../lib/apiFetch';
import { pendingQuotaContinuationId } from '../../lib/chatMessageTypes';
import { Button } from '../ui/button';

/**
 * 「不用继续」 on a quota failure notice whose Session will continue by itself once
 * the quota is back (docs/plans/quota-auto-continue.md, Q4). Pressing it cancels
 * that continuation. The notice's own text is the server's: after a cancel the
 * server restores the ordinary notice and sends the row again (`message.updated`),
 * so this only hides the button. A continuation that is already gone (409), or a feature
 * turned off (404), hides it too, quietly; any other failure keeps it, with a toast (ui/design: chat/quota-continuation/*).
 */
export function QuotaContinuationCancel({
  message,
  readOnly,
}: {
  message: WorkbenchMessage;
  readOnly?: boolean;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const pending = useRef(false);
  const [sending, setSending] = useState(false);
  // The continuation this row already settled, until the server's row says so too.
  const [settledId, setSettledId] = useState<string | null>(null);
  const continuationId = pendingQuotaContinuationId(message);
  const sessionId = message.session_id;
  if (readOnly || !sessionId || !continuationId || continuationId === settledId) return null;
  return (
    <Button
      type="button"
      size="2xs"
      variant="secondary"
      disabled={sending}
      aria-busy={sending}
      onClick={async () => {
        if (pending.current) return;
        pending.current = true;
        setSending(true);
        try {
          const response = await apiFetch(
            `/api/sessions/${encodeURIComponent(sessionId)}/quota-continuations/${encodeURIComponent(continuationId)}/cancel`,
            { method: 'POST' },
          );
          // 409: already consumed or canceled; 404: the feature is off. Neither leaves anything to cancel.
          if (response.ok || response.status === 409 || response.status === 404) setSettledId(continuationId);
          else showToast(t('errorBoundary.title'), 'warning');
        } catch {
          showToast(t('errorBoundary.title'), 'warning');
        } finally {
          pending.current = false;
          setSending(false);
        }
      }}
    >
      <X />
      {t('chat.quotaContinuation.cancel')}
    </Button>
  );
}
