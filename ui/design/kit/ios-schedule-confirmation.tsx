// Native iOS SwiftUI bottom sheet stand-in for system-schedule confirmation (alarm / reminder).
// Approved by the owner on 2026-12-07; implemented in ios/Avibe/RootView.swift.
// Static only: no handlers, no effects, tokens from ui/src/index.css only.
import type { ReactNode } from 'react';
import { AlarmClock, CheckSquare, Clock } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

export type ScheduleKind = 'alarm' | 'reminder';

export interface ScheduleSheetProps {
  kind: ScheduleKind;
  title: string;
  time: string;
  dateLabel: string;
  instanceName: string;
  crossTimezoneLabel?: string;
}

/** Underlying phone screen scaled and dimmed like a native iOS sheet presentation. */
export function DimmedUnderlying({ children, scaled = false }: { children: ReactNode; scaled?: boolean }) {
  return (
    <div className="relative h-full overflow-hidden bg-surface-3">
      <div className={cn('h-full overflow-hidden transform-gpu', scaled && 'origin-top scale-95 rounded-3xl opacity-80')}>
        {children}
      </div>
      <div aria-hidden="true" className="pointer-events-none absolute inset-0 z-10 bg-foreground/25" />
    </div>
  );
}

/** Compact native iOS bottom sheet stand-in matching RootView.swift SystemScheduleConfirmationOverlay. */
export function ScheduleConfirmSheet({
  kind,
  title,
  time,
  dateLabel,
  instanceName,
  crossTimezoneLabel,
  underneath,
}: ScheduleSheetProps & { underneath: ReactNode }) {
  const isAlarm = kind === 'alarm';
  const Icon = isAlarm ? AlarmClock : CheckSquare;
  const iconTone = isAlarm ? 'bg-gold/15 text-gold-ink' : 'bg-cyan/15 text-cyan-ink';

  return (
    <div className="relative h-full">
      <DimmedUnderlying scaled>{underneath}</DimmedUnderlying>
      <section
        aria-modal="true"
        className="absolute inset-x-0 bottom-0 z-20 flex flex-col rounded-t-3xl border-t border-edge bg-background px-5 pt-2.5 pb-[calc(env(safe-area-inset-bottom)+1rem)] text-foreground shadow-elevation-3-up"
      >
        <span aria-hidden="true" className="mx-auto mb-3.5 h-1.5 w-10 shrink-0 rounded-full bg-muted/40" />

        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <span className={cn('flex size-8 shrink-0 items-center justify-center rounded-lg', iconTone)}>
              <Icon className="size-4" />
            </span>
            <span className="text-sm font-semibold text-foreground">
              {isAlarm ? '创建闹钟' : '添加提醒事项'}
            </span>
          </div>
          <Button variant="ghost" size="sm" className="h-7 rounded-full px-2.5 text-xs text-muted">
            稍后
          </Button>
        </div>

        <div className="mt-5 flex items-end justify-between gap-3">
          <div>
            <div className="tabular-nums text-[44px] font-bold leading-none tracking-tight text-foreground">
              {time}
            </div>
            <div className="mt-2 text-sm font-medium text-muted">{dateLabel}</div>
          </div>
          {crossTimezoneLabel ? (
            <Badge variant="warning" className="mb-1 gap-1">
              <Clock className="size-3" />
              {crossTimezoneLabel}
            </Badge>
          ) : null}
        </div>

        <div className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5">
          <div className="text-[15px] font-semibold leading-snug text-foreground">{title}</div>
          <div className="mt-1.5 flex items-center gap-1.5 text-xs text-muted">
            <span className="size-1.5 shrink-0 rounded-full bg-primary" aria-hidden="true" />
            <span>来自 {instanceName}</span>
          </div>
        </div>

        <p className="mt-3 text-xs leading-relaxed text-muted">
          {isAlarm ? '创建后由 iOS 时钟控制响铃与显示。' : '创建后由 iOS“提醒事项”管理。'}
        </p>

        <div className="mt-4 grid grid-cols-[1fr_2fr] gap-2.5">
          <Button variant="secondary" size="lg" className="w-full rounded-xl">
            拒绝
          </Button>
          <Button variant="brand" size="lg" className="w-full rounded-xl">
            {isAlarm ? '创建闹钟' : '添加提醒'}
          </Button>
        </div>
      </section>
    </div>
  );
}
