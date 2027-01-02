import React from 'react';
import clsx from 'clsx';
import { Input } from '../ui/input';
import { Select } from '../ui/select';
import { Switch } from '../ui/switch';

type SettingsPanelProps = {
  title?: React.ReactNode;
  headingId?: string;
  headingRef?: React.Ref<HTMLHeadingElement>;
  headingTabIndex?: number;
  description?: React.ReactNode;
  /** When true on the `panel` variant, `title` and `actions` share one row and `description` spans the full panel width directly below them. */
  descriptionFullWidth?: boolean;
  actions?: React.ReactNode;
  children?: React.ReactNode;
  className?: string;
  /**
   * `panel` (default) is the machine-management section: a header ruled off from
   * a list of rows. `preference` is the quieter single-preference card used by
   * ordinary Settings (ui/design: settings/general/default) — one 22px pad and no internal
   * divider, because its header and its control are one statement.
   */
  variant?: 'panel' | 'preference';
};

// ui/design: settings/service/default, settings/messaging/default.
// cornerRadius 12, fill --background, stroke --border 1px,
// header padding [16, 20] with bottom border, rows padding [12, 20].
export const SettingsPanel: React.FC<SettingsPanelProps> = ({
  title,
  headingId,
  headingRef,
  headingTabIndex,
  description,
  descriptionFullWidth = false,
  actions,
  children,
  className,
  variant = 'panel',
}) => {
  const headingClassName = clsx(
    'text-[14px] font-semibold text-foreground',
    descriptionFullWidth && variant === 'panel' && 'min-w-0',
    headingTabIndex !== undefined && 'rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1',
  );
  const header = (title || description || actions) && (
    variant === 'panel' && descriptionFullWidth ? (
      <div className="flex flex-col gap-1 border-b border-border px-5 py-4">
        {(title || actions) && (
          <div className="flex items-center justify-between gap-4">
            {title && (
              <h2 id={headingId} ref={headingRef} tabIndex={headingTabIndex} className={headingClassName}>
                {title}
              </h2>
            )}
            {actions && <div className="shrink-0">{actions}</div>}
          </div>
        )}
        {description && (
          <p className="text-[12px] leading-relaxed text-muted">{description}</p>
        )}
      </div>
    ) : (
      <div
        className={clsx(
          'flex justify-between',
          variant === 'preference'
            // The source has no narrow frame, so this is an implementation
            // decision: on a phone a 190-wide control beside the description
            // leaves the text a column barely wider than one word, so the control
            // drops under the label instead of squeezing it.
            ? 'flex-col items-start gap-3 sm:flex-row sm:items-center sm:gap-[18px]'
            : 'items-start gap-4 border-b border-border px-5 py-4'
        )}
      >
        <div className="flex min-w-0 flex-col gap-1">
          {title && (
            <h2 id={headingId} ref={headingRef} tabIndex={headingTabIndex} className={headingClassName}>
              {title}
            </h2>
          )}
          {description && (
            <p className="max-w-2xl text-[12px] leading-relaxed text-muted">{description}</p>
          )}
        </div>
        {actions && <div className="shrink-0">{actions}</div>}
      </div>
    )
  );

  // radius 12 (`rounded-lg` here), not the 16 the `panel` variant renders:
  // le5QU and Q8zxF1 both draw this card at 12.
  //
  // A card is one concept across Settings: one step above the page (`bg-surface`)
  // with the resting edge in place of a grey line (ui/design:
  // settings/general/default).
  if (variant === 'preference') {
    return (
      <section className={clsx('rounded-lg border border-edge bg-surface shadow-elevation-0', className)}>
        <div className="flex flex-col gap-5 p-[22px]">
          {header}
          {children}
        </div>
      </section>
    );
  }

  return (
    <section
      className={clsx(
        'flex flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0',
        className
      )}
    >
      {header}
      {children}
    </section>
  );
};

type SettingsRowProps = {
  title: React.ReactNode;
  description?: React.ReactNode;
  meta?: React.ReactNode;
  control?: React.ReactNode;
  /** Keep a compact control (e.g. an icon button) beside the text even on narrow viewports. */
  inlineControl?: boolean;
  tone?: 'default' | 'success' | 'warning' | 'info';
};

export const SettingsRow: React.FC<SettingsRowProps> = ({
  title,
  description,
  meta,
  control,
  inlineControl = false,
  tone = 'default',
}) => (
  <div
    className={clsx(
      'flex gap-3 border-b border-border px-5 py-3 last:border-b-0',
      inlineControl
        ? 'flex-row items-center justify-between'
        : 'flex-col md:flex-row md:items-center md:justify-between',
      tone === 'success' && 'bg-mint/[0.05]',
      tone === 'warning' && 'bg-gold/[0.06]',
      tone === 'info' && 'bg-cyan/[0.06]'
    )}
  >
    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
      <div className="text-[13px] font-medium text-foreground">{title}</div>
      {description && (
        <div className="max-w-2xl text-[11px] leading-relaxed text-muted">{description}</div>
      )}
      {meta && <div className="break-words font-mono text-[10px] text-muted [overflow-wrap:anywhere]">{meta}</div>}
    </div>
    {control && <div className="shrink-0">{control}</div>}
  </div>
);

// Dense settings text field — the unified field surface (Input) at 12px.
export const CompactField: React.FC<React.InputHTMLAttributes<HTMLInputElement>> = ({
  className,
  ...props
}) => <Input className={clsx('text-[12px]', className)} {...props} />;

// Dense settings dropdown — the unified Select at 12px. The caller's className
// sizes the WRAPPER (width/margins), not the inner <select>, so layout classes
// like w-full / md:max-w-* / min-w-* / mt-1 size the control box and keep the
// absolutely-positioned chevron aligned.
export const CompactSelect: React.FC<React.SelectHTMLAttributes<HTMLSelectElement>> = ({
  className,
  ...props
}) => <Select className="text-[12px]" wrapperClassName={className} {...props} />;

// ui/design: settings/messaging/default & system/choices/all.
// `settings` delegates directly to the shared `Switch` primitive at `size="md"`
// (36×20 rail, 16×16 thumb, `--primary` mint on / `--border-strong` off).
interface ToggleSwitchProps {
  enabled: boolean;
  onClick: () => void;
  disabled?: boolean;
  label?: string;
  /** `settings` is the shared `md` switch the settings rows use; `onboarding` is
      the larger themed switch the setup cards draw in the identity header's
      trailing slot — same role, ARIA state, thumb motion and disabled behaviour,
      different geometry and palette, owned by `onboarding.css` through the
      managed `--switch-onboarding-*` tokens. */
  variant?: 'settings' | 'onboarding';
}

export const ToggleSwitch: React.FC<ToggleSwitchProps> = ({
  enabled,
  onClick,
  disabled,
  label,
  variant = 'settings',
}) => {
  if (variant === 'onboarding') {
    return (
      <button
        type="button"
        role="switch"
        aria-checked={enabled}
        aria-label={label}
        disabled={disabled}
        onClick={onClick}
        className="onboarding-enable-switch"
      >
        <span />
      </button>
    );
  }

  return (
    <Switch
      size="md"
      checked={enabled}
      onCheckedChange={() => onClick()}
      disabled={disabled}
      label={label}
    />
  );
};

type SettingsResourceRowProps = {
  icon: React.ComponentType<{ size?: number; className?: string }>;
  tileClassName: string;
  iconClassName: string;
  title: React.ReactNode;
  badges?: React.ReactNode;
  detail?: React.ReactNode;
  actions?: React.ReactNode;
  footer?: React.ReactNode;
  className?: string;
};

// Shared "managed resource" card: lead icon tile + title (+ inline badges) +
// detail line, with a right-aligned action cluster (ui/design:
// settings/dependencies/default); used by both the Backends and Dependencies
// settings pages so the row shell stays one concept in one home.
export const SettingsResourceRow: React.FC<SettingsResourceRowProps> = ({
  icon: Icon,
  tileClassName,
  iconClassName,
  title,
  badges,
  detail,
  actions,
  footer,
  className,
}) => (
  <div
    className={clsx(
      'flex flex-col gap-4 rounded-xl border border-edge bg-surface px-5 py-4 transition-colors shadow-elevation-0',
      footer ? 'md:grid md:grid-cols-[minmax(0,1fr)_auto] md:items-center' : 'md:flex-row md:items-center',
      className
    )}
  >
    <div className="flex min-w-0 flex-1 items-center gap-4">
      <div className={clsx('flex size-11 shrink-0 items-center justify-center rounded-[10px]', tileClassName)}>
        <Icon size={22} className={iconClassName} />
      </div>
      <div className="flex min-w-0 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[15px] font-semibold text-foreground">{title}</span>
          {badges}
        </div>
        {detail && <p className="text-[12px] leading-snug text-muted">{detail}</p>}
      </div>
    </div>
    {actions && <div className="flex flex-wrap items-center gap-3 md:shrink-0 md:justify-end">{actions}</div>}
    {footer && <div className="md:col-span-2">{footer}</div>}
  </div>
);
