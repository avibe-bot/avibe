import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../ui/dialog';

export interface ResetConversationDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  botName: string;
  /** Topics are on, so the question names them too. */
  topics?: boolean;
  busy?: boolean;
  confirmDisabled?: boolean;
  error?: string | null;
  onConfirm: () => void | Promise<void>;
}

/**
 * Single confirmation dialog for resetting a Bot's permanent conversation.
 * History remains visible; the Bot starts fresh from its memory after reset.
 * (ui/design: chat/bot-reset/confirm-desktop, chat/bot-reset/confirm-phone)
 */
export function ResetConversationDialog({
  open,
  onOpenChange,
  botName,
  topics = false,
  busy = false,
  confirmDisabled = false,
  error = null,
  onConfirm,
}: ResetConversationDialogProps) {
  const { t } = useTranslation();

  return (
    <Dialog open={open} onOpenChange={(next) => (busy ? undefined : onOpenChange(next))}>
      <DialogContent className="max-w-[420px]" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t('bots.conversation.reset')}</DialogTitle>
          <DialogDescription>
            {t(topics ? 'bots.conversation.resetConfirmBodyTopics' : 'bots.conversation.resetConfirmBody', { name: botName })}
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div
            role="alert"
            className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
          >
            {error}
          </div>
        )}

        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
            disabled={busy}
          >
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            onClick={() => {
              void onConfirm();
            }}
            disabled={busy || confirmDisabled}
            aria-busy={busy}
          >
            {busy ? <Loader2 className="size-4 animate-spin" /> : null}
            {t('bots.conversation.resetConfirmAction')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
