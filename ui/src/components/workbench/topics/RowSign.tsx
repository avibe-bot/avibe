import { useTranslation } from 'react-i18next';

import { Drawing } from '../EmojiDrawing';
import { SEEN_EYES } from '../useSeenSign';
import { TopicCount } from './TopicCount';

/**
 * The one place at the end of a row (ui/design: topics/seen-in-row): how much is unread, else the eyes of the chat,
 * else nothing. They stand still here. White eyes would be the brightest thing in a dark row, so they stand back a
 * little there and a count still catches the eye first. In the chat they look at the words on their right; here the
 * words are on their left.
 */
export function RowSign({ count, quiet, seen, size = 16 }: { count: number; quiet?: boolean; seen: boolean; size?: number }) {
  const { t } = useTranslation();
  return (
    <>
      <TopicCount count={count} quiet={quiet} />
      {seen && !(count > 0) && (
        <span data-seen-in-row="" role="img" aria-label={t('chat.seen')} className="pointer-events-none grid shrink-0 -scale-x-100 place-items-center [[data-theme=dark]_&]:opacity-80">
          <Drawing emoji={SEEN_EYES} size={size} />
        </span>
      )}
    </>
  );
}
