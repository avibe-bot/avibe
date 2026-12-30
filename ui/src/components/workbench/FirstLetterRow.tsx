// One row in the Inbox for a stranger's first letter (`ConversationRowBody` in a `CONVERSATION_ROW_SURFACE_CLASS`
// card with `useCardOpen`, matching `KeptRow` without swipe). Text is a stranger's: inert, one line, sanitized plain
// text, no link and no Markdown.
import { memo } from 'react';
import { Link } from 'react-router-dom';
import type { TFunction } from 'i18next';
import clsx from 'clsx';

import type { InboxFirstLetter } from '../../context/ApiContext';
import { useBots } from '../../context/BotsContext';
import { CONVERSATION_ROW_SURFACE_CLASS } from '../../lib/conversationRowSummary';
import { firstLetterFlipId, firstLetterHref } from '../../lib/inboxFirstLetter';
import { formatRelativeTime } from '../../lib/relativeTime';
import { sanitizeDisplayText } from './contacts/friendsModel';
import { PartyFace } from './contacts/threads/PartyFace';
import { ConversationRowBody } from './ConversationRowContent';
import { RowSign } from './topics/RowSign';
import { useCardOpen } from './useCardOpen';

export type FirstLetterRowProps = {
  letter: InboxFirstLetter;
  surface?: 'page' | 'peek';
  /** True only when navigating from the Inbox itself so Back can pop one step to it. */
  fromInboxRow?: boolean;
  /** The minute it is now: relative timestamps advance when this ticks. */
  minute: number;
  t: TFunction;
  onOpen: (letter: InboxFirstLetter) => void;
};

export const FirstLetterRow = memo(function FirstLetterRow({
  letter,
  surface = 'page',
  fromInboxRow = surface === 'page',
  minute: _minute,
  t,
  onOpen,
}: FirstLetterRowProps) {
  const { botForHandle, displayName } = useBots();
  const bot = letter.partner ? botForHandle(letter.partner) : undefined;
  const rawPartnerName = (bot ? displayName(bot) : null)
    || letter.name
    || (letter.partner === 'main' ? t('bots.mainDefaultName') : letter.partner);
  const partnerName = sanitizeDisplayText(rawPartnerName).trim();
  const address = sanitizeDisplayText(letter.address).trim();
  const summary = sanitizeDisplayText(letter.text).replace(/\s+/g, ' ').trim();
  const href = firstLetterHref(letter.letter);
  const opens = useCardOpen(href, () => onOpen(letter));
  const title = t('workbench.inbox.firstLetterTitle', { address, name: partnerName });
  const relativeTime = formatRelativeTime(letter.rang_at, t);
  const SurfaceTag = surface === 'page' ? 'article' : 'div';

  return (
    <div data-flip-id={firstLetterFlipId(letter)}>
      <SurfaceTag
        data-inbox-first-letter={surface === 'page' ? letter.letter : undefined}
        data-inbox-peek-letter={surface === 'peek' ? letter.letter : undefined}
        data-unread=""
        {...opens.card}
        className={clsx(
          'group/entry cursor-pointer select-none [-webkit-touch-callout:none]',
          CONVERSATION_ROW_SURFACE_CLASS,
          'has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
        )}
      >
        <ConversationRowBody
          face={(
            <PartyFace
              who={{ kind: 'stranger', name: null, address: letter.address, proven: true }}
              size={24}
              inList
            />
          )}
          title={(
            <Link
              to={href}
              state={fromInboxRow ? { fromInboxRow: true } : undefined}
              {...opens.link}
              draggable={false}
              className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground focus-visible:outline-none"
            >
              <bdi>{title}</bdi>
            </Link>
          )}
          line1End={<RowSign count={1} quiet={false} seen={false} />}
          summary={summary ? <bdi>{summary}</bdi> : ''}
          time={(
            <span data-inbox-time="" className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">
              {relativeTime}
            </span>
          )}
        />
      </SurfaceTag>
    </div>
  );
});
