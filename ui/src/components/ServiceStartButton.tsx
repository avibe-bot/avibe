import { Loader2, Play } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { useServiceControlAction } from '@/lib/useServiceControlAction';

export interface ServiceStartButtonProps {
  onBeforeStart?: () => void;
  onStartError?: (error: unknown) => void;
  className?: string;
}

/** Shared Start control rendered in Settings > Service, the desktop sidebar refusal box, and the phone drawer. */
export function ServiceStartButton({
  onBeforeStart,
  onStartError,
  className,
}: ServiceStartButtonProps) {
  const { t } = useTranslation();
  const { runAction, isPending, isStarting } = useServiceControlAction();

  return (
    <Button
      type="button"
      variant="brand"
      size="xs"
      className={className}
      aria-busy={isStarting || undefined}
      onClick={() => void runAction('start', { onBefore: onBeforeStart, onError: onStartError })}
      disabled={isPending}
    >
      {isStarting ? (
        <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
      ) : (
        <Play className="size-3.5" strokeWidth={2.5} aria-hidden="true" />
      )}
      {t('common.start')}
    </Button>
  );
}
