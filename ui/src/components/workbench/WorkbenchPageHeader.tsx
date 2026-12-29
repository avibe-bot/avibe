import type { ReactNode, Ref } from 'react';
import clsx from 'clsx';

type Accent = 'mint' | 'cyan' | 'violet' | 'gold';

// Accent-driven icon-box surface. The mint variant is the canonical workbench
// page header (Agents, Skills); cyan/violet/gold are available for siblings.
const ACCENT_BOX: Record<Accent, string> = {
  mint: 'border-mint/40 bg-mint-soft text-mint-ink shadow-decor-sm-mint',
  cyan: 'border-cyan/40 bg-cyan-soft text-cyan-ink shadow-decor-sm-cyan',
  violet: 'border-violet/40 bg-violet-soft text-violet-ink shadow-decor-sm-violet',
  gold: 'border-gold/40 bg-gold/[0.12] text-gold-ink shadow-decor-sm-gold',
};

export interface WorkbenchPageHeaderProps {
  icon: ReactNode;
  title: string;
  subtitle?: string;
  accent?: Accent;
  /** Right-aligned actions (buttons). */
  actions?: ReactNode;
  /** Move a dense action group below the title on narrow mobile screens. */
  stackActionsOnMobile?: boolean;
  /** Optional ref on the `<h1>` heading for programmatic focus restoration. */
  headingRef?: Ref<HTMLHeadingElement>;
  /** Optional ARIA role on the subtitle line (for example `"status"` for live result counts). */
  subtitleRole?: 'status';
}

/**
 * Shared workbench page header: a 40px accent icon-box + title + subtitle +
 * optional right-aligned actions (ui/design: agents/agents-page/definitions; the
 * Agents / Skills page headers are identical bar the icon + copy). Extracted so capability pages
 * reuse one header instead of re-rolling the markup.
 */
export function WorkbenchPageHeader({
  icon,
  title,
  subtitle,
  accent = 'mint',
  actions,
  stackActionsOnMobile = false,
  headingRef,
  subtitleRole,
}: WorkbenchPageHeaderProps) {
  return (
    <div className={clsx('flex items-center gap-4', stackActionsOnMobile && 'flex-wrap')}>
      <div
        className={clsx(
          // Below 360 px the title and the actions need the room; the open tab above shows the same icon.
          'flex size-10 shrink-0 items-center justify-center rounded-[10px] border max-[359px]:hidden',
          ACCENT_BOX[accent],
        )}
      >
        {icon}
      </div>
      <div className="flex min-w-0 flex-1 flex-col">
        <h1 ref={headingRef} tabIndex={headingRef ? -1 : undefined} className="text-[24px] font-bold text-foreground outline-none">{title}</h1>
        {subtitle || subtitleRole ? (
          <p role={subtitleRole} className="min-h-[1.05rem] text-[12px] leading-snug text-muted tabular-nums">
            {subtitle ?? ''}
          </p>
        ) : null}
      </div>
      {actions ? (
        <div
          className={clsx(
            'flex shrink-0 items-center gap-2',
            stackActionsOnMobile && 'w-full min-w-0 flex-wrap justify-end sm:w-auto sm:flex-nowrap',
          )}
        >
          {actions}
        </div>
      ) : null}
    </div>
  );
}
