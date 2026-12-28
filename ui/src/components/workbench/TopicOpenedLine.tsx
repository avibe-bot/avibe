import { Trans, useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { useBots } from '../../context/BotsContext';
import { useLiveSessionTitle } from '../../lib/liveSessionTitles';
import { formatLocalClockTime } from '../../lib/relativeTime';

/** The topic the line is about, as far as this reader may open it. The server decides on each read. */
function referencedTopic(message: WorkbenchMessage): { id: string; title: string } | null {
  const refs = message.content?.references;
  const ref = Array.isArray(refs) ? refs.find((item) => item?.kind === 'session') : null;
  return ref?.openable === true && typeof ref.session_id === 'string' && typeof ref.title === 'string' && ref.title
    ? { id: ref.session_id, title: ref.title }
    : null;
}

/** In a partner's main chat: someone opened or ended a topic. Quiet, and the title leads into it. */
export function TopicOpenedLine({ message, className }: { message: WorkbenchMessage; className: string }) {
  const { t } = useTranslation();
  const { bots, displayName } = useBots();
  const ended = message.metadata?.event === 'topic_ended';
  const topic = referencedTopic(message);
  const title = useLiveSessionTitle(topic?.id ?? '')?.trim() || topic?.title;
  const time = formatLocalClockTime(message.created_at);

  const actor = message.topic_actor;
  let actorLabel: string | null = null;
  if (actor?.kind === 'you') {
    actorLabel = t('chat.topicActorYou');
  } else if (actor?.kind === 'owner') {
    actorLabel = t('chat.topicActorOwner');
  } else if (actor?.kind === 'partner') {
    const liveBot = actor.handle ? bots.find((b) => b.handle === actor.handle) : undefined;
    actorLabel = (liveBot ? displayName(liveBot) : actor.name)?.trim() || null;
  } else if (actor?.kind === 'person') {
    actorLabel = actor.name?.trim() || null;
  }

  let body: React.ReactNode;
  if (topic) {
    const link = (
      <Link
        to={`/chat/${encodeURIComponent(topic.id)}`}
        className="-my-2 inline-block py-2 text-foreground underline decoration-border underline-offset-2 hover:decoration-current"
      />
    );
    const i18nKey = ended
      ? (actorLabel ? 'chat.topicEndedBy' : 'chat.topicEnded')
      : (actorLabel ? 'chat.topicOpenedBy' : 'chat.topicOpened');
    body = (
      <Trans
        i18nKey={i18nKey}
        values={actorLabel ? { actor: actorLabel, topic: title } : { topic: title }}
        components={{ topic: link }}
      />
    );
  } else if (actorLabel) {
    body = t(ended ? 'chat.topicEndedByPrivate' : 'chat.topicOpenedByPrivate', { actor: actorLabel });
  } else {
    body = message.text;
  }

  return (
    <div
      data-message-id={message.id}
      data-topic-opened={ended ? undefined : ''}
      data-topic-ended={ended ? '' : undefined}
      className={className}
    >
      <span className="inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
        <span className="break-words">{body}</span>
        {time && <time dateTime={message.created_at} className="shrink-0 tabular-nums">{time}</time>}
      </span>
    </div>
  );
}
