import type { ReactNode } from 'react';
import { ChevronRight, Clock, Eye } from 'lucide-react';
import { Link } from 'react-router-dom';

import { Badge } from '@/components/ui/badge';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { cn } from '@/lib/utils';
import type { WaitRowViewModel } from './waitsModel';

export function WaitGroupCard({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0',
        className,
      )}
    >
      {children}
    </div>
  );
}

export function WaitSectionTitle({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('flex h-8 items-center gap-2 px-1', className)}>
      <h2 className="min-w-0 truncate text-[13px] font-semibold text-muted">{children}</h2>
    </div>
  );
}

export function WaitFact({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="flex items-start gap-3 px-3.5 py-2.5">
      <span className="flex w-20 shrink-0 items-center pt-0.5 text-xs text-muted">{label}</span>
      <div className="min-w-0 flex-1 text-sm leading-relaxed text-foreground">{children}</div>
    </div>
  );
}

export function WaitValueRow({
  label,
  value,
  alert,
  to,
  onClick,
}: {
  label: string;
  value?: string;
  alert?: string;
  to?: string;
  onClick?: () => void;
}) {
  const inner = (
    <span className="flex min-h-12 w-full items-center gap-3 px-3.5 py-2.5 text-left">
      <span className="min-w-0 flex-1 truncate text-sm text-foreground">{label}</span>
      {alert ? <span className="shrink-0 text-sm text-destructive-ink">{alert}</span> : null}
      {value ? <span className="shrink-0 text-sm text-muted">{value}</span> : null}
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
    </span>
  );
  const interactive =
    'block w-full transition-colors hover:bg-foreground/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring';
  if (to) {
    return (
      <Link to={to} onClick={onClick} className={interactive}>
        {inner}
      </Link>
    );
  }
  if (onClick) {
    return (
      <button type="button" onClick={onClick} className={interactive}>
        {inner}
      </button>
    );
  }
  return inner;
}

export function WaitRowItem({
  row,
  kindLabel,
  commandLabel,
  selected = false,
  onSelect,
  actions,
}: {
  row: WaitRowViewModel;
  kindLabel: string;
  commandLabel?: string;
  selected?: boolean;
  onSelect: (kind: 'task' | 'watch', id: string) => void;
  /** What stands on the row under the pointer, on the computer. */
  actions?: ReactNode;
}) {
  const Icon = row.kind === 'task' ? Clock : Eye;
  const item = (
    <button
      type="button"
      onClick={() => onSelect(row.kind, row.id)}
      aria-current={selected ? 'true' : undefined}
      data-wait-row={row.key}
      className={cn(
        'flex w-full min-w-0 items-center gap-3 px-3.5 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
        actions && 'rounded-[inherit]',
        !actions && (selected ? 'card-row-selected' : 'hover:bg-foreground/[0.03]'),
      )}
    >
      <Icon aria-label={kindLabel} className="size-5 shrink-0 text-muted" />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-1.5">
          <span className="min-w-0 truncate text-sm text-foreground" title={row.title}>
            {row.title}
          </span>
          {row.isCommand && commandLabel ? (
            <Badge variant="secondary" className="shrink-0 font-mono text-[9px] uppercase">
              {commandLabel}
            </Badge>
          ) : null}
        </span>
        <span className={cn('truncate text-xs', row.problem ? 'text-destructive-ink' : 'text-muted')}>
          {row.subtitle}
        </span>
      </span>
      {row.owner.bot ? (
        <BotAvatar avatar={row.owner.bot.avatar} name={row.owner.label} size={24} inList />
      ) : null}
    </button>
  );
  if (!actions) return item;
  return (
    <div className={cn('group/row flex items-center transition-colors md:pr-3.5', selected ? 'card-row-selected' : 'hover:bg-foreground/[0.03]')}>
      {item}
      {actions}
    </div>
  );
}
