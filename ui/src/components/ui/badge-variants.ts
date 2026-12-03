// The Badge class recipe, kept beside the component rather than inside it: the
// chips that only need the classes (a Link, a native <span> in a table cell)
// import the recipe, and a component module stays exporting only components.
import { cva } from 'class-variance-authority';

export const badgeVariants = cva(
  'inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-[11px] font-semibold tracking-wide transition-colors focus:outline-none',
  {
    variants: {
      variant: {
        // Neutral chips are filled, not outlined (ui/design: system/elevation/edges).
        default: 'border border-edge bg-field text-foreground',
        secondary: 'border border-edge bg-field text-muted',
        outline: 'border border-edge bg-field text-foreground',
        success: 'border border-mint/40 bg-mint-soft text-mint-ink',
        warning: 'border border-gold/40 bg-gold/10 text-gold-ink',
        info: 'border border-cyan/40 bg-cyan-soft text-cyan-ink',
        destructive: 'border border-destructive/40 bg-destructive/10 text-destructive-ink',
        recommendation:
          'max-w-[140px] shrink-0 whitespace-normal rounded-full border px-[7px] py-0.5 text-center text-[10px] font-semibold leading-[1.2] tracking-normal',
        // Eyebrow — JetBrains Mono cyan w/ glow (ui/design: system/badges/all).
        eyebrow:
          'rounded-full border border-cyan/50 bg-cyan/[0.16] px-3 py-1.5 font-mono text-[11px] font-bold uppercase tracking-[0.14em] text-cyan-ink shadow-glow-md-cyan',
      },
    },
    defaultVariants: {
      variant: 'default',
    },
  }
);

// Keep the painted badge compact on every screen. On mobile, a transparent
// pseudo-element expands the native button's hit area without stretching its
// border/background or the surrounding layout. Consumers must leave room for it.
export const interactiveBadgeTriggerClassName =
  "relative cursor-pointer justify-center before:absolute before:left-1/2 before:top-1/2 before:h-full before:min-h-11 before:w-full before:min-w-11 before:-translate-x-1/2 before:-translate-y-1/2 before:content-[''] md:before:hidden";

// The same idea for a badge that lives INSIDE a sentence. An inline chip cannot
// claim 44px without taking taps from the words and chips around it - a citation
// run is separated by a single space, and a 44px box reaches into the prose lines
// above and below - so its hit area grows only into the space it actually owns:
// the line box, and half the gap to its neighbour. WCAG 2.2 SC 2.5.8 exempts
// exactly this case ("the target is in a sentence ... constrained by the
// line-height of non-target text"); a target that opens the WRONG source has no
// exemption.
export const inlineBadgeTriggerClassName =
  "relative cursor-pointer justify-center before:absolute before:inset-x-[-2px] before:inset-y-[-3px] before:content-[''] md:before:hidden";

// Shared inline layout for Session, Bot, and Agent mention chips.
// `align-middle` aligns the chip's vertical midpoint rather than synthesizing an
// `inline-flex` + `overflow: hidden` baseline (which differs across browsers and
// between text-only vs avatar chips). `leading-tight` (1.25 -> 13.75px at 11px)
// avoids clipping descenders inside `truncate` while keeping total height (~18px
// with `py-px` + 1px border) inside every prose line box (12px-20px & headings).
// `.vr-markdown .vr-mention-chip` in `src/index.css` pairs this with cap-middle
// optical centring against CJK and titlecase Latin glyphs.
export const inlineMentionChipClassName =
  'vr-mention-chip max-w-[min(16rem,100%)] py-px align-middle font-medium leading-tight';

// Mobile badge popovers sit below shell headers and must reserve the notch area
// in both their origin and their available height.
export const mobileHeaderPopoverClassName =
  'fixed inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] max-h-[calc(100dvh-5.5rem-env(safe-area-inset-top))] overflow-auto';
