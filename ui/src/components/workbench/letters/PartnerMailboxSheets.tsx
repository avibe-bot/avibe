// Modal/bottom-sheet dialogs for a partner's mailbox.
// Uses the product's `Dialog`, `Input`, `Switch`, `Button`, and CSS tokens only.
import {
  type FormEvent,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { isComposingKey } from '@/lib/imeComposition';
import { useLatestRef } from '@/lib/useLatestRef';
import { cn } from '@/lib/utils';

import { notOpenedText } from './mailboxWaits';
import { AddressText } from './AddressText';
import { ShortAddressLine } from './ShortAddressLine';
import {
  activeMailboxNames,
  addressHost,
  formatFullAddress,
  formatMailboxHeldUntil,
  MAILBOX_NAME_MAX_LENGTH,
  MAILBOX_NOTE_MAX_LENGTH,
  PAIR_AVIBE_HREF,
  RENAME_AVIBE_HREF,
  validateMailboxName,
  type MailboxRefusal,
  type PartnerMailboxName,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';
import { useMountedRef } from './useLettersResource';
import { useCopyAddressFeedback, type MailboxActionResult } from './usePartnerMailbox';

type NameRefusal = Extract<MailboxRefusal, { error: 'name_invalid' | 'name_reserved' | 'name_taken' | 'name_kept' }>;
type AvibeBlockReason = 'not_paired' | 'pair_again' | 'not_offered' | null;

const isNameRefusal = (r: MailboxRefusal | null): r is NameRefusal =>
  r !== null && (r.error === 'name_invalid' || r.error === 'name_reserved' || r.error === 'name_taken' || r.error === 'name_kept');

const isAvailRefusal = (r: MailboxRefusal | null): boolean =>
  r !== null && (r.error === 'not_paired' || r.error === 'pair_again' || r.error === 'not_offered');

const isChangedForBot = (r: MailboxRefusal | null, bot: string): boolean =>
  r !== null && (r.error === 'changed' || (r.error === 'name_taken' && r.bot === bot));

function formatNameProblem(
  refusal: NameRefusal,
  resolveBotName: (handle: string) => string,
  t: ReturnType<typeof useTranslation>['t'],
  language: string,
): string {
  switch (refusal.error) {
    case 'name_invalid':
      return refusal.rule === 'length'
        ? t('letters.mailbox.nameError.length')
        : refusal.rule === 'hyphen'
          ? t('letters.mailbox.nameError.hyphen')
          : t('letters.mailbox.nameError.chars');
    case 'name_reserved':
      return t('letters.mailbox.nameError.reserved');
    case 'name_taken':
      return t('letters.mailbox.nameError.taken', { bot: resolveBotName(refusal.bot) });
    case 'name_kept':
      return t('letters.mailbox.nameError.kept', { bot: resolveBotName(refusal.bot), date: formatMailboxHeldUntil(refusal.until, language) });
  }
}

const preventComposingEnter = (e: KeyboardEvent<HTMLInputElement>) => {
  if (e.key === 'Enter' && isComposingKey(e)) e.preventDefault();
};

function SheetLink({ href, onNavigate, className, children }: {
  href: string;
  onNavigate?: (href: string) => void;
  className?: string;
  children: ReactNode;
}) {
  const handleClick = (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.defaultPrevented || !onNavigate || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    onNavigate(href);
  };
  return <a href={href} onClick={handleClick} className={className}>{children}</a>;
}

/** Shared name input + live validation/refusal line + optional middle fields + full address preview. */
function MailboxNameField({
  label, placeholder, value, onChange, disabled, nameRefusal, resolveBotName, previewAvibe, previewLabel, previewDimmed, middle,
}: {
  label: string;
  placeholder: string;
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
  nameRefusal: NameRefusal | null;
  resolveBotName: (handle: string) => string;
  previewAvibe: string | null;
  previewLabel: string;
  previewDimmed: boolean;
  middle?: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  const inputId = useId();
  const hintId = useId();
  const problemText = nameRefusal ? formatNameProblem(nameRefusal, resolveBotName, t, i18n.language) : null;
  return (
    <>
      <div className="flex flex-col gap-1.5">
        <label htmlFor={inputId} className="text-xs font-medium text-muted">{label}</label>
        <Input
          id={inputId}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={preventComposingEnter}
          placeholder={placeholder}
          maxLength={MAILBOX_NAME_MAX_LENGTH + 8}
          disabled={disabled}
          autoComplete="off"
          autoCorrect="off"
          autoCapitalize="none"
          spellCheck={false}
          aria-invalid={problemText !== null}
          aria-describedby={hintId}
          className="h-11 font-mono text-base"
        />
        <p id={hintId} role={problemText ? 'alert' : undefined} className={cn('text-xs leading-relaxed', problemText ? 'text-destructive-ink' : 'text-muted')}>
          {problemText ?? t('letters.mailbox.open.nameRule')}
        </p>
      </div>
      {middle}
      <div className="flex flex-col gap-1 rounded-xl border border-edge bg-field px-3.5 py-3">
        <span className="text-xs text-muted">{previewLabel}</span>
        {/* Nobody reaches it yet, so it is neither to be taken for one that works nor to be handed on. */}
        <span className={cn('select-none font-mono text-lg font-semibold [overflow-wrap:anywhere]', previewDimmed ? 'text-muted/60' : 'text-muted')}>
          <AddressText value={formatFullAddress(value || '…', previewAvibe)} />
        </span>
      </div>
    </>
  );
}

/** Shared dialog shell for the two form sheets (Open & AddName). */
function MailboxFormSheet({ title, footer, errorText, submitLabel, canSubmit, onSubmit, children }: {
  title: string;
  footer: string;
  errorText: string | null;
  submitLabel: string;
  canSubmit: boolean;
  onSubmit: (e: FormEvent) => void;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  return (
    <DialogContent
      keepOnOutsideClick
      closeLabel={t('common.close')}
      onEscapeKeyDown={(e) => { if (isComposingKey(e)) e.preventDefault(); }}
      className="max-w-md"
    >
      <DialogHeader><DialogTitle>{title}</DialogTitle></DialogHeader>
      <form onSubmit={onSubmit} className="flex flex-col gap-4" noValidate>
        {children}
        {errorText ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{errorText}</p> : null}
        <Button type="submit" variant="brand" size="lg" className="mt-1 w-full" disabled={!canSubmit}>{submitLabel}</Button>
        <DialogDescription className="text-xs leading-relaxed text-muted">{footer}</DialogDescription>
      </form>
    </DialogContent>
  );
}

// ----- Open mailbox sheet -----

export interface OpenMailboxSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  bot: string;
  partnerName: string;
  snapshot: PartnerMailboxesSnapshot | null;
  first: boolean;
  uncertainPending?: boolean;
  resolveBotName: (handle: string) => string;
  suggestName: (signal?: AbortSignal) => Promise<string | null>;
  onSubmit: (name: string) => Promise<MailboxActionResult>;
  onCompleted?: () => void;
  onNavigate?: (href: string) => void;
  isOwner?: boolean;
}

function OpenMailboxSheetBody({
  onOpenChange, bot, partnerName, snapshot, first, uncertainPending = false, resolveBotName, suggestName, onSubmit, onCompleted, onNavigate, isOwner = true,
}: Omit<OpenMailboxSheetProps, 'open'>) {
  const { t } = useTranslation();
  const [name, setName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [refusalRec, setRefusalRec] = useState<{
    refusal: MailboxRefusal;
    timedOut?: boolean;
    snap: PartnerMailboxesSnapshot | null;
  } | null>(null);
  const userEditedRef = useRef(false);
  const mountedRef = useMountedRef();

  const avibe = snapshot?.avibe ?? null;
  const available = snapshot?.available !== false;
  const reason = available ? null : (snapshot?.reason ?? null);
  const effective = refusalRec && available && snapshot !== refusalRec.snap && isAvailRefusal(refusalRec.refusal)
    ? null
    : (refusalRec?.refusal ?? null);
  const avibeBlock: AvibeBlockReason =
    effective?.error === 'not_offered' || reason === 'not_offered' ? 'not_offered'
      : effective?.error === 'pair_again' || reason === 'pair_again' ? 'pair_again'
        : effective?.error === 'not_paired' || reason === 'not_paired' ? 'not_paired'
          : null;
  const blocked = !available || avibeBlock !== null;

  useEffect(() => {
    if (blocked || userEditedRef.current) return;
    let active = true;
    const controller = new AbortController();
    void suggestName(controller.signal).then((s) => { if (active && !userEditedRef.current && s) setName(s); });
    return () => { active = false; controller.abort(); };
  }, [bot, suggestName, blocked]);

  const selfChanged = isChangedForBot(effective, bot);
  const activeNameRefusal =
    validateMailboxName(name, snapshot, bot) ?? (!selfChanged && isNameRefusal(effective) ? effective : null);
  const errorText =
    refusalRec?.timedOut
      ? (uncertainPending ? t('contacts.mailFriends.refusal.timedOut') : t('letters.mailbox.open.failed'))
      : selfChanged
        ? t('contacts.mailFriends.refusal.changed')
        : effective?.error === 'not_registered'
          ? notOpenedText(effective.why, t)
          : effective && !isNameRefusal(effective) && !isAvailRefusal(effective)
            ? t('letters.mailbox.open.failed')
            : null;
  const canSubmit = !submitting && !blocked && name.length > 0 && activeNameRefusal === null;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    setRefusalRec(null);
    const result = await onSubmit(name);
    if (result.ok) {
      onCompleted?.();
      if (mountedRef.current) {
        setSubmitting(false);
        onOpenChange(false);
      }
      return;
    }
    if (!mountedRef.current) return;
    setSubmitting(false);
    setRefusalRec({ refusal: result.refusal, timedOut: result.timedOut, snap: snapshot });
  };

  return (
    <MailboxFormSheet
      title={t('letters.mailbox.open.title', { partner: partnerName })}
      footer={
        snapshot?.outside && avibe
          ? t(snapshot.outside === 'taken' ? 'letters.mailbox.open.footerTaken'
            // Before the first mailbox avibe.bot has not said whether it sends from here, and then the page says neither.
            : snapshot.sending === undefined ? 'letters.mailbox.open.footerOutsideNotSaid'
              : snapshot.sending ? 'letters.mailbox.open.footerOutsideSends' : 'letters.mailbox.open.footerOutside', { avibe })
          : t('letters.mailbox.open.footer')
      }
      errorText={errorText}
      submitLabel={t(submitting ? 'letters.mailbox.open.submitting' : effective?.error === 'not_registered' ? 'letters.mailbox.open.tryAgain' : 'letters.mailbox.open.submit')}
      canSubmit={canSubmit}
      onSubmit={handleSubmit}
    >
      {(first && avibe !== null) || avibeBlock !== null ? (
        <div className="flex flex-col gap-1.5">
          <span className="text-xs font-medium text-muted">{t('letters.mailbox.open.avibeLabel')}</span>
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
                {avibeBlock === 'pair_again' ? t('letters.mailbox.open.pairAgain')
                  : avibeBlock === 'not_offered' ? t('letters.mailbox.open.notOffered')
                    : t('letters.mailbox.open.unpaired')}
              </p>
              {avibeBlock !== 'not_offered' && isOwner ? (
                <Button variant="secondary" size="sm" className="self-start" asChild>
                  <SheetLink href={PAIR_AVIBE_HREF} onNavigate={onNavigate}>{t('letters.mailbox.open.goPair')}</SheetLink>
                </Button>
              ) : null}
            </>
          ) : (
            <>
              <div className="flex h-11 items-center justify-between gap-2 rounded-lg border border-edge bg-field px-3">
                <span className="min-w-0 truncate font-mono text-base text-foreground">{avibe}</span>
                {isOwner ? (
                  <SheetLink
                    href={RENAME_AVIBE_HREF}
                    onNavigate={onNavigate}
                    className="shrink-0 text-xs text-muted underline underline-offset-4 transition-colors hover:text-foreground focus-visible:rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {t('letters.mailbox.open.renameAvibe')}
                  </SheetLink>
                ) : null}
              </div>
              <p className="text-xs leading-relaxed text-muted">{t('letters.mailbox.open.avibeHint')}</p>
            </>
          )}
        </div>
      ) : null}

      <MailboxNameField
        label={t('letters.mailbox.open.nameLabel')}
        placeholder={t('letters.mailbox.open.namePlaceholder')}
        value={name}
        onChange={(v) => {
          userEditedRef.current = true;
          setName(v);
          if (refusalRec && !isAvailRefusal(refusalRec.refusal)) setRefusalRec(null);
        }}
        disabled={submitting}
        nameRefusal={activeNameRefusal}
        resolveBotName={resolveBotName}
        previewAvibe={avibeBlock ? null : addressHost(snapshot)}
        previewLabel={t('letters.mailbox.open.addressOnceOpen')}
        previewDimmed={blocked || name.length === 0 || activeNameRefusal !== null}
      />

      <ul className="flex list-none flex-col gap-1 text-sm leading-relaxed text-foreground">
        <li>
          {t(
            snapshot?.outside === 'open'
              ? 'letters.mailbox.open.meansAnyoneOutside'
              : snapshot?.strangers
                ? 'letters.mailbox.open.meansAnyone'
                : 'letters.mailbox.open.meansFriends',
          )}
        </li>
        <li>{t(snapshot?.strangers ? 'letters.mailbox.open.meansSendAnyone' : 'letters.mailbox.open.meansSend')}</li>
        <li>{t('letters.mailbox.open.meansIsolated')}</li>
      </ul>
    </MailboxFormSheet>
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
  /** Ordinary mail comes in, and nobody outside is told when it no longer does. */
  outside?: boolean;
  uncertainPending?: boolean;
  onConfirm: () => Promise<MailboxActionResult>;
  onCompleted?: () => void;
}

function CloseMailboxSheetBody({
  onOpenChange, partnerName, sentOpen, last, outside = false, uncertainPending = false, onConfirm, onCompleted,
}: Omit<CloseMailboxSheetProps, 'open'>) {
  const { t } = useTranslation();
  const listId = useId();
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [errorState, setErrorState] = useState<{ message: string; fallback?: string } | null>(null);
  const mountedRef = useMountedRef();

  const errorText = errorState
    ? errorState.fallback && !uncertainPending
      ? errorState.fallback
      : errorState.message
    : null;

  const handleClose = async () => {
    if (submitting) return;
    setSubmitting(true);
    setErrorState(null);
    const result = await onConfirm();
    if (result.ok) {
      onCompleted?.();
      if (mountedRef.current) {
        setSubmitting(false);
        onOpenChange(false);
      }
      return;
    }
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (result.timedOut) {
      setErrorState({
        message: t('contacts.mailFriends.refusal.timedOut'),
        fallback: t('letters.mailbox.close.failed'),
      });
    } else if (result.refusal.error === 'changed') {
      setErrorState({ message: t('contacts.mailFriends.refusal.changed') });
    } else {
      setErrorState({ message: t('letters.mailbox.close.failed') });
    }
  };

  return (
    <DialogContent
      closeLabel={t('common.close')}
      aria-describedby={listId}
      onOpenAutoFocus={(e) => { e.preventDefault(); cancelBtnRef.current?.focus(); }}
      className="max-w-md"
    >
      <DialogHeader><DialogTitle>{t('letters.mailbox.close.title', { partner: partnerName })}</DialogTitle></DialogHeader>
      <ul id={listId} className="flex list-none flex-col gap-2.5 text-sm leading-relaxed text-foreground">
        <li>{t(outside ? 'letters.mailbox.close.inboundOutside' : 'letters.mailbox.close.inbound')}</li>
        <li>{typeof sentOpen === 'number' && sentOpen > 0 ? t('letters.mailbox.close.outboundWithSent', { count: sentOpen }) : t('letters.mailbox.close.outbound')}</li>
        <li>{t('letters.mailbox.close.keep')}</li>
        <li>{t('letters.mailbox.close.reopen')}</li>
        {last ? <li className="rounded-xl border border-edge bg-field px-3 py-2.5">{t('letters.mailbox.close.lastWarning')}</li> : null}
      </ul>
      {errorText ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{errorText}</p> : null}
      <div className="mt-1 flex gap-2">
        <Button type="button" variant="secondary" size="lg" className="flex-1 text-destructive-ink" disabled={submitting} onClick={() => void handleClose()}>
          {t('letters.mailbox.close.confirm')}
        </Button>
        <Button ref={cancelBtnRef} type="button" variant="secondary" size="lg" className="flex-1" disabled={submitting} onClick={() => onOpenChange(false)}>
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
  uncertainPending?: boolean;
  resolveBotName: (handle: string) => string;
  onSubmit: (name: string, note: string) => Promise<MailboxActionResult>;
}

function AddNameSheetBody({
  onOpenChange, bot, partnerName, snapshot, uncertainPending = false, resolveBotName, onSubmit,
}: Omit<AddNameSheetProps, 'open'>) {
  const { t } = useTranslation();
  const noteInputId = useId();
  const noteHintId = useId();
  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submittedName, setSubmittedName] = useState<string | null>(null);
  const [serverError, setServerError] = useState<{ refusal: MailboxRefusal; timedOut?: boolean } | null>(null);
  const mountedRef = useMountedRef();

  // Close the sheet once a follow-up read confirms the submitted name now stands with this partner.
  const botEntry = snapshot?.bots.find((b) => b.bot === bot) ?? null;
  const submittedNowPresent =
    submittedName !== null && activeMailboxNames(botEntry).some((item) => item.name === submittedName);
  useEffect(() => {
    if (submittedNowPresent) onOpenChange(false);
  }, [onOpenChange, submittedNowPresent]);

  const serverRefusal = serverError?.refusal ?? null;
  const selfChanged = isChangedForBot(serverRefusal, bot);
  const activeNameRefusal =
    validateMailboxName(name, snapshot, bot) ?? (!selfChanged && isNameRefusal(serverRefusal) ? serverRefusal : null);
  const submitErrorText = serverError?.timedOut
    ? (uncertainPending ? t('contacts.mailFriends.refusal.timedOut') : t('letters.mailbox.addName.failed'))
    : selfChanged
      ? t('contacts.mailFriends.refusal.changed')
      : serverRefusal && !isNameRefusal(serverRefusal)
        ? t('letters.mailbox.addName.failed')
        : null;
  const canSubmit = !submitting && name.length > 0 && activeNameRefusal === null;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    const targetName = name;
    setSubmitting(true);
    setSubmittedName(targetName);
    setServerError(null);
    const result = await onSubmit(targetName, note.trim());
    if (!mountedRef.current) return;
    setSubmitting(false);
    if (result.ok) onOpenChange(false);
    else setServerError({ refusal: result.refusal, timedOut: result.timedOut });
  };

  return (
    <MailboxFormSheet
      title={t('letters.mailbox.addName.title', { partner: partnerName })}
      footer={t('letters.mailbox.addName.footer')}
      errorText={submitErrorText}
      submitLabel={submitting ? t('letters.mailbox.addName.submitting') : t('letters.mailbox.addName.submit')}
      canSubmit={canSubmit}
      onSubmit={handleSubmit}
    >
      <MailboxNameField
        label={t('letters.mailbox.addName.nameLabel')}
        placeholder={t('letters.mailbox.addName.namePlaceholder')}
        value={name}
        onChange={(v) => { setName(v); setSubmittedName(null); if (serverError) setServerError(null); }}
        disabled={submitting}
        nameRefusal={activeNameRefusal}
        resolveBotName={resolveBotName}
        previewAvibe={addressHost(snapshot)}
        previewLabel={t('letters.mailbox.open.wholeAddress')}
        previewDimmed={name.length === 0 || activeNameRefusal !== null}
        middle={(
          <div className="flex flex-col gap-1.5">
            <label htmlFor={noteInputId} className="text-xs font-medium text-muted">{t('letters.mailbox.addName.noteLabel')}</label>
            <Input
              id={noteInputId}
              value={note}
              onChange={(e) => { setNote(e.target.value); setSubmittedName(null); if (submitErrorText) setServerError(null); }}
              onKeyDown={preventComposingEnter}
              placeholder={t('letters.mailbox.addName.notePlaceholder')}
              maxLength={MAILBOX_NOTE_MAX_LENGTH}
              disabled={submitting}
              aria-describedby={noteHintId}
              className="h-11 text-base"
            />
            <p id={noteHintId} className="text-xs leading-relaxed text-muted">{t('letters.mailbox.addName.noteHint')}</p>
          </div>
        )}
      />
    </MailboxFormSheet>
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
  outside?: boolean;
  uncertainPending?: boolean;
  writesFromUncertain?: boolean;
  onChangeName: (input: { name: string; note?: string; writes_from?: boolean }) => Promise<MailboxActionResult>;
  onDeleteName: (name: string) => Promise<MailboxActionResult>;
  onRefresh?: () => void;
  onDeleted?: () => void;
}

function NameDetailSheetBody({
  onOpenChange, avibe, item, activeCount, outside = false, uncertainPending = false, writesFromUncertain = false, onChangeName, onDeleteName, onRefresh, onDeleted,
}: Omit<NameDetailSheetProps, 'open' | 'item'> & { item: PartnerMailboxName }) {
  const { t } = useTranslation();
  const noteInputId = useId();
  const deleteTitleId = useId();
  const deleteBodyId = useId();
  const titleNodeRef = useRef<HTMLSpanElement | null>(null);
  const confirmBoxRef = useRef<HTMLDivElement | null>(null);
  const confirmTitleRef = useRef<HTMLHeadingElement | null>(null);
  const keepBtnRef = useRef<HTMLButtonElement | null>(null);
  const itemRef = useLatestRef(item);
  const mountedRef = useMountedRef();
  const copyFeedback = useCopyAddressFeedback();

  const [editingNote, setEditingNote] = useState(false);
  const [noteDraft, setNoteDraft] = useState('');
  const [submittedNote, setSubmittedNote] = useState<{ value: string; item: PartnerMailboxName } | null>(null);
  const [savingNote, setSavingNote] = useState(false);
  const [savingWritesFrom, setSavingWritesFrom] = useState(false);
  const [writesFromHint, setWritesFromHint] = useState<string | null>(null);
  const [changeErrorState, setChangeErrorState] = useState<{ message: string; fallback?: string } | null>(null);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteErrorState, setDeleteErrorState] = useState<{ message: string; fallback?: string } | null>(null);

  const [prevWritesFrom, setPrevWritesFrom] = useState(item.writes_from);
  if (prevWritesFrom !== item.writes_from) {
    setPrevWritesFrom(item.writes_from);
    if (changeErrorState !== null) setChangeErrorState(null);
  }
  // Close the note editor once a follow-up read replaces `item` with the note the user wrote.
  if (editingNote && submittedNote !== null && item !== submittedNote.item && item.note === submittedNote.value) {
    setEditingNote(false);
    setSubmittedNote(null);
    if (changeErrorState !== null) setChangeErrorState(null);
  }

  const changeError = changeErrorState
    ? changeErrorState.fallback && !uncertainPending
      ? changeErrorState.fallback
      : changeErrorState.message
    : null;
  const deleteError = deleteErrorState
    ? deleteErrorState.fallback && !uncertainPending
      ? deleteErrorState.fallback
      : deleteErrorState.message
    : null;

  useEffect(() => {
    if (!confirmDeleteOpen) return;
    confirmBoxRef.current?.scrollIntoView?.({ block: 'nearest' });
    if (item.writes_from) confirmTitleRef.current?.focus();
    else keepBtnRef.current?.focus();
  }, [confirmDeleteOpen, item.writes_from]);

  const fullAddress = formatFullAddress(item.name, avibe);
  const canDeleteName = activeCount > 1;
  const writesGuard = () =>
    activeCount <= 1 ? t('letters.mailbox.nameDetail.writesFromOnlyName') : t('letters.mailbox.nameDetail.writesFromMustKeepOne');

  const handleSaveNote = async (e?: FormEvent) => {
    e?.preventDefault();
    if (savingNote) return;
    const trimmed = noteDraft.trim();
    const targetItem = item;
    setSavingNote(true);
    setChangeErrorState(null);
    const result = await onChangeName({ name: targetItem.name, note: trimmed });
    if (!mountedRef.current) return;
    setSavingNote(false);
    if (result.ok) {
      setEditingNote(false);
      setSubmittedNote(null);
    } else if (result.timedOut) {
      if (itemRef.current !== targetItem && itemRef.current.note === trimmed) {
        setEditingNote(false);
        setSubmittedNote(null);
      } else {
        setSubmittedNote({ value: trimmed, item: itemRef.current });
        setChangeErrorState({
          message: t('contacts.mailFriends.refusal.timedOut'),
          fallback: t('letters.mailbox.nameDetail.changeFailed'),
        });
      }
    } else if (result.refusal.error === 'changed') {
      if (itemRef.current !== targetItem && itemRef.current.note === trimmed) {
        setEditingNote(false);
        setSubmittedNote(null);
      } else {
        setSubmittedNote({ value: trimmed, item: itemRef.current });
        setChangeErrorState({ message: t('contacts.mailFriends.refusal.changed') });
      }
    } else {
      setChangeErrorState({ message: t('letters.mailbox.nameDetail.changeFailed') });
    }
  };

  const handleToggleWritesFrom = async (next: boolean) => {
    if (savingWritesFrom || writesFromUncertain) return;
    if (!next && item.writes_from) { setWritesFromHint(writesGuard()); return; }
    setWritesFromHint(null);
    setChangeErrorState(null);
    setSavingWritesFrom(true);
    const result = await onChangeName({ name: item.name, writes_from: true });
    if (!mountedRef.current) return;
    setSavingWritesFrom(false);
    if (!result.ok) {
      if (result.timedOut) {
        setChangeErrorState({
          message: t('contacts.mailFriends.refusal.timedOut'),
          fallback: t('letters.mailbox.nameDetail.changeFailed'),
        });
      } else if (result.refusal.error === 'changed') {
        setChangeErrorState({ message: t('contacts.mailFriends.refusal.changed') });
      } else if (result.refusal.error === 'last_name') {
        setWritesFromHint(writesGuard());
      } else {
        setChangeErrorState({ message: t('letters.mailbox.nameDetail.changeFailed') });
      }
    }
  };

  const handleDeleteConfirm = async () => {
    if (deleting || item.writes_from) return;
    setDeleting(true);
    setDeleteErrorState(null);
    const result = await onDeleteName(item.name);
    if (result.ok) {
      onDeleted?.();
      if (mountedRef.current) {
        setDeleting(false);
        onOpenChange(false);
      }
      return;
    }
    if (!mountedRef.current) return;
    setDeleting(false);
    if (result.timedOut) {
      setDeleteErrorState({
        message: t('contacts.mailFriends.refusal.timedOut'),
        fallback: t('letters.mailbox.nameDetail.deleteFailed'),
      });
    } else if (result.refusal.error === 'changed') {
      setDeleteErrorState({ message: t('contacts.mailFriends.refusal.changed') });
    } else if (result.refusal.error === 'writes_from') {
      setDeleteErrorState({ message: t('letters.mailbox.nameDetail.deleteConfirmMustSwitch') });
    } else if (result.refusal.error === 'last_name') {
      setDeleteErrorState({ message: t('letters.mailbox.nameDetail.deleteConfirmLastName') });
    } else {
      setDeleteErrorState({ message: t('letters.mailbox.nameDetail.deleteFailed') });
    }
  };

  const copied = copyFeedback.copiedKey === item.name;
  return (
    <DialogContent
      keepOnOutsideClick={editingNote}
      closeLabel={t('common.close')}
      onEscapeKeyDown={(e) => {
        if (isComposingKey(e)) { e.preventDefault(); return; }
        if (editingNote) {
          e.preventDefault();
          if (!savingNote) { setEditingNote(false); setSubmittedNote(null); setChangeErrorState(null); }
        }
      }}
      className="max-w-md"
    >
      <DialogHeader><DialogTitle className="font-mono [overflow-wrap:anywhere]"><span ref={titleNodeRef}><AddressText value={fullAddress} /></span></DialogTitle></DialogHeader>
        <ShortAddressLine address={fullAddress} feedback={copyFeedback} className="-mt-2" />
      <div className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        <div className="flex flex-col gap-2 px-3.5 py-2.5">
          {editingNote ? (
            <form onSubmit={(e) => void handleSaveNote(e)} className="flex flex-col gap-2">
              <label htmlFor={noteInputId} className="text-xs text-muted">{t('letters.mailbox.nameDetail.noteLabel')}</label>
              <Input
                id={noteInputId}
                value={noteDraft}
                onChange={(e) => { setNoteDraft(e.target.value); setSubmittedNote(null); }}
                onKeyDown={preventComposingEnter}
                maxLength={MAILBOX_NOTE_MAX_LENGTH}
                placeholder={t('letters.mailbox.addName.notePlaceholder')}
                disabled={savingNote}
                autoFocus
                className="h-9 text-sm"
              />
              <div className="flex items-center gap-2">
                <Button type="submit" variant="secondary" size="xs" disabled={savingNote}>{t('letters.mailbox.nameDetail.saveNote')}</Button>
                <Button type="button" variant="ghost" size="xs" disabled={savingNote} onClick={() => { setEditingNote(false); setSubmittedNote(null); setChangeErrorState(null); }}>
                  {t('letters.mailbox.nameDetail.cancelEdit')}
                </Button>
              </div>
            </form>
          ) : (
            <button
              type="button"
              onClick={() => { setNoteDraft(item.note); setSubmittedNote(null); setChangeErrorState(null); setEditingNote(true); }}
              className="-mx-3.5 -my-2.5 flex items-center gap-3 px-3.5 py-2.5 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <span className="w-20 shrink-0 text-xs text-muted">{t('letters.mailbox.nameDetail.noteLabel')}</span>
              <span className={cn('min-w-0 flex-1 break-words text-sm leading-relaxed', item.note ? 'text-foreground' : 'text-muted')}>
                {item.note || t('letters.mailbox.nameDetail.noNote')}
              </span>
            </button>
          )}
        </div>

        <div className="flex flex-col gap-1 px-3.5 py-2.5">
          <div className="flex items-center gap-3">
            <span className="min-w-0 flex-1 text-sm text-foreground">{t('letters.mailbox.nameDetail.writesFromLabel')}</span>
            {writesFromUncertain ? (
              onRefresh ? (
                <Button type="button" variant="ghost" size="xs" onClick={onRefresh}>
                  {t('letters.mailbox.card.retry')}
                </Button>
              ) : null
            ) : (
              <Switch checked={item.writes_from} onCheckedChange={(next) => void handleToggleWritesFrom(next)} label={t('letters.mailbox.nameDetail.writesFromLabel')} size="md" disabled={savingWritesFrom} />
            )}
          </div>
          {writesFromHint ? <p role="status" className="text-xs leading-relaxed text-muted">{writesFromHint}</p> : null}
        </div>

        {typeof item.used === 'number' ? (
          <div className="flex items-center gap-3 px-3.5 py-2.5">
            <span className="w-20 shrink-0 text-xs text-muted">{t('letters.mailbox.nameDetail.usedLabel')}</span>
            <span className="min-w-0 flex-1 text-sm leading-relaxed text-foreground">
              {item.used === 0 ? t('letters.mailbox.nameDetail.usedNone') : t('letters.mailbox.nameDetail.usedCount', { count: item.used })}
            </span>
          </div>
        ) : null}
      </div>

      {changeError ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{changeError}</p> : null}
      <DialogDescription className="text-xs leading-relaxed text-muted">{t('letters.mailbox.nameDetail.cannotRename')}</DialogDescription>
      <p role="status" aria-live="polite" className={copyFeedback.selectFallback ? 'text-xs text-muted' : 'sr-only'}>
        {copyFeedback.selectFallback ? t('letters.mailbox.card.selectToCopy') : ''}
      </p>

      <div className="flex items-center gap-2">
        <Button type="button" variant="secondary" size="sm" onClick={() => void copyFeedback.copy(fullAddress, item.name, titleNodeRef.current)}>
          {copied ? <Check aria-hidden="true" className="size-4 text-mint-ink" /> : <Copy aria-hidden="true" className="size-4" />}
          <span>{copied ? t('letters.mailbox.nameDetail.copied') : t('letters.mailbox.nameDetail.copy')}</span>
        </Button>
        {canDeleteName ? (
          <Button type="button" variant="ghost" size="sm" className="ml-auto text-destructive-ink" onClick={() => { setChangeErrorState(null); setDeleteErrorState(null); setConfirmDeleteOpen(true); }}>
            {t('letters.mailbox.nameDetail.deleteAction')}
          </Button>
        ) : null}
      </div>

      {confirmDeleteOpen && canDeleteName ? (
        <div ref={confirmBoxRef} role="region" aria-labelledby={deleteTitleId} aria-describedby={deleteBodyId} className="flex flex-col gap-2 rounded-xl border border-edge bg-field px-3.5 py-3">
          <h3 id={deleteTitleId} ref={confirmTitleRef} tabIndex={-1} className="rounded break-words [overflow-wrap:anywhere] text-sm font-semibold text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring">
            {t('letters.mailbox.nameDetail.deleteConfirmTitle', { address: fullAddress })}
          </h3>
          {item.writes_from ? (
            <p id={deleteBodyId} className="text-sm leading-relaxed text-muted">{t('letters.mailbox.nameDetail.deleteConfirmMustSwitch')}</p>
          ) : (
            <>
              <p id={deleteBodyId} className="text-sm leading-relaxed text-muted">{t(outside ? 'letters.mailbox.nameDetail.deleteConfirmBodyOutside' : 'letters.mailbox.nameDetail.deleteConfirmBody')}</p>
              {deleteError ? <p role="alert" className="text-xs leading-relaxed text-destructive-ink">{deleteError}</p> : null}
              <div className="flex gap-2">
                <Button type="button" variant="secondary" size="sm" className="text-destructive-ink" disabled={deleting} onClick={() => void handleDeleteConfirm()}>
                  {t('letters.mailbox.nameDetail.deleteConfirm')}
                </Button>
                <Button ref={keepBtnRef} type="button" variant="secondary" size="sm" disabled={deleting} onClick={() => { setConfirmDeleteOpen(false); setDeleteErrorState(null); }}>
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
      {isOpen && item ? <NameDetailSheetBody key={item.name} onOpenChange={onOpenChange} item={item} {...rest} /> : null}
    </Dialog>
  );
}
