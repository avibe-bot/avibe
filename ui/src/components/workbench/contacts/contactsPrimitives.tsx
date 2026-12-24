// Shared presentational primitives for 通讯录 (Contacts), carrying over the classes
// from the approved kit (`ui/design/kit/abilities.tsx` & `kit/contacts.tsx`) without
// walk-through helpers.
import type { MouseEvent, ReactNode } from 'react';
import { ChevronRight } from 'lucide-react';
import clsx from 'clsx';

import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';

/** Anchor that delegates plain left-clicks to SPA navigation while preserving real `href` semantics. */
export function ContactsActionLink({
  href,
  onNavigate,
  onClick,
  className,
  children,
  'aria-current': ariaCurrent,
  'aria-label': ariaLabel,
}: {
  href: string;
  onNavigate?: (href: string) => void;
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
  className?: string;
  children: ReactNode;
  'aria-current'?: 'page' | 'true' | undefined;
  'aria-label'?: string;
}) {
  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(event);
    if (
      event.defaultPrevented ||
      !onNavigate ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey ||
      event.button !== 0
    ) {
      return;
    }
    event.preventDefault();
    onNavigate(href);
  };

  return (
    <a
      href={href}
      onClick={handleClick}
      aria-current={ariaCurrent}
      aria-label={ariaLabel}
      className={className}
    >
      {children}
    </a>
  );
}

/** Grouped card container with hairline dividers (`Group` in kit/abilities.tsx). */
export function ContactsGroup({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={clsx(
        'divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0',
        className,
      )}
    >
      {children}
    </div>
  );
}

/**
 * Displays an address (`local@avibe`) so the local name half truncates first and the
 * verified `@avibe` half is never cut off on narrow viewports.
 */
export function SplitAddress({
  address,
  className,
}: {
  address: string;
  className?: string;
}) {
  const at = address.lastIndexOf('@');
  if (at <= 0 || at === address.length - 1) {
    return <span className={clsx('min-w-0 truncate font-mono', className)}>{address}</span>;
  }
  const local = address.slice(0, at);
  const host = address.slice(at);
  return (
    <span className={clsx('flex min-w-0 items-baseline font-mono', className)} title={address}>
      <span className="min-w-0 truncate">{local}</span>
      <span className="shrink-0">{host}</span>
    </span>
  );
}

/** A row in the Contacts list (`Row` in kit/abilities.tsx): supports partners (link) and friends/sent/blocked (button). */
export function ContactsRow({
  lead,
  title,
  aside,
  line,
  tone = 'default',
  mono = false,
  dim = false,
  hideChevron = false,
  selected = false,
  href,
  onSelect,
  onNavigate,
  dataHandle,
}: {
  lead?: ReactNode;
  title: string;
  aside?: string;
  line?: string | null;
  tone?: 'default' | 'warning' | 'failed';
  mono?: boolean;
  dim?: boolean;
  hideChevron?: boolean;
  selected?: boolean;
  href?: string;
  onSelect?: () => void;
  onNavigate?: (href: string) => void;
  dataHandle?: string;
}) {
  const interactive = Boolean(href || onSelect);
  const rowClassName = clsx(
    'relative flex w-full items-center gap-3 px-3.5 py-3 text-left transition-colors',
    selected
      ? 'session-row-selected'
      : interactive
        ? 'hover:bg-surface-wash active:bg-surface-wash'
        : '',
  );
  const content = (
    <span className="contents" data-contact-handle={dataHandle}>
      {lead}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-1.5">
          <span
            className={clsx(
              'min-w-0 flex-1 truncate font-semibold',
              mono ? 'font-mono text-sm' : 'text-base',
              dim ? 'text-muted' : 'text-foreground',
            )}
          >
            {title}
          </span>
          {aside ? (
            <span className="ml-0.5 max-w-[45%] shrink truncate text-xs text-muted">{aside}</span>
          ) : null}
        </span>
        {line ? (
          <span
            className={clsx(
              'truncate text-xs',
              tone === 'failed'
                ? 'text-destructive-ink'
                : tone === 'warning'
                  ? 'text-gold-ink'
                  : 'text-muted',
            )}
          >
            {line}
          </span>
        ) : null}
      </span>
      {hideChevron ? null : (
        <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
      )}
    </span>
  );

  if (!href) {
    if (!onSelect) {
      return <div className={rowClassName}>{content}</div>;
    }
    return (
      <button
        type="button"
        aria-current={selected ? 'true' : undefined}
        onClick={onSelect}
        className={rowClassName}
      >
        {content}
      </button>
    );
  }

  return (
    <ContactsActionLink
      href={href}
      aria-current={selected ? 'true' : undefined}
      onClick={(event) => {
        if (
          !onSelect ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey ||
          event.button !== 0
        ) {
          return;
        }
        event.preventDefault();
        onSelect();
      }}
      onNavigate={onSelect ? undefined : onNavigate}
      className={rowClassName}
    >
      {content}
    </ContactsActionLink>
  );
}

/** A navigation door row: label on the left, optional alert + count on the right (`ValueRow` in kit/abilities.tsx). */
export function ContactsValueRow({
  label,
  value,
  alert,
  loading = false,
  selected = false,
  href,
  onClick,
  onNavigate,
}: {
  label: string;
  value?: string;
  alert?: string;
  loading?: boolean;
  selected?: boolean;
  href?: string;
  onClick?: () => void;
  onNavigate?: (href: string) => void;
}) {
  const rowClassName = clsx(
    'flex min-h-12 w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors',
    selected ? 'session-row-selected' : 'hover:bg-surface-wash active:bg-surface-wash',
  );
  const inner = (
    <>
      <span className="min-w-0 flex-1 text-sm text-foreground">{label}</span>
      {loading ? (
        <Skeleton className="h-3.5 w-8 shrink-0 rounded" />
      ) : (
        <>
          {alert ? <span className="shrink-0 text-sm text-destructive-ink">{alert}</span> : null}
          {value ? <span className="shrink-0 text-sm text-muted">{value}</span> : null}
        </>
      )}
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
    </>
  );

  if (!href) {
    return (
      <button
        type="button"
        aria-current={selected ? 'true' : undefined}
        onClick={onClick}
        className={rowClassName}
      >
        {inner}
      </button>
    );
  }

  return (
    <ContactsActionLink href={href} onNavigate={onNavigate} className={rowClassName}>
      {inner}
    </ContactsActionLink>
  );
}

/** Trailing "All N" row inside a grouped card (`More` in kit/abilities.tsx). */
export function ContactsMoreRow({
  children,
  href,
  onNavigate,
}: {
  children: ReactNode;
  href: string;
  onNavigate?: (href: string) => void;
}) {
  return (
    <ContactsActionLink
      href={href}
      onNavigate={onNavigate}
      className="flex min-h-11 w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash"
    >
      <span className="min-w-0 flex-1 text-sm text-muted">{children}</span>
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
    </ContactsActionLink>
  );
}

/** First-load skeleton for the partners list. */
export function ContactsListSkeleton({ rows = 4, label }: { rows?: number; label: string }) {
  const widths = ['w-28', 'w-24', 'w-32', 'w-20'];
  const lineWidths = ['w-[72%]', 'w-[56%]', 'w-[66%]', 'w-[48%]'];
  return (
    <SkeletonShimmer label={label}>
      <ContactsGroup>
        {Array.from({ length: rows }, (_, index) => (
          <div key={index} className="flex items-center gap-3 px-3.5 py-3">
            <Skeleton className="size-10 shrink-0 rounded-full" />
            <div className="flex min-w-0 flex-1 flex-col gap-1.5">
              <Skeleton className={clsx('h-4 rounded', widths[index % widths.length])} />
              <Skeleton className={clsx('h-3 rounded', lineWidths[index % lineWidths.length])} />
            </div>
          </div>
        ))}
      </ContactsGroup>
    </SkeletonShimmer>
  );
}

/** Skeleton for the partner card body while its first read is in flight. */
export function PartnerCardBodySkeleton({ label }: { label: string }) {
  return (
    <SkeletonShimmer label={label} className="flex flex-col gap-4">
      <div className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
        <Skeleton className="h-4 w-[88%] rounded" />
        <Skeleton className="h-4 w-[64%] rounded" />
        <Skeleton className="mt-1 h-3 w-28 rounded" />
      </div>
      <div className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
        <Skeleton className="h-3.5 w-[72%] rounded" />
        <Skeleton className="h-3 w-36 rounded" />
      </div>
    </SkeletonShimmer>
  );
}
