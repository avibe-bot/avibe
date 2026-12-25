import { Trans } from 'react-i18next';
import { Link } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useLiveSessionTitle } from '../../lib/liveSessionTitles';
import { formatLocalClockTime } from '../../lib/relativeTime';

/** The topic the line is about, as far as this reader may open it. The server decides on each read. */
function openedTopic(message: WorkbenchMessage): { id: string; title: string } | null {
  const refs = message.content?.references;
  const ref = Array.isArray(refs) ? refs.find((item) => item?.kind === 'session') : null;
  return ref?.openable === true && typeof ref.session_id === 'string' && typeof ref.title === 'string' && ref.title
    ? { id: ref.session_id, title: ref.title }
    : null;
}

/** In a partner's main chat: it opened a topic. Quiet, and the title leads into it. */
export function TopicOpenedLine({ message, className }: { message: WorkbenchMessage; className: string }) {
  const topic = openedTopic(message);
  const title = useLiveSessionTitle(topic?.id ?? '')?.trim() || topic?.title;
  const time = formatLocalClockTime(message.created_at);
  return (
    <div data-message-id={message.id} data-topic-opened="" className={className}>
      <span className="inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
        <span className="break-words">
          {topic ? (
            <Trans
              i18nKey="chat.topicOpened"
              values={{ topic: title }}
              components={{
                topic: (
                  <Link
                    to={`/chat/${encodeURIComponent(topic.id)}`}
                    className="-my-2 inline-block py-2 text-foreground underline decoration-border underline-offset-2 hover:decoration-current"
                  />
                ),
              }}
            />
          ) : message.text}
        </span>
        {time && <time dateTime={message.created_at} className="shrink-0 tabular-nums">{time}</time>}
      </span>
    </div>
  );
}
