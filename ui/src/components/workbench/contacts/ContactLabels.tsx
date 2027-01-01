// His own words for those in 通讯录, people and partners alike: he gives one on a card, it shows on that one's
// row, and one of them narrows the list to those who carry it. A label is only a word on somebody: one that
// nobody carries any more is gone, so there is nothing to manage. Views only: what is kept and read is handed
// in (`useContactLabels`). ui/design: abilities/contact-labels/*
import { useState, type FormEvent } from 'react';
import { Check, Plus, X } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { CONTACT_LABEL_MAX_LENGTH } from '@/lib/contactLabels';
import { isComposingKey } from '@/lib/imeComposition';

import { sanitizeFriendNameInput } from './friendsModel';

/** A label wherever it only shows: quiet, the size of a row's small words. */
const SHOWN = 'inline-flex items-center rounded-full bg-field px-2 text-[11px] leading-5 text-muted';
/** A label one can press: in the row above the people, and in the sheet. Lit in mint while it is on. `onSheet`:
 *  it stands on a white sheet, where a white label would have no shape. */
const pressed = (on: boolean, onSheet = false) =>
  clsx(
    'press inline-flex shrink-0 items-center gap-1 rounded-full border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
    on
      ? 'border-mint/40 bg-mint/10 text-mint-ink'
      : onSheet
        ? 'border-transparent bg-field text-foreground hover:bg-wash'
        : 'border-edge bg-surface text-muted hover:text-foreground',
  );

/** On a list row, at the end of the name's line: as many of his labels for this one as fit there, each whole.
 *  The card has them all. They ask for no room and take what is left, so a name and what stands beside it are
 *  never cut short for a label, and a row without labels is the row it was. */
export function RowLabels({ labels }: { labels: readonly string[] }) {
  if (labels.length === 0) return null;
  return (
    <span data-row-labels="" className="flex h-5 min-w-0 grow basis-0 flex-wrap justify-end gap-1 overflow-hidden">
      {/* Something stands on the line already, so a label too wide for it goes to the next one, out of sight. */}
      <i aria-hidden="true" className="h-5 w-1" />
      {labels.map((label) => (
        <span key={label} className={clsx(SHOWN, 'shrink-0 whitespace-nowrap')}>{label}</span>
      ))}
    </span>
  );
}

/** Above the people: his labels, in the order he made them. One narrows the list to those who carry it; the
 *  same once more shows everybody again. Not drawn while he has given none. */
export function LabelStrip({ labels, selected, onSelect }: {
  labels: readonly string[];
  selected: string | null;
  onSelect: (label: string | null) => void;
}) {
  const { t } = useTranslation();
  if (labels.length === 0) return null;
  return (
    <div role="group" aria-label={t('contacts.labels.title')} data-label-strip="" className="-mx-1 flex items-center gap-1.5 overflow-x-auto px-1 py-0.5">
      {labels.map((label) => {
        const on = label === selected;
        return (
          <button key={label} type="button" aria-pressed={on} data-label={label} onClick={() => onSelect(on ? null : label)} className={clsx(pressed(on), 'h-7 px-2.5 text-xs')}>
            {label}
            {on ? <X aria-hidden="true" className="size-3" /> : null}
          </button>
        );
      })}
    </div>
  );
}

/** On a card, under the name: his labels for this one, and after them the way to give one. */
export function CardLabels({ labels, onEdit }: { labels: readonly string[]; onEdit?: () => void }) {
  const { t } = useTranslation();
  if (!onEdit && labels.length === 0) return null;
  return (
    <div data-card-labels="" className="mt-1 flex flex-wrap items-center gap-1">
      {labels.map((label) => (
        <span key={label} className={clsx(SHOWN, 'max-w-full')}>{label}</span>
      ))}
      {onEdit ? (
        // The finger's area is larger than the sign; the line keeps its height.
        <button
          type="button"
          data-card-labels-edit=""
          onClick={onEdit}
          aria-label={t('contacts.labels.title')}
          className="press relative inline-flex h-5 items-center gap-0.5 rounded-full border border-dashed border-border-strong px-1.5 text-[11px] leading-none text-muted transition-colors after:absolute after:-inset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Plus aria-hidden="true" className="size-3" />
          {labels.length === 0 ? t('contacts.labels.title') : null}
        </button>
      ) : null}
    </div>
  );
}

/** The sheet: every label he has, those of this one lit. A tap gives or takes at once, there is nothing to
 *  save. A new word is typed below and given with it. */
export function LabelsDialog({ open, onOpenChange, name, all, given, note, error, onChange }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Whom the labels are for. */
  name: string;
  all: readonly string[];
  given: readonly string[];
  /** Who can read them, where that has to be said (somebody outside). */
  note?: string;
  /** The last tap was not kept. */
  error?: string | null;
  onChange?: (label: string, on: boolean) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState('');
  // One he has just taken from the last who had it stays in reach, unlit, until he closes the sheet: nothing moves
  // under his finger, and a tap gives it back.
  const [seen, setSeen] = useState<readonly string[]>([]);
  const [wasOpen, setWasOpen] = useState(false);
  if (wasOpen !== open) {
    setWasOpen(open);
    setSeen(open ? all : []);
    if (open) setDraft('');
  } else if (open && all.some((label) => !seen.includes(label))) {
    setSeen([...seen, ...all.filter((label) => !seen.includes(label))]);
  }
  const add = (event: FormEvent) => {
    event.preventDefault();
    const word = draft.trim().replace(/\s+/g, ' '); // As it is kept.
    if (!word) return;
    // In other letters it is the one there is.
    const known = seen.find((label) => label.toLowerCase() === word.toLowerCase()) ?? word;
    if (!given.includes(known)) onChange?.(known, true);
    setDraft('');
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-sm" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t('contacts.labels.title')}</DialogTitle>
          <DialogDescription>{name}</DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-4">
          {seen.length > 0 ? (
            <div role="group" aria-label={t('contacts.labels.title')} className="flex flex-wrap gap-1.5">
              {seen.map((label) => {
                const on = given.includes(label);
                return (
                  <button key={label} type="button" aria-pressed={on} data-sheet-label={label} onClick={() => onChange?.(label, !on)} className={clsx(pressed(on, true), 'h-8 px-3 text-sm')}>
                    {on ? <Check aria-hidden="true" className="size-3.5" /> : null}
                    {label}
                  </button>
                );
              })}
            </div>
          ) : null}
          <form onSubmit={add} className="flex items-center gap-2">
            <Input
              value={draft}
              maxLength={CONTACT_LABEL_MAX_LENGTH}
              placeholder={t('contacts.labels.new')}
              aria-label={t('contacts.labels.new')}
              onChange={(event) => setDraft(sanitizeFriendNameInput(event.target.value))}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && isComposingKey(event)) event.preventDefault();
              }}
            />
            <Button type="submit" variant="secondary" size="sm" className="shrink-0" disabled={!draft.trim()}>
              {t('contacts.mailFriends.addButton')}
            </Button>
          </form>
          {error ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{error}</p> : null}
          {note ? <p className="text-xs leading-relaxed text-muted">{note}</p> : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}
