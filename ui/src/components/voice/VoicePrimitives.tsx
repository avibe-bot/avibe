import type { ReactNode } from 'react';
import { X } from 'lucide-react';
import clsx from 'clsx';

import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

/** Who the take goes to. `title` replaces "To {name}" (a Session's 发到「…」); with no avatar
 *  the card shows a neutral conversation icon. */
export type VoiceTarget = { name: string; avatar?: BotAvatarSpec | null; title?: string };

export function VoiceHalo({ children, className, shape }: { children: ReactNode; className?: string; shape?: 'cancel' }) {
  return (
    <span className={clsx('relative isolate flex max-w-full', className)}>
      <span className={clsx('voice-overlay-halo', shape === 'cancel' && 'voice-cancel-halo')} aria-hidden="true" />
      {children}
    </span>
  );
}

/** The small gray × on a voice toast (close) or on a card that is finishing (stop waiting): its
 *  target is a fingertip (44 pt) without making its line taller, overlapping the padding at the
 *  right edge, so nothing moves when it comes or goes. */
export function VoiceClose({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      className="-my-3 -mr-3.5 grid size-11 shrink-0 place-items-center rounded-2xl text-muted hover:text-foreground"
    >
      <X className="size-4" />
    </button>
  );
}
