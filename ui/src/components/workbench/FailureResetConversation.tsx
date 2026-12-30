import * as React from 'react';
import { MessageSquarePlus } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { isResettableFailureRow, isSafetyRefusalProvenance, resetHelps } from '../../lib/botReset';
import { ApiCallError } from '../settings/models/modelsApi';
import { Button } from '../ui/button';
import { readRecord } from './failureDetailsReads';

const RECORD_RETRIES = 3;
const RECORD_RETRY_MS = 1_000;

/**
 * In-conversation "Reset conversation" action on a failed Turn notice.
 * Shown ONLY in a Bot's permanent Session when the row records a failure that a
 * reset helps, or the Turn's provenance record explicitly reports a
 * safety/refusal `terminal_error.error_kind`.
 * (ui/design: chat/bot-reset/refusal-error-*, chat/bot-reset/unreadable-*)
 */
export function FailureResetConversation({
  message,
  readOnly,
  onReset,
}: {
  message: WorkbenchMessage;
  readOnly?: boolean;
  onReset: () => void;
}) {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const [matchedTurnId, setMatchedTurnId] = React.useState<string | null>(null);

  const rawTurnId = message.metadata?.turn_id;
  const eligible = !readOnly && capabilities.can_manage_instance && isResettableFailureRow(message);
  const helps = eligible && resetHelps(message);
  const turnId = eligible && !helps && typeof rawTurnId === 'string' ? rawTurnId.trim() : '';

  React.useEffect(() => {
    if (!turnId) return;
    let active = true;
    let retry: ReturnType<typeof setTimeout> | undefined;

    const load = async (attempt: number) => {
      try {
        const record = await readRecord(turnId);
        if (active) setMatchedTurnId(isSafetyRefusalProvenance(record) ? turnId : null);
      } catch (error) {
        if (active && error instanceof ApiCallError && error.code === 'turn_not_found' && attempt < RECORD_RETRIES) {
          retry = setTimeout(() => { void load(attempt + 1); }, RECORD_RETRY_MS * 2 ** attempt);
        }
      }
    };
    void load(0);

    return () => {
      active = false;
      clearTimeout(retry);
    };
  }, [turnId]);

  if (!helps && (!turnId || matchedTurnId !== turnId)) return null;

  return (
    <Button
      type="button"
      size="2xs"
      variant="secondary"
      onClick={onReset}
    >
      <MessageSquarePlus />
      {t('bots.conversation.reset')}
    </Button>
  );
}
