// Modal/bottom-sheet dialogs for a partner's mailbox.
// Uses the product's `Dialog` primitive (centered modal on desktop, draggable
// bottom sheet on phones), `Input`, `Switch`, `Button`, and tokens only —
// no accent bars, no lasting halos.
// Each sheet mounts a keyed inner body only while open, so transient form state
// resets cleanly on open/close or target change without synchronous setState in effects.
import {
  type FormEvent,
  type KeyboardEvent,
  type MouseEvent,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { isComposingKey } from '@/lib/imeComposition';
import { cn, copyTextToClipboard } from '@/lib/utils';

import {
  formatFullAddress,
  formatMailboxHeldUntil,
  MAILBOX_NAME_MAX_LENGTH,
  MAILBOX_NOTE_MAX_LENGTH,
  PAIR_AVIBE_HREF,
  RENAME_AVIBE_HREF,
  selectElementText,
  validateMailboxName,
  type MailboxRefusal,
  type PartnerMailboxName,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';
import type { MailboxActionResult } from './usePartnerMailbox';

const SHEET_COPY_FEEDBACK_MS = 2000;

function SheetLink({
  href,
  onNavigate,
  className,
  children,
}: {
  href: string;
  onNavigate?: (href: string) => void;
  className?: string;
  children: React.ReactNode;
}) {
  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (
      event.defaultPrevented
      || !onNavigate
      || event.metaKey
      || event.ctrlKey
      || event.shiftKey
      || event.altKey
      || event.button !== 0
    ) {
      return;
    }
    event.preventDefault();
    onNavigate(href);
  };

  return (
    <a href={href} onClick={handleClick} className={className}>
      {children}
    </a>
  );
}

function formatNameProblem(
  refusal: Extract<
    MailboxRefusal,
    { error: 'name_invalid' | 'name_reserved' | 'name_taken' | 'name_kept' }
  >,
  resolveBotName: (handle: string) => string,
  t: ReturnType<typeof useTranslation>['t'],
  language: string,
): string {
  switch (refusal.error) {
    case 'name_invalid':
      if (refusal.rule === 'length') return t('letters.mailbox.nameError.length');
      if (refusal.rule === 'hyphen') return t('letters.mailbox.nameError.hyphen');
      return t('letters.mailbox.nameError.chars');
    case 'name_reserved':
      return t('letters.mailbox.nameError.reserved');
    case 'name_taken':
      return t('letters.mailbox.nameError.taken', { bot: resolveBotName(refusal.bot) });
    case 'name_kept':
      return t('letters.mailbox.nameError.kept', {
        bot: resolveBotName(refusal.bot),
        date: formatMailboxHeldUntil(refusal.until, language),
      });
  }
}

function isNameRefusal(
  refusal: MailboxRefusal | null,
): refusal is Extract<
  MailboxRefusal,
  { error: 'name_invalid' | 'name_reserved' | 'name_taken' | 'name_kept' }
> {
  return (
    refusal !== null
    && (refusal.error === 'name_invalid'
      || refusal.error === 'name_reserved'
      || refusal.error === 'name_taken'
      || refusal.error === 'name_kept')
  );
}

function preventComposingEnter(event: KeyboardEvent<HTMLInputElement>): void {
  if (event.key === 'Enter' && isComposingKey(event)) {
    event.preventDefault();
  }
}

type AvibeBlockReason = 'not_paired' | 'pair_again' | 'not_offered' | null;

interface RefusalRecord {
  refusal: MailboxRefusal;
  atSnapshot: PartnerMailboxesSnapshot | null;
}

// ----- Open mailbox sheet -----

export interface OpenMailboxSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  bot: string;
  partnerName: string;
  snapshot: PartnerMailboxesSnapshot | null;
  first: boolean;
  resolveBotName: (handle: string) => string;
  suggestName: (signal?: AbortSignal) => Promise<string | null>;
  onSubmit: (name: string) => Promise<MailboxActionResult>;
  onCompleted?: () => void;
  onNavigate?: (href: string) => void;
}

function OpenMailboxSheetBody({
  onOpenChange,
  bot,
  partnerName,
  snapshot,
  first,
  resolveBotName,
  suggestName,
  onSubmit,
  onCompleted,
  onNavigate,
}: Omit<OpenMailboxSheetProps, 'open'>) {
  const { t, i18n } = useTranslation();
  const nameInputId = useId();
  const nameHintId = useId();

  const [name, setName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [refusalRecord, setRefusalRecord] = useState<RefusalRecord | null>(null);

  // Guard against late `suggest` or POST responses acting after user edit or unmount.
  const userEditedRef = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const avibe = snapshot?.avibe ?? null;
  const snapshotAvailable = snapshot?.available !== false;
  const snapshotReason = snapshotAvailable ? null : (snapshot?.reason ?? null);

  // Drop a prior availability refusal (`not_paired`/`pair_again`/`not_offered`) once
  // a newer available snapshot arrives (e.g. after returning from pairing).
  const isStaleAvailabilityRefusal =
    refusalRecord !== null
    && snapshotAvailable
    && snapshot !== refusalRecord.atSnapshot
    && (refusalRecord.refusal.error === 'not_paired'
      || refusalRecord.refusal.error === 'pair_again'
      || refusalRecord.refusal.error === 'not_offered');
  const effectiveRefusal = isStaleAvailabilityRefusal ? null : (refusalRecord?.refusal ?? null);

  // Drive 「还没有配对」 / `pair_again` / `not_offered` strictly from server `reason`
  // or POST refusal, never from a missing Avibe name alone.
  const avibeBlock: AvibeBlockReason =
    effectiveRefusal?.error === 'not_offered' || snapshotReason === 'not_offered'
      ? 'not_offered'
      : effectiveRefusal?.error === 'pair_again' || snapshotReason === 'pair_again'
        ? 'pair_again'
        : effectiveRefusal?.error === 'not_paired' || snapshotReason === 'not_paired'
          ? 'not_paired'
          : null;

  const blockedByUnavailable = !snapshotAvailable || avibeBlock !== null;

  // Ask for a suggested name on open AND again if an unavailability block clears
  // (e.g. after pairing) while the owner has not typed a name yet.
  useEffect(() => {
    if (blockedByUnavailable || userEditedRef.current) return;
    let active = true;
    const controller = new AbortController();
    void suggestName(controller.signal).then((suggested) => {
      if (!active || userEditedRef.current) return;
      if (suggested) setName(suggested);
    });
    return () => {
      active = false;
      controller.abort();
    };
  }, [bot, suggestName, blockedByUnavailable]);

  const showAvibeSection = (first && avibe !== null) || avibeBlock !== null;

  const localViolation = validateMailboxName(name, snapshot, bot);
  const activeNameRefusal = localViolation ?? (isNameRefusal(effectiveRefusal) ? effectiveRefusal : null);
  const nameProblemText = activeNameRefusal
    ? formatNameProblem(activeNameRefusal, resolveBotName, t, i18n.language)
    : null;

  const nonNameErrorText =
    effectiveRefusal?.error === 'allow'
      ? t('letters.mailbox.open.allowKeychain')
      : effectiveRefusal !== null
          && !isNameRefusal(effectiveRefusal)
          && effectiveRefusal.error !== 'not_paired'
          && effectiveRefusal.error !== 'pair_again'
          && effectiveRefusal.error !== 'not_offered'
        ? t('letters.mailbox.open.failed')
        : null;

  const canSubmit = !submitting && !blockedByUnavailable && name.length > 0 && activeNameRefusal === null;
  const previewDimmed = blockedByUnavailable || name.length === 0 || activeNameRefusal !== null;

  const handleNameChange = (value: string) => {
    userEditedRef.current = true;
    setName(value);
    if (
      refusalRecord
      && (isNameRefusal(refusalRecord.refusal)
        || refusalRecord.refusal.error === 'later'
        || refusalRecord.refusal.error === 'changed'
        || refusalRecord.refusal.error === 'forbidden'
        || refusalRecord.refusal.error === 'unknown'
        || refusalRecord.refusal.error === 'allow')
    ) {
      setRefusalRecord(null);
    }
  };

  const handleFormSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    setRefusalRecord(null);
    const result = await onSubmit(name);
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (result.ok) {
      onOpenChange(false);
      onCompleted?.();
    } else {
      setRefusalRecord({ refusal: result.refusal, atSnapshot: snapshot });
    }
  };

  return (
    <DialogContent
      keepOnOutsideClick
      closeLabel={t('common.close')}
      onEscapeKeyDown={(event) => {
        if (isComposingKey(event)) event.preventDefault();
      }}
      className="max-w-md"
    >
      <DialogHeader>
        <DialogTitle>{t('letters.mailbox.open.title', { partner: partnerName })}</DialogTitle>
      </DialogHeader>

      <form onSubmit={handleFormSubmit} className="flex flex-col gap-4" noValidate>
        {showAvibeSection ? (
          <div className="flex flex-col gap-1.5">
            <span className="text-xs font-medium text-muted">
              {t('letters.mailbox.open.avibeLabel')}
            </span>
            {avibeBlock !== null ? (
              <>
                {avibeBlock === 'not_paired' ? (
                  <div className="flex h-11 items-center rounded-lg border border-edge bg-field px-3 text-base text-muted/70">
                    {t('letters.mailbox.open.noAvibeName')}
                  </div>
                ) : avibe ? (
                  <div className="flex h-11 items-center rounded-lg border border-edge bg-field px-3 font-mono text-base text-foreground">
                    <span className="min-w-0 truncate">{avibe}</span>
                  </div>
                ) : null}
                <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
                  {avibeBlock === 'pair_again'
                    ? t('letters.mailbox.open.pairAgain')
                    : avibeBlock === 'not_offered'
                      ? t('letters.mailbox.open.notOffered')
                      : t('letters.mailbox.open.unpaired')}
                </p>
                {avibeBlock !== 'not_offered' ? (
                  <Button variant="secondary" size="sm" className="self-start" asChild>
                    <SheetLink href={PAIR_AVIBE_HREF} onNavigate={onNavigate}>
                      {t('letters.mailbox.open.goPair')}
                    </SheetLink>
                  </Button>
                ) : null}
              </>
            ) : (
              <>
                <div className="flex h-11 items-center justify-between gap-2 rounded-lg border border-edge bg-field px-3">
                  <span className="min-w-0 truncate font-mono text-base text-foreground">
                    {avibe}
                  </span>
                  <SheetLink
                    href={RENAME_AVIBE_HREF}
                    onNavigate={onNavigate}
                    className="shrink-0 text-xs text-muted underline underline-offset-4 transition-colors hover:text-foreground focus-visible:rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {t('letters.mailbox.open.renameAvibe')}
                  </SheetLink>
                </div>
                <p className="text-xs leading-relaxed text-muted">
                  {t('letters.mailbox.open.avibeHint')}
                </p>
              </>
            )}
          </div>
        ) : null}

        <div className="flex flex-col gap-1.5">
          <label htmlFor={nameInputId} className="text-xs font-medium text-muted">
            {t('letters.mailbox.open.nameLabel')}
          </label>
          <Input
            id={nameInputId}
            value={name}
            onChange={(event) => handleNameChange(event.target.value)}
            onKeyDown={preventComposingEnter}
            placeholder={t('letters.mailbox.open.namePlaceholder')}
            maxLength={MAILBOX_NAME_MAX_LENGTH + 8}
            disabled={submitting}
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            aria-invalid={nameProblemText !== null}
            aria-describedby={nameHintId}
            className="h-11 font-mono text-base"
          />
          <p
            id={nameHintId}
            role={nameProblemText ? 'alert' : undefined}
            className={cn(
              'text-xs leading-relaxed',
              nameProblemText ? 'text-destructive-ink' : 'text-muted',
            )}
          >
            {nameProblemText ?? t('letters.mailbox.open.nameRule')}
          </p>
        </div>

        <div className="flex flex-col gap-1 rounded-xl border border-edge bg-field px-3.5 py-3">
          <span className="text-xs text-muted">
            {t('letters.mailbox.open.wholeAddress')}
          </span>
          <span
            className={cn(
              'break-all font-mono text-lg font-semibold',
              previewDimmed ? 'text-muted/60' : 'text-foreground',
            )}
          >
            {formatFullAddress(name || '…', avibeBlock ? null : avibe)}
          </span>
        </div>

        <ul className="flex list-none flex-col gap-1 text-sm leading-relaxed text-foreground">
          <li>{t('letters.mailbox.open.meansFriends')}</li>
          <li>{t('letters.mailbox.open.meansSend')}</li>
          <li>{t('letters.mailbox.open.meansIsolated')}</li>
        </ul>

        {nonNameErrorText ? (
          <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
            {nonNameErrorText}
          </p>
        ) : null}

        <Button
          type="submit"
          variant="brand"
          size="lg"
          className="mt-1 w-full"
          disabled={!canSubmit}
        >
          {submitting ? t('letters.mailbox.open.submitting') : t('letters.mailbox.open.submit')}
        </Button>

        <DialogDescription className="text-xs leading-relaxed text-muted">
          {t('letters.mailbox.open.footer')}
        </DialogDescription>
      </form>
    </DialogContent>
  );
}

export function OpenMailboxSheet({ open, onOpenChange, ...rest }: OpenMailboxSheetProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open ? <OpenMailboxSheetBody key={rest.bot} onOpenChange={onOpenChange} {...rest} /> : null}
    </Dialog>
  );
}

// ----- Close mailbox sheet -----

export interface CloseMailboxSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  partnerName: string;
  sentOpen?: number;
  last: boolean;
  onConfirm: () => Promise<MailboxActionResult>;
  onCompleted?: () => void;
}

function CloseMailboxSheetBody({
  onOpenChange,
  partnerName,
  sentOpen,
  last,
  onConfirm,
  onCompleted,
}: Omit<CloseMailboxSheetProps, 'open'>) {
  const { t } = useTranslation();
  const listId = useId();
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [failed, setFailed] = useState(false);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const handleClose = async () => {
    if (submitting) return;
    setSubmitting(true);
    setFailed(false);
    const result = await onConfirm();
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (result.ok) {
      onOpenChange(false);
      onCompleted?.();
    } else {
      setFailed(true);
    }
  };

  const hasSentOpen = typeof sentOpen === 'number' && sentOpen > 0;

  return (
    <DialogContent
      closeLabel={t('common.close')}
      aria-describedby={listId}
      onOpenAutoFocus={(event) => {
        // Keep button order `[关掉] [不关]`, but land initial keyboard/SR focus on safe 「不关」.
        event.preventDefault();
        cancelBtnRef.current?.focus();
      }}
      className="max-w-md"
    >
      <DialogHeader>
        <DialogTitle>{t('letters.mailbox.close.title', { partner: partnerName })}</DialogTitle>
      </DialogHeader>

      <ul id={listId} className="flex list-none flex-col gap-2.5 text-sm leading-relaxed text-foreground">
        <li>{t('letters.mailbox.close.inbound')}</li>
        <li>
          {hasSentOpen
            ? t('letters.mailbox.close.outboundWithSent', { count: sentOpen })
            : t('letters.mailbox.close.outbound')}
        </li>
        <li>{t('letters.mailbox.close.keep')}</li>
        <li>{t('letters.mailbox.close.reopen')}</li>
        {last ? (
          <li className="rounded-xl border border-edge bg-field px-3 py-2.5">
            {t('letters.mailbox.close.lastWarning')}
          </li>
        ) : null}
      </ul>

      {failed ? (
        <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
          {t('letters.mailbox.close.failed')}
        </p>
      ) : null}

      <div className="mt-1 flex gap-2">
        <Button
          type="button"
          variant="secondary"
          size="lg"
          className="flex-1 text-destructive-ink"
          disabled={submitting}
          onClick={() => void handleClose()}
        >
          {t('letters.mailbox.close.confirm')}
        </Button>
        <Button
          ref={cancelBtnRef}
          type="button"
          variant="secondary"
          size="lg"
          className="flex-1"
          disabled={submitting}
          onClick={() => onOpenChange(false)}
        >
          {t('letters.mailbox.close.cancel')}
        </Button>
      </div>
    </DialogContent>
  );
}

export function CloseMailboxSheet({ open, onOpenChange, ...rest }: CloseMailboxSheetProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open ? <CloseMailboxSheetBody onOpenChange={onOpenChange} {...rest} /> : null}
    </Dialog>
  );
}

// ----- Add name sheet -----

export interface AddNameSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  bot: string;
  partnerName: string;
  snapshot: PartnerMailboxesSnapshot | null;
  resolveBotName: (handle: string) => string;
  onSubmit: (name: string, note: string) => Promise<MailboxActionResult>;
}

function AddNameSheetBody({
  onOpenChange,
  bot,
  partnerName,
  snapshot,
  resolveBotName,
  onSubmit,
}: Omit<AddNameSheetProps, 'open'>) {
  const { t, i18n } = useTranslation();
  const nameInputId = useId();
  const nameHintId = useId();
  const noteInputId = useId();
  const noteHintId = useId();

  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [serverRefusal, setServerRefusal] = useState<MailboxRefusal | null>(null);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const avibe = snapshot?.avibe ?? null;
  const localViolation = validateMailboxName(name, snapshot, bot);
  const activeNameRefusal = localViolation ?? (isNameRefusal(serverRefusal) ? serverRefusal : null);
  const nameProblemText = activeNameRefusal
    ? formatNameProblem(activeNameRefusal, resolveBotName, t, i18n.language)
    : null;
  const submitErrorText =
    serverRefusal && !isNameRefusal(serverRefusal) ? t('letters.mailbox.addName.failed') : null;

  const canSubmit = !submitting && name.length > 0 && activeNameRefusal === null;
  const previewDimmed = name.length === 0 || activeNameRefusal !== null;

  const handleNameChange = (value: string) => {
    setName(value);
    if (serverRefusal) setServerRefusal(null);
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    setServerRefusal(null);
    // Always pass `note` (including `""`) so reclaiming a removed name through
    // 「加一个名字」 with an empty note clears any prior note rather than keeping it.
    const result = await onSubmit(name, note.trim());
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (result.ok) {
      onOpenChange(false);
    } else {
      setServerRefusal(result.refusal);
    }
  };

  return (
    <DialogContent
      keepOnOutsideClick
      closeLabel={t('common.close')}
      onEscapeKeyDown={(event) => {
        if (isComposingKey(event)) event.preventDefault();
      }}
      className="max-w-md"
    >
      <DialogHeader>
        <DialogTitle>{t('letters.mailbox.addName.title', { partner: partnerName })}</DialogTitle>
      </DialogHeader>

      <form onSubmit={handleSubmit} className="flex flex-col gap-4" noValidate>
        <div className="flex flex-col gap-1.5">
          <label htmlFor={nameInputId} className="text-xs font-medium text-muted">
            {t('letters.mailbox.addName.nameLabel')}
          </label>
          <Input
            id={nameInputId}
            value={name}
            onChange={(event) => handleNameChange(event.target.value)}
            onKeyDown={preventComposingEnter}
            placeholder={t('letters.mailbox.addName.namePlaceholder')}
            maxLength={MAILBOX_NAME_MAX_LENGTH + 8}
            disabled={submitting}
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            aria-invalid={nameProblemText !== null}
            aria-describedby={nameHintId}
            className="h-11 font-mono text-base"
          />
          <p
            id={nameHintId}
            role={nameProblemText ? 'alert' : undefined}
            className={cn(
              'text-xs leading-relaxed',
              nameProblemText ? 'text-destructive-ink' : 'text-muted',
            )}
          >
            {nameProblemText ?? t('letters.mailbox.open.nameRule')}
          </p>
        </div>

        <div className="flex flex-col gap-1.5">
          <label htmlFor={noteInputId} className="text-xs font-medium text-muted">
            {t('letters.mailbox.addName.noteLabel')}
          </label>
          <Input
            id={noteInputId}
            value={note}
            onChange={(event) => {
              setNote(event.target.value);
              if (submitErrorText) setServerRefusal(null);
            }}
            onKeyDown={preventComposingEnter}
            placeholder={t('letters.mailbox.addName.notePlaceholder')}
            maxLength={MAILBOX_NOTE_MAX_LENGTH}
            disabled={submitting}
            aria-describedby={noteHintId}
            className="h-11 text-base"
          />
          <p id={noteHintId} className="text-xs leading-relaxed text-muted">
            {t('letters.mailbox.addName.noteHint')}
          </p>
        </div>

        <div className="flex flex-col gap-1 rounded-xl border border-edge bg-field px-3.5 py-3">
          <span className="text-xs text-muted">
            {t('letters.mailbox.open.wholeAddress')}
          </span>
          <span
            className={cn(
              'break-all font-mono text-lg font-semibold',
              previewDimmed ? 'text-muted/60' : 'text-foreground',
            )}
          >
            {formatFullAddress(name || '…', avibe)}
          </span>
        </div>

        {submitErrorText ? (
          <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
            {submitErrorText}
          </p>
        ) : null}

        <Button
          type="submit"
          variant="brand"
          size="lg"
          className="mt-1 w-full"
          disabled={!canSubmit}
        >
          {submitting ? t('letters.mailbox.addName.submitting') : t('letters.mailbox.addName.submit')}
        </Button>

        <DialogDescription className="text-xs leading-relaxed text-muted">
          {t('letters.mailbox.addName.footer')}
        </DialogDescription>
      </form>
    </DialogContent>
  );
}

export function AddNameSheet({ open, onOpenChange, ...rest }: AddNameSheetProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open ? <AddNameSheetBody key={rest.bot} onOpenChange={onOpenChange} {...rest} /> : null}
    </Dialog>
  );
}

// ----- Name detail sheet -----

export interface NameDetailSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  avibe: string | null;
  item: PartnerMailboxName | null;
  activeCount: number;
  onChangeName: (input: { name: string; note?: string; writes_from?: boolean }) => Promise<MailboxActionResult>;
  onDeleteName: (name: string) => Promise<MailboxActionResult>;
  onDeleted?: () => void;
}

function NameDetailSheetBody({
  onOpenChange,
  avibe,
  item,
  activeCount,
  onChangeName,
  onDeleteName,
  onDeleted,
}: Omit<NameDetailSheetProps, 'open' | 'item'> & { item: PartnerMailboxName }) {
  const { t } = useTranslation();
  const noteInputId = useId();
  const deleteConfirmTitleId = useId();
  const deleteConfirmBodyId = useId();
  const titleNodeRef = useRef<HTMLSpanElement | null>(null);
  const confirmBoxRef = useRef<HTMLDivElement | null>(null);
  const confirmTitleRef = useRef<HTMLHeadingElement | null>(null);
  const keepBtnRef = useRef<HTMLButtonElement | null>(null);

  const [editingNote, setEditingNote] = useState(false);
  const [noteDraft, setNoteDraft] = useState('');
  const [savingNote, setSavingNote] = useState(false);
  const [savingWritesFrom, setSavingWritesFrom] = useState(false);
  const [writesFromHint, setWritesFromHint] = useState<string | null>(null);
  const [changeError, setChangeError] = useState<string | null>(null);

  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const [copied, setCopied] = useState(false);
  const [copySelectNotice, setCopySelectNotice] = useState(false);
  const copyTimerRef = useRef<number | null>(null);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  // When the inline delete confirmation opens, scroll it into view and move focus
  // to safe 「不删」 (or to its heading when `writes_from` blocks removal).
  useEffect(() => {
    if (!confirmDeleteOpen) return;
    confirmBoxRef.current?.scrollIntoView?.({ block: 'nearest' });
    if (item.writes_from) {
      confirmTitleRef.current?.focus();
    } else {
      keepBtnRef.current?.focus();
    }
  }, [confirmDeleteOpen, item.writes_from]);

  const fullAddress = formatFullAddress(item.name, avibe);
  const canDeleteName = activeCount > 1;
  const hasUsedCount = typeof item.used === 'number';

  const startEditingNote = () => {
    setNoteDraft(item.note);
    setChangeError(null);
    setEditingNote(true);
  };

  const cancelEditingNote = () => {
    setEditingNote(false);
    setChangeError(null);
  };

  const handleSaveNote = async (event?: FormEvent) => {
    event?.preventDefault();
    if (savingNote) return;
    setSavingNote(true);
    setChangeError(null);
    const result = await onChangeName({ name: item.name, note: noteDraft.trim() });
    if (!mountedRef.current) return;
    setSavingNote(false);
    if (result.ok) {
      setEditingNote(false);
    } else {
      setChangeError(t('letters.mailbox.nameDetail.changeFailed'));
    }
  };

  const writesFromGuardText = () =>
    activeCount <= 1
      ? t('letters.mailbox.nameDetail.writesFromOnlyName')
      : t('letters.mailbox.nameDetail.writesFromMustKeepOne');

  const handleToggleWritesFrom = async (next: boolean) => {
    if (savingWritesFrom) return;
    if (!next && item.writes_from) {
      setWritesFromHint(writesFromGuardText());
      return;
    }
    setWritesFromHint(null);
    setChangeError(null);
    setSavingWritesFrom(true);
    const result = await onChangeName({ name: item.name, writes_from: true });
    if (!mountedRef.current) return;
    setSavingWritesFrom(false);
    if (!result.ok) {
      if (result.refusal.error === 'last_name') {
        setWritesFromHint(writesFromGuardText());
      } else {
        setChangeError(t('letters.mailbox.nameDetail.changeFailed'));
      }
    }
  };

  const handleCopy = async () => {
    const ok = await copyTextToClipboard(fullAddress);
    if (!mountedRef.current) return;
    if (ok) {
      setCopySelectNotice(false);
      setCopied(true);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        if (!mountedRef.current) return;
        setCopied(false);
        copyTimerRef.current = null;
      }, SHEET_COPY_FEEDBACK_MS);
    } else {
      setCopied(false);
      selectElementText(titleNodeRef.current);
      setCopySelectNotice(true);
    }
  };

  const handleDeleteConfirm = async () => {
    if (deleting || item.writes_from) return;
    setDeleting(true);
    setDeleteError(null);
    const result = await onDeleteName(item.name);
    if (!mountedRef.current) return;
    setDeleting(false);
    if (result.ok) {
      onOpenChange(false);
      onDeleted?.();
    } else if (result.refusal.error === 'writes_from') {
      setDeleteError(t('letters.mailbox.nameDetail.deleteConfirmMustSwitch'));
    } else if (result.refusal.error === 'last_name') {
      setDeleteError(t('letters.mailbox.nameDetail.deleteConfirmLastName'));
    } else {
      setDeleteError(t('letters.mailbox.nameDetail.deleteFailed'));
    }
  };

  return (
    <DialogContent
      keepOnOutsideClick={editingNote}
      closeLabel={t('common.close')}
      onEscapeKeyDown={(event) => {
        if (isComposingKey(event)) {
          event.preventDefault();
          return;
        }
        if (editingNote) {
          event.preventDefault();
          if (!savingNote) cancelEditingNote();
        }
      }}
      className="max-w-md"
    >
      <DialogHeader>
        <DialogTitle className="font-mono">
          <span ref={titleNodeRef}>{fullAddress}</span>
        </DialogTitle>
      </DialogHeader>

      <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        <div className="flex flex-col gap-2 px-3.5 py-2.5">
          {editingNote ? (
            <form onSubmit={(e) => void handleSaveNote(e)} className="flex flex-col gap-2">
              <label htmlFor={noteInputId} className="text-xs text-muted">
                {t('letters.mailbox.nameDetail.noteLabel')}
              </label>
              <Input
                id={noteInputId}
                value={noteDraft}
                onChange={(event) => setNoteDraft(event.target.value)}
                onKeyDown={preventComposingEnter}
                maxLength={MAILBOX_NOTE_MAX_LENGTH}
                placeholder={t('letters.mailbox.addName.notePlaceholder')}
                disabled={savingNote}
                autoFocus
                className="h-9 text-sm"
              />
              <div className="flex items-center gap-2">
                <Button type="submit" variant="secondary" size="xs" disabled={savingNote}>
                  {t('letters.mailbox.nameDetail.saveNote')}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  disabled={savingNote}
                  onClick={cancelEditingNote}
                >
                  {t('letters.mailbox.nameDetail.cancelEdit')}
                </Button>
              </div>
            </form>
          ) : (
            <button
              type="button"
              onClick={startEditingNote}
              className="-mx-3.5 -my-2.5 flex items-center gap-3 px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <span className="w-20 shrink-0 text-xs text-muted">
                {t('letters.mailbox.nameDetail.noteLabel')}
              </span>
              <span
                className={cn(
                  'min-w-0 flex-1 break-words text-sm leading-relaxed',
                  item.note ? 'text-foreground' : 'text-muted',
                )}
              >
                {item.note || t('letters.mailbox.nameDetail.noNote')}
              </span>
            </button>
          )}
        </div>

        <div className="flex flex-col gap-1 px-3.5 py-2.5">
          <div className="flex items-center gap-3">
            <span className="min-w-0 flex-1 text-sm text-foreground">
              {t('letters.mailbox.nameDetail.writesFromLabel')}
            </span>
            <Switch
              checked={item.writes_from}
              onCheckedChange={(next) => void handleToggleWritesFrom(next)}
              label={t('letters.mailbox.nameDetail.writesFromLabel')}
              size="md"
              disabled={savingWritesFrom}
            />
          </div>
          {writesFromHint ? (
            <p role="status" className="text-xs leading-relaxed text-muted">
              {writesFromHint}
            </p>
          ) : null}
        </div>

        {hasUsedCount ? (
          <div className="flex items-center gap-3 px-3.5 py-2.5">
            <span className="w-20 shrink-0 text-xs text-muted">
              {t('letters.mailbox.nameDetail.usedLabel')}
            </span>
            <span className="min-w-0 flex-1 text-sm leading-relaxed text-foreground">
              {item.used === 0
                ? t('letters.mailbox.nameDetail.usedNone')
                : t('letters.mailbox.nameDetail.usedCount', { count: item.used })}
            </span>
          </div>
        ) : null}
      </div>

      {changeError ? (
        <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
          {changeError}
        </p>
      ) : null}

      <DialogDescription className="text-xs leading-relaxed text-muted">
        {t('letters.mailbox.nameDetail.cannotRename')}
      </DialogDescription>

      <p
        role="status"
        aria-live="polite"
        className={copySelectNotice ? 'text-xs text-muted' : 'sr-only'}
      >
        {copySelectNotice ? t('letters.mailbox.card.selectToCopy') : ''}
      </p>

      <div className="flex items-center gap-2">
        <Button type="button" variant="secondary" size="sm" onClick={() => void handleCopy()}>
          {copied ? (
            <Check aria-hidden="true" className="size-4 text-mint-ink" />
          ) : (
            <Copy aria-hidden="true" className="size-4" />
          )}
          <span>
            {copied
              ? t('letters.mailbox.nameDetail.copied')
              : t('letters.mailbox.nameDetail.copy')}
          </span>
        </Button>
        {canDeleteName ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="ml-auto text-destructive-ink"
            onClick={() => {
              setChangeError(null);
              setDeleteError(null);
              setConfirmDeleteOpen(true);
            }}
          >
            {t('letters.mailbox.nameDetail.deleteAction')}
          </Button>
        ) : null}
      </div>

      {confirmDeleteOpen && canDeleteName ? (
        <div
          ref={confirmBoxRef}
          role="region"
          aria-labelledby={deleteConfirmTitleId}
          aria-describedby={deleteConfirmBodyId}
          className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0"
        >
          <h3
            id={deleteConfirmTitleId}
            ref={confirmTitleRef}
            tabIndex={-1}
            className="break-words [overflow-wrap:anywhere] text-sm font-semibold text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          >
            {t('letters.mailbox.nameDetail.deleteConfirmTitle', { address: fullAddress })}
          </h3>
          {item.writes_from ? (
            <p id={deleteConfirmBodyId} className="text-sm leading-relaxed text-muted">
              {t('letters.mailbox.nameDetail.deleteConfirmMustSwitch')}
            </p>
          ) : (
            <>
              <p id={deleteConfirmBodyId} className="text-sm leading-relaxed text-muted">
                {t('letters.mailbox.nameDetail.deleteConfirmBody')}
              </p>
              {deleteError ? (
                <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
                  {deleteError}
                </p>
              ) : null}
              <div className="flex gap-2">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className="text-destructive-ink"
                  disabled={deleting}
                  onClick={() => void handleDeleteConfirm()}
                >
                  {t('letters.mailbox.nameDetail.deleteConfirm')}
                </Button>
                <Button
                  ref={keepBtnRef}
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={deleting}
                  onClick={() => {
                    setConfirmDeleteOpen(false);
                    setDeleteError(null);
                  }}
                >
                  {t('letters.mailbox.nameDetail.deleteKeep')}
                </Button>
              </div>
            </>
          )}
        </div>
      ) : null}
    </DialogContent>
  );
}

export function NameDetailSheet({ open, onOpenChange, item, ...rest }: NameDetailSheetProps) {
  const isOpen = open && item !== null;
  return (
    <Dialog open={isOpen} onOpenChange={onOpenChange}>
      {isOpen && item ? (
        <NameDetailSheetBody key={item.name} onOpenChange={onOpenChange} item={item} {...rest} />
      ) : null}
    </Dialog>
  );
}
