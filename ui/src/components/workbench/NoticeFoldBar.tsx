import { useTranslation } from 'react-i18next';
import { ChevronUp } from 'lucide-react';
import clsx from 'clsx';

import { ITEM_KEY_ATTRIBUTE } from '../../lib/transcriptMotion';

/**
 * Quiet fold toggle sitting directly above the newest notice of a consecutive
 * notice run (ui/design: chat/notice-fold/folded). Tapping opens the earlier
 * notices upward above this line while the scroll anchor holds this bar and the
 * newest notice directly below it in place.
 */
export function NoticeFoldBar({
  groupKey,
  count,
  memberIds,
  open,
  onToggle,
}: {
  groupKey: string;
  count: number;
  memberIds: readonly string[];
  open: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  const label = t('chat.noticeGroup.earlier', { count });

  return (
    <div
      data-transcript-row=""
      data-notice-group={groupKey}
      data-notice-members={memberIds.join(' ')}
      {...{ [ITEM_KEY_ATTRIBUTE]: groupKey }}
      className="-mb-1.5 flex w-full justify-start"
    >
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        data-notice-fold=""
        className="group/notice-fold relative -mx-1 flex min-h-7 w-full max-w-[min(92%,520px)] items-center gap-2 rounded-md px-1 py-1 text-left text-[11px] font-medium text-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:before:absolute pointer-coarse:before:-inset-y-1.5 pointer-coarse:before:inset-x-0 pointer-coarse:before:content-['']"
      >
        <ChevronUp
          aria-hidden="true"
          className={clsx('size-3.5 shrink-0 transition-transform', open && 'rotate-180')}
        />
        <span className="shrink-0 tabular-nums">{label}</span>
        <span
          aria-hidden="true"
          className="h-px flex-1 bg-gradient-to-r from-border via-border/60 to-transparent transition-colors group-hover/notice-fold:from-border-strong group-hover/notice-fold:via-border-strong/60"
        />
      </button>
    </div>
  );
}
