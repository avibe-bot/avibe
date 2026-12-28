// Pause or go on, and delete, on a Task's or Watch's row under the pointer: the same two buttons on
// 定时和等待 and on the list it came from.
import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Pause, Play, Trash2 } from 'lucide-react';
import clsx from 'clsx';

interface HarnessRowActionsProps {
  enabled: boolean;
  pending: boolean;
  /** Absent for one that cannot be paused or go on any more. */
  onToggle?: () => void;
  onDelete: () => void;
}

// Desktop-only hover action cluster. Mobile opens the detail panel first, where
// destructive/enable controls are explicit instead of invisible row hit targets.
export const HarnessRowActions: React.FC<HarnessRowActionsProps> = memo(function HarnessRowActions({ enabled, pending, onToggle, onDelete }) {
  const { t } = useTranslation();
  return (
    <div className="pointer-events-none hidden items-center gap-1 opacity-0 transition-opacity group-hover/row:pointer-events-auto group-hover/row:opacity-100 md:flex">
      {onToggle && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onToggle();
          }}
          disabled={pending}
          aria-label={enabled ? t('waits.action.pause') : t('waits.action.resume')}
          title={enabled ? t('waits.action.pause') : t('waits.action.resume')}
          className={clsx(
            'flex size-7 items-center justify-center rounded-md border transition',
            enabled
              ? 'border-edge text-muted hover:text-foreground bg-field hover:bg-field-hover'
              : 'border-mint/40 bg-mint/[0.08] text-mint-ink hover:brightness-110',
            pending && 'cursor-wait opacity-60',
          )}
        >
          {pending ? (
            <Loader2 className="size-3 animate-spin" />
          ) : enabled ? (
            <Pause className="size-3" />
          ) : (
            <Play className="size-3" />
          )}
        </button>
      )}
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          onDelete();
        }}
        disabled={pending}
        aria-label={t('harness.row.delete')}
        title={t('harness.row.delete')}
        className={clsx(
          'flex size-7 items-center justify-center rounded-md border border-edge text-muted transition bg-field hover:bg-field-hover',
          'hover:border-pink/40 hover:bg-pink/[0.08] hover:text-pink-ink',
          pending && 'cursor-wait opacity-60',
        )}
      >
        <Trash2 className="size-3" />
      </button>
    </div>
  );
});
