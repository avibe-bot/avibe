import { ChevronUp } from 'lucide-react';
import { useTranslation } from 'react-i18next';

export const UNREAD_JUMP_CHIP_CAP = 99;

/** Quiet mint divider placed once per visit above the first unread message. */
export function UnreadDivider() {
  const { t } = useTranslation();
  return (
    <div
      role="separator"
      data-unread-divider=""
      aria-label={t('chat.unreadDividerLabel')}
      className="my-1.5 flex w-full items-center gap-3"
    >
      <span
        className="h-px flex-1 bg-gradient-to-r from-transparent via-mint/35 to-mint/55"
        aria-hidden="true"
      />
      <span className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-mint/30 bg-mint-soft px-2.5 py-0.5 text-[11px] font-medium leading-4 text-mint-ink">
        <span className="size-1.5 rounded-full bg-mint" aria-hidden="true" />
        <span>{t('chat.unreadDivider')}</span>
      </span>
      <span
        className="h-px flex-1 bg-gradient-to-l from-transparent via-mint/35 to-mint/55"
        aria-hidden="true"
      />
    </div>
  );
}

/** Top-right frosted-glass chip shown when the unread divider opens above the viewport. */
export function UnreadJumpChip({
  count,
  loading = false,
  onClick,
}: {
  count: number;
  loading?: boolean;
  onClick: () => void;
}) {
  const { t } = useTranslation();
  const label = count > UNREAD_JUMP_CHIP_CAP
    ? t('chat.unreadJumpChipCapped')
    : t('chat.unreadJumpChip', { count });
  return (
    <button
      type="button"
      data-unread-jump-chip=""
      onClick={onClick}
      disabled={loading}
      aria-label={label}
      className="motion-pop-in pointer-events-auto absolute right-3 top-3 z-10 inline-flex items-center gap-1 rounded-full border border-mint/35 bg-popover/75 py-1.5 pl-2.5 pr-3 text-[12px] font-medium leading-none text-mint-ink shadow-elevation-2 backdrop-blur-md transition duration-150 hover:bg-popover/90 active:scale-96 disabled:opacity-75 md:right-6 md:top-3.5"
    >
      <ChevronUp className="size-3.5 shrink-0 stroke-[2.25]" aria-hidden="true" />
      <span className="tabular-nums">{label}</span>
    </button>
  );
}
