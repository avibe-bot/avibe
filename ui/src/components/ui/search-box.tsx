import * as React from 'react';
import { Search, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { isComposingKey } from '@/lib/imeComposition';
import { cn } from '@/lib/utils';
import { Button } from './button';
import { Input } from './input';

export type SearchBoxSize = 'default' | 'sm';

export type SearchBoxProps = Omit<
  React.InputHTMLAttributes<HTMLInputElement>,
  'type' | 'size' | 'value' | 'defaultValue' | 'onChange'
> & {
  value: string;
  onValueChange: (value: string) => void;
  /** `default` (`h-9`) for pages and dialogs; `sm` (`h-8`) for popovers and compact toolbars. */
  size?: SearchBoxSize;
  /** Accessible label for the clear (`×`) button; defaults to `common.clear`. */
  clearLabel?: string;
  /** Optional custom clear handler; defaults to `onValueChange('')`. */
  onClear?: () => void;
  /** Clear the query on Escape when no IME composition is active. */
  clearOnEscape?: boolean;
  /** Optional shortcut hint badge rendered at the trailing edge (for example, `/`). */
  shortcut?: string;
  /** Optional trailing slot (for example, a loading spinner or result count). */
  trailing?: React.ReactNode;
};

/**
 * Unified IME-safe search box (ui/design: vault/page/default reference look).
 *
 * Keeps the displayed value in synchronous local state so React never overwrites
 * `input.value` during an active IME composition or while an async/URL-backed
 * setter (such as React Router's `setSearchParams` transition) is in flight.
 */
export const SearchBox = React.forwardRef<HTMLInputElement, SearchBoxProps>(
  (
    {
      value,
      onValueChange,
      size = 'default',
      clearLabel,
      onClear,
      clearOnEscape = false,
      shortcut,
      trailing,
      className,
      disabled,
      onCompositionStart,
      onCompositionEnd,
      onBlur,
      onKeyDown,
      ...props
    },
    forwardedRef,
  ) => {
    const { t } = useTranslation();
    const innerRef = React.useRef<HTMLInputElement | null>(null);
    const [draft, setDraft] = React.useState(value);
    const composingRef = React.useRef(false);
    const desiredRef = React.useRef(value);
    const pendingEmitsRef = React.useRef<string[]>([]);

    const setInputRef = React.useCallback(
      (node: HTMLInputElement | null) => {
        innerRef.current = node;
        if (typeof forwardedRef === 'function') forwardedRef(node);
        else if (forwardedRef) forwardedRef.current = node;
      },
      [forwardedRef],
    );

    const emitValue = React.useCallback(
      (next: string) => {
        desiredRef.current = next;
        if (next !== value && pendingEmitsRef.current.at(-1) !== next) {
          pendingEmitsRef.current.push(next);
        }
        onValueChange(next);
      },
      [onValueChange, value],
    );

    React.useEffect(() => {
      const pending = pendingEmitsRef.current;
      const matched = pending.indexOf(value);
      if (matched >= 0) {
        pending.splice(0, matched + 1);
        return;
      }
      if (value === desiredRef.current) {
        pending.length = 0;
        return;
      }
      pending.length = 0;
      composingRef.current = false;
      desiredRef.current = value;
      setDraft(value);
    }, [value]);

    const handleChange = (event: React.ChangeEvent<HTMLInputElement>) => {
      const next = event.target.value;
      setDraft(next);
      if (composingRef.current || (event.nativeEvent as InputEvent | undefined)?.isComposing) {
        return;
      }
      emitValue(next);
    };

    const handleCompositionStart = (event: React.CompositionEvent<HTMLInputElement>) => {
      composingRef.current = true;
      onCompositionStart?.(event);
    };

    const handleCompositionEnd = (event: React.CompositionEvent<HTMLInputElement>) => {
      composingRef.current = false;
      const next = event.currentTarget.value;
      setDraft(next);
      emitValue(next);
      onCompositionEnd?.(event);
    };

    const handleBlur = (event: React.FocusEvent<HTMLInputElement>) => {
      if (composingRef.current) {
        composingRef.current = false;
        const next = event.currentTarget.value;
        setDraft(next);
        emitValue(next);
      }
      onBlur?.(event);
    };

    const handleClear = () => {
      composingRef.current = false;
      desiredRef.current = '';
      setDraft('');
      if (onClear) {
        if (value !== '' && pendingEmitsRef.current.at(-1) !== '') {
          pendingEmitsRef.current.push('');
        }
        onClear();
      } else {
        emitValue('');
      }
    };

    const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
      if (clearOnEscape && event.key === 'Escape' && !composingRef.current && !isComposingKey(event)) {
        if (draft) handleClear();
      }
      onKeyDown?.(event);
    };

    return (
      <div
        onMouseDown={(event) => {
          if (disabled) return;
          if (event.target === event.currentTarget) {
            event.preventDefault();
            innerRef.current?.focus();
          }
        }}
        className={cn(
          'flex w-full shrink-0 items-center gap-2 rounded-md border border-field-edge bg-field text-foreground transition-colors',
          'hover:bg-field-hover focus-within:bg-field focus-within:ring-2 focus-within:ring-ring',
          disabled && 'cursor-not-allowed opacity-50 hover:bg-field',
          size === 'sm' ? 'h-8 min-h-8 px-2.5' : 'h-9 min-h-9 px-3',
          className,
        )}
      >
        <Search aria-hidden="true" className="pointer-events-none size-4 shrink-0 text-muted" />
        <Input
          ref={setInputRef}
          type="text"
          variant="bare"
          value={draft}
          disabled={disabled}
          onChange={handleChange}
          onCompositionStart={handleCompositionStart}
          onCompositionEnd={handleCompositionEnd}
          onBlur={handleBlur}
          onKeyDown={handleKeyDown}
          className="h-full min-w-0 flex-1 text-[13px] disabled:opacity-100"
          {...props}
        />
        {draft ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            disabled={disabled}
            onClick={() => {
              handleClear();
              innerRef.current?.focus();
            }}
            aria-label={clearLabel ?? t('common.clear')}
            className={cn(
              'shrink-0 text-muted hover:text-foreground',
              size === 'sm' ? 'size-6 -mr-1' : 'size-7 -mr-1',
            )}
          >
            <X className="size-3.5" />
          </Button>
        ) : null}
        {trailing ? <span className="flex shrink-0 items-center">{trailing}</span> : null}
        {shortcut ? (
          <kbd
            aria-hidden
            className="pointer-events-none shrink-0 rounded border border-edge px-1 text-xs text-muted shadow-elevation-0"
          >
            {shortcut}
          </kbd>
        ) : null}
      </div>
    );
  },
);
SearchBox.displayName = 'SearchBox';
