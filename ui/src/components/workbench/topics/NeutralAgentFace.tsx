import { BackendAvatar } from '@/components/visual/BackendIcon';

type Backend = Parameters<typeof BackendAvatar>[0]['backend'];

/** Nobody in particular answers: an Agent's mark in a quiet grey circle, as a topic with no
 *  partner carries in the list. */
export function NeutralAgentFace({ backend, size }: { backend?: string | null; size: number }) {
  return (
    <span
      aria-hidden="true"
      className="grid shrink-0 place-items-center rounded-full bg-wash text-muted"
      style={{ width: size, height: size }}
    >
      <BackendAvatar backend={(backend || 'vibey') as Backend} size={Math.round(size * 0.62)} />
    </span>
  );
}
