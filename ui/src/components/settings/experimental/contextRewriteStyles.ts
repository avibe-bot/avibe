// Shared visual token recipes for the Context Rewrite editor, matching the
// nodded desktop frames (ui/design: settings/context-rewrite-desktop/*).
import type { ContextBlockKind } from './contextRewriteApi';

export const CTX_GLASS_CARD =
  'rounded-xl border border-edge bg-surface/80 shadow-elevation-1 backdrop-blur-xl';

export const CTX_ROLE_TONE: Record<ContextBlockKind, { rail: string; text: string; chip: string }> = {
  system: {
    rail: 'bg-foreground/25',
    text: 'text-foreground/80',
    chip: 'border-edge bg-field text-foreground',
  },
  memo: {
    rail: 'bg-gold',
    text: 'text-gold-ink',
    chip: 'border-gold/35 bg-gold/10 text-gold-ink',
  },
  user: {
    rail: 'bg-mint',
    text: 'text-mint-ink',
    chip: 'border-mint/30 bg-mint-soft text-mint-ink',
  },
  assistant: {
    rail: 'bg-cyan',
    text: 'text-cyan-ink',
    chip: 'border-cyan/30 bg-cyan-soft text-cyan-ink',
  },
  tool: {
    rail: 'bg-violet',
    text: 'text-violet-ink',
    chip: 'border-violet/35 bg-violet-soft text-violet-ink',
  },
};
