import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, Share, Sparkles, X } from 'lucide-react';

import { Popover, PopoverContent, PopoverTrigger } from './ui/popover';
import { Button } from './ui/button';

export const InstallHintPopover: React.FC<{
  initialCollapsed: boolean;
  onCollapse: () => void;
}> = ({ initialCollapsed, onCollapse }) => {
  const { t } = useTranslation();
  const [collapsed, setCollapsed] = useState(initialCollapsed);
  const [open, setOpen] = useState(false);

  const collapse = () => {
    setOpen(false);
    setCollapsed(true);
    onCollapse();
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      {collapsed ? (
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={t('installHint.cta')}
            className="relative size-7 shrink-0 hover:bg-transparent"
          >
            <span className="size-2.5 rounded-full bg-gold shadow-glow-dot-gold" />
            <span className="absolute inline-flex size-2.5 animate-ping rounded-full bg-gold/60" />
          </Button>
        </PopoverTrigger>
      ) : (
        <div className="inline-flex shrink-0 items-center gap-0.5">
          <PopoverTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 gap-1 rounded-full border-gold/40 bg-gold/[0.12] px-2.5 text-[11px] font-semibold text-gold-ink hover:bg-gold/20 hover:text-gold-ink"
            >
              <Sparkles className="size-3" />
              <span>{t('installHint.cta')}</span>
            </Button>
          </PopoverTrigger>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={collapse}
            aria-label={t('installHint.dismiss')}
            className="size-6 shrink-0 text-gold-ink/70 hover:bg-transparent hover:text-gold-ink"
          >
            <X className="size-3.5" />
          </Button>
        </div>
      )}

      <PopoverContent align="end" sideOffset={8} className="w-[18rem] border-gold/30">
        <div className="flex flex-col gap-2.5">
          <div className="flex items-center gap-2">
            <span className="grid size-7 shrink-0 place-items-center rounded-lg border border-gold/40 bg-gold/[0.12] text-gold-ink">
              <Sparkles className="size-3.5" />
            </span>
            <div className="text-[13px] font-semibold text-foreground">{t('installHint.title')}</div>
          </div>
          <p className="text-[12px] leading-relaxed text-muted">{t('installHint.body')}</p>
          <ol className="flex flex-col gap-1.5 rounded-lg border border-edge bg-foreground/[0.02] p-2.5 text-[12px] text-foreground shadow-elevation-0">
            <li className="flex items-center gap-2">
              <Share className="size-4 shrink-0 text-cyan-ink" />
              <span>{t('installHint.step1')}</span>
            </li>
            <li className="flex items-center gap-2">
              <Plus className="size-4 shrink-0 text-cyan-ink" />
              <span>{t('installHint.step2')}</span>
            </li>
          </ol>
        </div>
      </PopoverContent>
    </Popover>
  );
};
