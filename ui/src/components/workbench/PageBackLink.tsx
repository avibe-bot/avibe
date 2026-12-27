import { ChevronLeft } from 'lucide-react';
import { Link } from 'react-router-dom';

/** The line above the title of a page behind another: ‹ and the page above it. A link to that page, never "the last
 *  page", so a reload or an opened address leads the same way (ui/design: abilities/second-pages). */
export function PageBackLink({ to, children }: { to: string; children: string }) {
  return (
    <Link
      to={to}
      data-page-back=""
      className="-ml-1.5 inline-flex min-w-0 max-w-full items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span className="min-w-0 truncate">{children}</span>
    </Link>
  );
}
