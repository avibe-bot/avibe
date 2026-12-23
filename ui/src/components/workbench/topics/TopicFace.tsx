import { BackendAvatar } from '@/components/visual/BackendIcon';
import { BotFace } from '@/components/workbench/bots/BotFace';
import { useBots } from '@/context/BotsContext';
import type { TopicRowData } from '@/lib/topicList/types';
import { cn } from '@/lib/utils';

function PartnerTopicFace({
  handle,
  size,
  running,
  dotWell,
  className,
}: {
  handle: string;
  size: number;
  running: boolean;
  dotWell: string;
  className?: string;
}) {
  const { botForHandle, displayName } = useBots();
  const partner = botForHandle(handle);
  const name = partner ? displayName(partner) : handle;
  return (
    <BotFace
      avatar={partner?.avatar ?? null}
      name={name}
      size={size}
      running={running}
      dotWell={dotWell}
      inList
      className={className}
    />
  );
}

/** Who answers in a topic: a partner's face, or the Agent's mark in a quiet grey circle.
 *  A running chat shows the pulsing mint dot on the face (as in the partners' strip), never a second dot. */
export function TopicFace({
  topic,
  size,
  dotWell = 'bg-surface',
  className,
}: {
  topic: TopicRowData;
  size: number;
  /** The surface the running dot is cut out of so it reads as sitting on the face's edge. */
  dotWell?: string;
  className?: string;
}) {
  const running = topic.agent_status === 'running';

  if (topic.partner) {
    return (
      <PartnerTopicFace
        handle={topic.partner}
        size={size}
        running={running}
        dotWell={dotWell}
        className={className}
      />
    );
  }

  const backend = topic.agent_backend || 'vibey';
  const compactDot = size <= 20;

  return (
    <span
      aria-hidden="true"
      className={cn('relative inline-grid shrink-0 place-items-center', className)}
      style={{ width: size, height: size }}
    >
      <span className="grid size-full place-items-center rounded-full bg-wash text-muted">
        <BackendAvatar backend={backend} size={Math.round(size * 0.62)} />
      </span>
      {running && (
        <span
          data-topic-running=""
          className={cn(
            'absolute -bottom-0.5 -right-0.5 grid place-items-center rounded-full',
            compactDot ? 'size-2' : 'size-2.5',
            dotWell,
          )}
        >
          <span className={cn('relative', compactDot ? 'size-[5px]' : 'size-1.5')}>
            <span className="absolute inset-0 animate-ping rounded-full bg-mint opacity-70 motion-reduce:animate-none" />
            <span className={cn('relative block rounded-full bg-mint shadow-glow-dot-mint', compactDot ? 'size-[5px]' : 'size-1.5')} />
          </span>
        </span>
      )}
    </span>
  );
}
