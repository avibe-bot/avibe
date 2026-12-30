// Where a partner's chat message proposes adding somebody to Contacts (`metadata.mail_proposal`).
// Lazy-loaded like `SendLetterRow` so chats without proposals pay zero first-load bytes.
import { lazy, Suspense } from 'react';

interface MailProposalRowProps {
  proposalId: string;
  address: string;
  /** The message's own words, shown for non-owners, read-only views, or while loading. */
  line: string;
  readOnly?: boolean;
}

const Line = ({ line }: MailProposalRowProps) => <p className="px-1 text-sm leading-relaxed text-foreground">{line}</p>;
const Card = lazy(() => import('./MailProposalInChat').catch(() => ({ default: Line })));

export function MailProposalRow(props: MailProposalRowProps) {
  return (
    <Suspense fallback={<Line {...props} />}>
      <Card {...props} />
    </Suspense>
  );
}
