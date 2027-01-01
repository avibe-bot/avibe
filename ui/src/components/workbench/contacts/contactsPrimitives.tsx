// Shared presentational primitives for 通讯录 (Contacts), carrying over the classes
// from the approved kit (`ui/design/kit/abilities.tsx` & `kit/contacts.tsx`) without
// walk-through helpers.
import type { MouseEvent, ReactNode } from 'react';
import { ChevronRight, type LucideIcon } from 'lucide-react';
import clsx from 'clsx';

import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';

import { RowLabels } from './ContactLabels';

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
        'card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0',
        className,
      )}
    >
      {children}
    </div>
  );
}

/** The keyboard's ring on a row, inside the card's edge. */
const ROW_FOCUS = 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring';

/** The buttons of a card: beside the list (md and up) in the small size of 智能's panel. */
export const CARD_BUTTON = 'md:h-8 md:px-3 md:text-[12px]';

/** A row of the menu behind a card's ⋯, in the form the menus of a chat's head and of a Project's row have. */
export const CARD_MENU_ITEM = 'h-auto w-full justify-start gap-2 rounded px-2 py-2 text-left text-[13px] font-normal';

/** A row in the Contacts list (`Row` in kit/abilities.tsx): supports partners (link) and friends/sent/blocked (button). */
export function ContactsRow({
  lead,
  title,
  aside,
  line,
  subline,
  tone = 'default',
  mono = false,
  dim = false,
  hideChevron = false,
  selected = false,
  href,
  onSelect,
  onNavigate,
  dataHandle,
  labels,
}: {
  lead?: ReactNode;
  title: string;
  aside?: string;
  /** His labels for this one, at the end of the name's line. */
  labels?: readonly string[];
  line?: string | null;
  subline?: string | null;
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
    interactive && ROW_FOCUS,
    selected
      ? 'card-row-selected'
      : interactive
        ? 'hover:bg-surface-wash active:bg-surface-wash'
        : '',
  );
  const content = (
    <span className="contents" data-contact-handle={dataHandle}>
      {lead}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center">
          <span
            className={clsx(
              'min-w-0 shrink truncate font-semibold',
              mono ? 'font-mono text-sm' : 'text-base',
              dim ? 'text-muted' : 'text-foreground',
            )}
          >
            {title}
          </span>
          {aside ? (
            <span className="ml-2 max-w-[45%] shrink truncate text-xs text-muted">{aside}</span>
          ) : null}
          {labels?.length ? <RowLabels labels={labels} /> : null}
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
        {subline ? (
          <span className="truncate text-xs text-muted">{subline}</span>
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

/** A navigation door row: label on the left, the count on the right (`ValueRow` in kit/abilities.tsx). */
export function ContactsValueRow({
  icon: Icon,
  label,
  value,
  loading = false,
  selected = false,
  href,
  onClick,
  onNavigate,
  dataDoor,
}: {
  /** The sign of a door that stands above the list: on the axis of the faces below it, its word on the names'. */
  icon?: LucideIcon;
  label: string;
  value?: string;
  loading?: boolean;
  selected?: boolean;
  href?: string;
  onClick?: () => void;
  onNavigate?: (href: string) => void;
  dataDoor?: string;
}) {
  const rowClassName = clsx(
    'flex min-h-12 w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors',
    ROW_FOCUS,
    selected ? 'card-row-selected' : 'hover:bg-surface-wash active:bg-surface-wash',
  );
  const inner = (
    <>
      {Icon ? (
        <span aria-hidden="true" className="grid w-10 shrink-0 place-items-center text-mint-ink">
          <Icon className="size-5" />
        </span>
      ) : null}
      <span className="min-w-0 flex-1 text-sm text-foreground">{label}</span>
      {loading ? (
        <Skeleton className="h-3.5 w-8 shrink-0 rounded" />
      ) : (
        value ? <span className="shrink-0 text-sm text-muted">{value}</span> : null
      )}
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
    </>
  );

  if (!href) {
    return (
      <button
        type="button"
        data-contacts-door={dataDoor}
        aria-current={selected ? 'true' : undefined}
        onClick={onClick}
        className={rowClassName}
      >
        {inner}
      </button>
    );
  }

  return (
    <ContactsActionLink
      href={href}
      onNavigate={onNavigate}
      className={rowClassName}
    >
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
      className={clsx('flex min-h-11 w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash', ROW_FOCUS)}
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
