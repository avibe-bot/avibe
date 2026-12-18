import * as React from 'react';
import { cn } from '@/lib/utils';

export interface SwitchProps extends Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'onChange'> {
  checked: boolean;
  onCheckedChange: (next: boolean) => void;
  /** ARIA label so screen readers can describe what the switch toggles. */
  label?: string;
  /**
   * Three proportional rail sizes on one shared geometry:
   * - `default`: 44x24 rail, 20x20 thumb, 20px travel
   * - `md`: 36x20 rail, 16x16 thumb, 16px travel (settings rows)
   * - `sm`: 28x16 rail, 12x12 thumb, 12px travel (dense rows, e.g. ⌘K footer, menu rows)
   */
  size?: SwitchSize;
}

const SIZES = {
  default: { rail: 'h-6 w-11 p-0.5', thumb: 'size-5', on: 'ml-5' },
  md: { rail: 'h-5 w-9 p-0.5', thumb: 'size-4', on: 'ml-4' },
  sm: { rail: 'h-4 w-7 p-0.5', thumb: 'size-3', on: 'ml-3' },
} as const;

export type SwitchSize = keyof typeof SIZES;

const railClass = (checked: boolean, size: SwitchSize) =>
  cn(
    'relative inline-flex shrink-0 items-center rounded-full transition-colors',
    SIZES[size].rail,
    checked ? 'bg-primary' : 'bg-border-strong',
  );

const Thumb: React.FC<{ checked: boolean; size: SwitchSize }> = ({ checked, size }) => (
  <span
    className={cn(
      // Explicit square thumb + items-center avoids macOS WKWebView's flexbox + aspect-ratio +
      // border-box padding bug (where an unsized stretched aspect-square child resolves against
      // the outer height and protrudes past the rail). Margin-based motion keeps the thumb on the
      // main layer instead of promoting a transform layer that drifts a pixel at fractional zoom.
      'block shrink-0 rounded-full bg-background shadow-elevation-1 transition-[margin]',
      SIZES[size].thumb,
      checked ? SIZES[size].on : 'ml-0',
    )}
  />
);

// ui/design: system/choices/all. 44x24 rail (default), 36x20 (md), 28x16 (sm), padding 2.
// Rail flips `--primary` (mint) ↔ `--border-strong`; thumb stays
// `--background` in both states so it reads white in light mode and dark
// surface in dark mode without a hardcoded fill color per side.
export const Switch = React.forwardRef<HTMLButtonElement, SwitchProps>(
  ({ className, checked, onCheckedChange, label, disabled, size = 'default', ...props }, ref) => (
    <button
      ref={ref}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onCheckedChange(!checked)}
      className={cn(
        railClass(checked, size),
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
        className,
      )}
      {...props}
    >
      <Thumb checked={checked} size={size} />
    </button>
  ),
);
Switch.displayName = 'Switch';

/** The switch's look alone, for a control that is itself the switch (a menu row
 *  with `role="switch"`): a button cannot hold another button. */
export const SwitchTrack: React.FC<{ checked: boolean; size?: SwitchSize; className?: string }> = ({
  checked,
  size = 'sm',
  className,
}) => (
  <span aria-hidden="true" className={cn(railClass(checked, size), className)}>
    <Thumb checked={checked} size={size} />
  </span>
);
