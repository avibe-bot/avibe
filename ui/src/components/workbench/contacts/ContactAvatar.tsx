// Light-ground initial avatar for contacts, strangers, and ordinary addresses:
// shares the `.bot-avatar-emoji` well with emoji avatars (dark/light ink of the
// same hue), deriving `--bot-hue` from the canonicalized ADDRESS rather than
// the display name so renames never shift a person's colour and two people with
// the same name stay distinct.
import type { CSSProperties } from 'react';

import { nameInitial } from '@/lib/bots';
import { cn } from '@/lib/utils';

import { contactAddressHue } from './friendsModel';

export function ContactAvatar({
  name,
  address,
  size,
  className,
}: {
  /** Display name whose first grapheme is drawn. */
  name: string;
  /** Address the hue is derived from (never the display name). */
  address: string;
  /** Diameter in px. */
  size: number;
  className?: string;
}) {
  const style: CSSProperties = {
    width: size,
    height: size,
    fontSize: Math.round(size * 0.42),
    ['--bot-hue' as string]: contactAddressHue(address),
  };
  return (
    <span
      aria-hidden="true"
      data-contact-avatar=""
      className={cn(
        'bot-avatar bot-avatar-emoji grid shrink-0 select-none place-items-center overflow-hidden rounded-full font-semibold leading-none',
        className,
      )}
      style={style}
    >
      {nameInitial(name)}
    </span>
  );
}
