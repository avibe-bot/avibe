import React, { useState } from 'react';
import { Check, Languages } from 'lucide-react';
import clsx from 'clsx';
import { useLanguageSelection } from '../lib/useLanguageSelection';
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover';

interface LanguageSwitcherProps {
  /** `label` is the compact square used by the settings shells; `icon-round` is
      the circular Languages button the onboarding header draws. Same menu, same
      state handling, same selection flow — only the trigger and the menu's
      frame differ. */
  variant?: 'label' | 'icon-round';
}

const shortLabel = (code: string) => (code === 'zh' ? '中' : code.slice(0, 2).toUpperCase());

/** The menu is a popover: it finds its own place on the screen, also from a corner of a phone's sheet.
 *  Modal, so the tap that closes it does nothing else: beside it lies the sheet's own backdrop. */
export const LanguageSwitcher: React.FC<LanguageSwitcherProps> = ({ variant = 'label' }) => {
  const { languages, current: currentLang, select } = useLanguageSelection();
  const [isOpen, setIsOpen] = useState(false);

  const handleSelect = async (code: string) => {
    setIsOpen(false);
    await select(code);
  };

  const round = variant === 'icon-round';
  return (
    <Popover modal open={isOpen} onOpenChange={setIsOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={currentLang.label}
          title={currentLang.label}
          aria-haspopup="listbox"
          className={round
            ? 'onboarding-language-button'
            : 'inline-flex h-8 w-8 items-center justify-center rounded-md border border-edge text-[11px] font-semibold text-muted transition hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring bg-field hover:bg-field-hover active:bg-field-hover'}
        >
          {round ? <Languages size={22} /> : shortLabel(currentLang.code)}
        </button>
      </PopoverTrigger>
      <PopoverContent
        role="listbox"
        aria-label={currentLang.label}
        align="end"
        sideOffset={8}
        collisionPadding={8}
        // Above the phone's 更多 sheet (z-60), which is not a Radix layer of its own.
        className={clsx('z-[70] w-auto', round
          ? 'onboarding-language-menu p-1.5'
          : 'min-w-[10rem] rounded-lg p-0 py-1 text-popover-foreground')}
      >
        {languages.map((lang) => {
          const active = lang.code === currentLang.code;
          return (
            <button
              key={lang.code}
              type="button"
              role="option"
              aria-selected={active}
              onClick={() => handleSelect(lang.code)}
              className={clsx(
                // `--surface-2` is white on a light theme, which is also the menu's own
                // surface: a row highlighted with it reads as no highlight at all.
                'flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm transition-colors hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
                active ? 'bg-mint-soft text-foreground' : 'text-muted'
              )}
            >
              <span>{lang.label}</span>
              {active && <Check size={14} className="text-mint-ink" />}
            </button>
          );
        })}
      </PopoverContent>
    </Popover>
  );
};
