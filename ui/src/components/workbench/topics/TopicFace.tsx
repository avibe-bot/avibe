import clsx from 'clsx';

import { BackendAvatar } from '@/components/visual/BackendIcon';
import { BotFace } from '@/components/workbench/bots/BotFace';
import { useBots } from '@/context/BotsContext';
import type { TopicRowData } from '@/lib/topicList/types';

function PartnerFace({ handle, size }: { handle: string; size: number }) {
  const { botForHandle, displayName } = useBots();
  const partner = botForHandle(handle);
  const name = partner ? displayName(partner) : handle;
  return <BotFace avatar={partner?.avatar ?? null} name={name} size={size} inList />;
}

/** The state mark at the lower right of a topic's face: pulsing mint while running,
 *  still red when the last Turn failed, absent when idle (ui/design: topics/one-list/*). */
function TopicStateMark({
  state,
  compact,
  dotWell,
}: {
  state: 'running' | 'failed';
  compact: boolean;
  dotWell: string;
}) {
  const running = state === 'running';
  const dot = compact ? 'size-1.5' : 'size-2';
  return (
    <span
      data-topic-running={running ? '' : undefined}
      data-topic-failed={!running ? '' : undefined}
      className={clsx(
        'absolute -bottom-0.5 -right-0.5 grid place-items-center rounded-full',
        compact ? 'size-2.5' : 'size-3',
        dotWell,
      )}
    >
      <span className={clsx('relative', dot)}>
        {running && (
          <span className="absolute inset-0 animate-ping rounded-full bg-mint opacity-70 motion-reduce:animate-none" />
        )}
        <span
          className={clsx(
            'relative block rounded-full',
            dot,
            running ? 'bg-mint shadow-glow-dot-mint' : 'bg-destructive',
          )}
        />
      </span>
    </span>
  );
}

/** Who answers in a topic: a partner's face, or the Agent's mark in a quiet grey circle.
 *  Running (pulsing mint) and failed (still red) stand on the face, never as a second dot. */
export function TopicFace({
  topic,
  size,
  dotWell = 'bg-surface',
  className,
}: {
  topic: TopicRowData;
  size: number;
  /** The surface the state dot is cut out of so it reads as sitting on the face's edge. */
  dotWell?: string;
  className?: string;
}) {
  const state =
    // Its work is the partner's, not this topic's: that stands on the partner itself.
    topic.partner ? null
      : topic.agent_status === 'running' || topic.agent_status === 'failed' ? topic.agent_status : null;
  const compact = size <= 20;
  const backend = topic.agent_backend || 'vibey';

  return (
    <span
      aria-hidden="true"
      className={clsx('relative inline-grid shrink-0 place-items-center', className)}
      style={{ width: size, height: size }}
    >
      {topic.partner ? (
        <PartnerFace handle={topic.partner} size={size} />
      ) : (
        <span className="grid size-full place-items-center rounded-full bg-wash text-muted">
          <BackendAvatar backend={backend} size={Math.round(size * 0.62)} />
        </span>
      )}
      {state && <TopicStateMark state={state} compact={compact} dotWell={dotWell} />}
    </span>
  );
}
