import { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { TriangleAlert } from 'lucide-react';
import clsx from 'clsx';

import { FastMark } from './AgentRouteTrigger';

// Shared by the chat route picker and a partner's settings row. Hover or keyboard
// focus explains it; unconfirmed stays switchable so a user may try or turn it off.
export const FastToggle: React.FC<{
  on: boolean;
  offered: boolean;
  unconfirmed: boolean;
  active: boolean;
  /** True when Model Hub has not answered yet: do not claim "unavailable", and let an already-on Fast be turned off. */
  unknown?: boolean;
  disabled?: boolean;
  className?: string;
  onToggle: () => void;
}> = ({ on, offered, unconfirmed, active, unknown = false, disabled, className = 'ml-auto', onToggle }) => {
  const { t } = useTranslation();
  const tipId = useId();
  return (
    <span className={clsx('group/fast relative', className)}>
      <button
        type="button"
        aria-pressed={on}
        aria-describedby={tipId}
        disabled={disabled || !(offered || unconfirmed || (unknown && on))}
        onClick={onToggle}
        className={clsx(
          'inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold transition-colors',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
          active ? 'border-gold/30 bg-gold-soft text-gold-ink/80' : 'border-edge text-muted hover:text-foreground bg-field',
        )}
      >
        <FastMark hollow={on && unconfirmed} className={active ? (unconfirmed ? 'text-gold/70' : 'text-gold/60') : undefined} />
        {t('chat.picker.fast')}
      </button>
      <span
        id={tipId}
        role="tooltip"
        className="pointer-events-none absolute bottom-full right-0 z-50 mb-1.5 w-56 rounded-md bg-foreground px-2.5 py-2 text-[11px] leading-snug text-background opacity-0 shadow-elevation-2 transition-opacity group-hover/fast:opacity-100 group-has-[:focus-visible]/fast:opacity-100"
      >
        <span className="block font-semibold">{t('chat.picker.fastTitle')}</span>
        <span className="block">{t('chat.picker.fastDescription')}</span>
        <span className="block text-background/65">
          {offered ? t('chat.picker.fastScope') : unconfirmed ? t('chat.picker.fastUnconfirmed') : unknown ? t('chat.picker.fastScope') : t('chat.picker.fastUnavailable')}
        </span>
      </span>
    </span>
  );
};

export const FastUnconfirmedNote: React.FC = () => {
  const { t } = useTranslation();
  return (
    <p className="flex items-start gap-1 pt-1.5 text-[10px] leading-snug text-gold-ink">
      <TriangleAlert aria-hidden className="mt-px size-3 shrink-0" />
      <span>{t('chat.picker.fastUnconfirmedNote')}</span>
    </p>
  );
};
