import { Bot } from 'lucide-react';

/** Nobody in particular: the mark of a temporary Agent, at a face's size (ui/design: the plus). */
export function NeutralAgentFace({ size }: { size: number }) {
  return (
    <span
      aria-hidden="true"
      className="grid shrink-0 place-items-center rounded-full bg-wash text-muted"
      style={{ width: size, height: size }}
    >
      <Bot style={{ width: size >= 48 ? size / 2 : 16, height: size >= 48 ? size / 2 : 16 }} />
    </span>
  );
}
