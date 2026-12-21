// 「X 派出」 on one line: only the name X is cut (with its ellipsis); the words around it stand.
// The drawn parts are hidden from assistive tech, which reads the whole phrase as one text instead
// (split spans would lose the space between the name and its words); `title` shows it on hover.
import clsx from 'clsx';

import { fromPhraseText, type FromPhrase } from '@/lib/board';

export function FromLine({ phrase, className }: { phrase: FromPhrase; className?: string }) {
  const text = fromPhraseText(phrase);
  return (
    <span title={text} className={clsx('flex min-w-0 max-w-full', className)}>
      <span className="sr-only">{text}</span>
      <span aria-hidden="true" className="flex min-w-0">
        {phrase.before && <span className="shrink-0 whitespace-pre">{phrase.before}</span>}
        <span data-live-from-who="" className="min-w-0 truncate">
          {phrase.who}
        </span>
        {phrase.after && <span className="shrink-0 whitespace-pre">{phrase.after}</span>}
      </span>
    </span>
  );
}
