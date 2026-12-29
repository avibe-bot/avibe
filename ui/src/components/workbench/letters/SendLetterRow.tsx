// Where a message names a letter that waits for 「发送」. The card comes with everything an open letter has, and hardly any chat holds
// one: so it is loaded where one stands, and never with the first screen.
import { lazy, Suspense } from 'react';

interface SendLetterRowProps {
  letterId: string;
  /** The message's own words, as a notification has them. */
  line: string;
  readOnly?: boolean;
}

const Line = ({ line }: SendLetterRowProps) => <p className="px-1 text-sm leading-relaxed text-foreground">{line}</p>;
// A card that cannot be loaded (another version since the page was opened) takes no chat with it.
const Card = lazy(() => import('./SendLetterInChat').catch(() => ({ default: Line })));

export function SendLetterRow(props: SendLetterRowProps) {
  return (
    <Suspense fallback={<Line {...props} />}>
      <Card {...props} />
    </Suspense>
  );
}
