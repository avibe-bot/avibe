// Light-ground initial avatar for contacts, strangers, and ordinary addresses:
// shares the `.bot-avatar-emoji` well with emoji avatars (dark/light ink of the
// same hue), deriving `--bot-hue` from the canonicalized ADDRESS rather than
// the display name so renames never shift a person's colour and two people with
// the same name stay distinct.
import type { CSSProperties } from 'react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { nameInitial, type BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { cn } from '@/lib/utils';

import { contactAddressHue } from './friendsModel';

export function ContactAvatar({
  name,
  address,
  avatar,
  size,
  inList = false,
  className,
}: {
  /** Display name whose first grapheme is drawn. */
  name: string;
  /** Address the hue is derived from (never the display name). */
  address: string;
  /** The face its own Avibe has sent. Only somebody who stands in Contacts has one. */
  avatar?: BotAvatarSpec | null;
  /** Diameter in px. */
  size: number;
  /** As `BotAvatar` has it: the mascot in a list is drawn larger. */
  inList?: boolean;
  className?: string;
}) {
  if (avatar) return <BotAvatar avatar={avatar} name={name} size={size} inList={inList} className={className} />;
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
