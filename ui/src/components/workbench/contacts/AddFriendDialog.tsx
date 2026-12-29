// 「加为好友」 (Add friend) dialog (`spec-contacts.md`: add, add-not-found, add-off, add-already, add-own, add-mail).
// Debounced 500 ms `find` lookup (one at a time, stale answers discarded, retry button on `later`/`limit`),
// optional 64-char name, 100-char plain-text note, 「打开它」 for known entries, and address-bound
// `confirm` round-trip so a late answer can never confirm or close a different draft.
import { type FormEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, Info, TriangleAlert, UserPlus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_NOTE_MAX_LENGTH,
  type FriendFindResult,
  type FriendKnownKind,
  type FriendSender,
  type FriendsRefusal,
  type LetterFriend,
  type LetterSentRequest,
} from '@/components/workbench/letters/friendsApi';
import { AVIBE_MAIL_SUFFIX, PAIR_AVIBE_HREF } from '@/components/workbench/letters/partnerMailboxApi';
import type {
  FriendsActionResult,
  FriendsFindActionResult,
} from '@/components/workbench/letters/useFriends';
import { isComposingKey } from '@/lib/imeComposition';
import { cn } from '@/lib/utils';

import { ContactsActionLink } from './contactsPrimitives';
import {
  formatFriendsRefusal,
  sanitizeFriendNameInput,
  sanitizeFriendNoteInput,
  sanitizeStrangerName,
} from './friendsModel';

const FIND_DEBOUNCE_MS = 500;

type FindLookupState =
  | { status: 'idle' }
  | { status: 'incomplete'; query: string }
  | { status: 'email'; query: string }
  | { status: 'checking'; query: string }
  | { status: 'result'; query: string; data: FriendFindResult }
  | { status: 'refused'; query: string; refusal: FriendsRefusal };

type AddRefusalState = {
  address: string;
  refusal: FriendsRefusal;
  timedOut?: boolean;
};

export interface AddFriendDialogProps {
  open: boolean;
  /** Filled in as it opens, e.g. from a stranger's letter. */
  initialAddress?: string;
  onOpenChange: (open: boolean) => void;
  submitting?: boolean;
  onFindFriend?: (address: string, signal?: AbortSignal) => Promise<FriendsFindActionResult>;
  onAddFriend: (input: {
    address: string;
    name?: string;
    note?: string;
    from?: string;
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<LetterSentRequest>>;
  /** Who can ask. The other side adds exactly the address that does, so it says which, and with more than one he can choose. */
  senders?: readonly (FriendSender & { name: string })[];
  onAdded?: (entry: LetterSentRequest) => void;
  /** Absent where ordinary addresses cannot be added. */
  onAddPerson?: (input: { address: string; name?: string }) => Promise<FriendsActionResult<LetterFriend>>;
  /** Another partner of a friend's Avibe: nobody is asked for it either. */
  onAddBeside?: (input: { address: string; name?: string }) => Promise<FriendsActionResult<LetterFriend>>;
  onAddedPerson?: (entry: LetterFriend) => void;
  onOpenKnown?: (target: { kind: FriendKnownKind; id: string }) => void;
  /** SPA navigator (passes `settingsOverlayContinuationState` for Settings links). */
  onNavigate?: (href: string) => void;
}

const preventComposingEnter = (event: KeyboardEvent<HTMLInputElement>) => {
  if (event.key === 'Enter' && isComposingKey(event)) event.preventDefault();
};

function splitAddressHalves(trimmed: string): { local: string; avibe: string; isEmail: boolean } | null {
  const at = trimmed.indexOf('@');
  if (at <= 0 || at === trimmed.length - 1 || at !== trimmed.lastIndexOf('@')) return null;
  const local = trimmed.slice(0, at);
  const rawHost = trimmed.slice(at + 1);
  const lowerHost = rawHost.toLowerCase();
  const stripped = lowerHost.endsWith(AVIBE_MAIL_SUFFIX)
    ? lowerHost.slice(0, -AVIBE_MAIL_SUFFIX.length)
    : lowerHost;
  // `qa@harbor.avibe.email` is a full Avibe address (server strips `.avibe.email`); any other dot is mail.
  const isEmail = stripped.length === 0 || stripped.includes('.');
  return { local, avibe: stripped || rawHost, isEmail };
}

export function AddFriendDialog({
  open,
  initialAddress = '',
  onOpenChange,
  submitting = false,
  onFindFriend,
  onAddFriend,
  senders = [],
  onAdded,
  onAddPerson,
  onAddBeside,
  onAddedPerson,
  onOpenKnown,
  onNavigate,
}: AddFriendDialogProps) {
  const { t } = useTranslation();
  const addressId = useId();
  const nameId = useId();
  const noteId = useId();
  const [address, setAddress] = useState(initialAddress);
  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [chosen, setChosen] = useState<string | null>(null);
  const sender = senders.find((item) => item.bot === chosen) ?? senders[0];
  const [refusalState, setRefusalState] = useState<AddRefusalState | null>(null);
  const [findState, setFindState] = useState<FindLookupState>({ status: 'idle' });
  const [findRetryNonce, setFindRetryNonce] = useState(0);

  const mountedRef = useRef(true);
  const findSeqRef = useRef(0);
  const findAbortRef = useRef<AbortController | null>(null);
  const submitSeqRef = useRef(0);
  const onFindRef = useRef(onFindFriend);
  const onAddPersonRef = useRef(onAddPerson);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      submitSeqRef.current += 1;
      findSeqRef.current += 1;
      findAbortRef.current?.abort();
      findAbortRef.current = null;
    };
  }, []);

  useEffect(() => {
    onFindRef.current = onFindFriend;
    onAddPersonRef.current = onAddPerson;
  }, [onAddPerson, onFindFriend]);

  // Debounced 500ms lookup: one in flight at a time, any late answer for older words is discarded.
  useEffect(() => {
    const cancelInFlight = () => {
      findSeqRef.current += 1;
      findAbortRef.current?.abort();
      findAbortRef.current = null;
    };

    if (!open || !onFindRef.current) {
      cancelInFlight();
      return;
    }

    const trimmed = address.trim();
    if (!trimmed) {
      cancelInFlight();
      queueMicrotask(() => {
        if (mountedRef.current) setFindState({ status: 'idle' });
      });
      return;
    }

    const halves = splitAddressHalves(trimmed);
    const delayMs = findRetryNonce > 0 ? 0 : FIND_DEBOUNCE_MS;
    const timer = window.setTimeout(() => {
      cancelInFlight();
      if (!halves) {
        setFindState({ status: 'incomplete', query: trimmed });
        return;
      }
      if (halves.isEmail && !onAddPersonRef.current) {
        setFindState({ status: 'email', query: trimmed });
        return;
      }
      const seq = findSeqRef.current;
      const controller = new AbortController();
      findAbortRef.current = controller;
      setFindState({ status: 'checking', query: trimmed });

      const findFn = onFindRef.current;
      if (!findFn) return;
      void findFn(trimmed, controller.signal)
        .then((res) => {
          if (!mountedRef.current || seq !== findSeqRef.current || controller.signal.aborted) return;
          if (res.ok) {
            setFindState({ status: 'result', query: trimmed, data: res.data });
          } else {
            setFindState({ status: 'refused', query: trimmed, refusal: res.refusal });
          }
        })
        .catch(() => {
          if (!mountedRef.current || seq !== findSeqRef.current || controller.signal.aborted) return;
          setFindState({ status: 'refused', query: trimmed, refusal: { error: 'later' } });
        });
    }, delayMs);

    return () => {
      window.clearTimeout(timer);
      cancelInFlight();
    };
  }, [address, open, findRetryNonce]);

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      findSeqRef.current += 1;
      submitSeqRef.current += 1;
      findAbortRef.current?.abort();
      findAbortRef.current = null;
      setAddress('');
      setName('');
      setNote('');
      setChosen(null);
      setRefusalState(null);
      setFindState({ status: 'idle' });
      setFindRetryNonce(0);
    }
    onOpenChange(next);
  };

  const trimmedAddress = address.trim();
  const activeRefusal = refusalState?.address === trimmedAddress ? refusalState : null;
  const refusal = activeRefusal?.refusal ?? null;
  const halves = splitAddressHalves(trimmedAddress);
  const currentFind =
    findState.status === 'result' && findState.query === trimmedAddress
      ? findState.data
      : null;
  const currentFindRefusal =
    findState.status === 'refused' && findState.query === trimmedAddress
      ? findState.refusal
      : null;
  const isChecking = findState.status === 'checking' && findState.query === trimmedAddress;

  // An ordinary address, or another partner of a friend's Avibe: nobody is asked, so there is no word to send along either.
  const person = currentFind?.result === 'outside' && onAddPerson ? currentFind : null;
  const beside = currentFind?.result === 'beside' && onAddBeside ? currentFind : null;
  const atOnce = person ?? beside;

  const submitPerson = async () => {
    const add = person ? onAddPerson : onAddBeside;
    if (!atOnce || !add || submitting) return;
    const seq = ++submitSeqRef.current;
    setRefusalState(null);
    const cleanedName = sanitizeFriendNameInput(name).trim();
    const res = await add({ address: atOnce.address, ...(cleanedName ? { name: cleanedName } : {}) });
    if (!mountedRef.current || seq !== submitSeqRef.current) return;
    if (res.ok) {
      handleOpenChange(false);
      onAddedPerson?.(res.data);
      return;
    }
    setRefusalState({ address: trimmedAddress, refusal: res.refusal, timedOut: res.timedOut });
  };

  const submitRequest = async (confirmed = false) => {
    if (!trimmedAddress || submitting) return;
    if (onFindFriend && currentFind?.result !== 'found') return;
    // A changed-key confirmation belongs strictly to the exact address it was given for.
    const submittedAddress = confirmed ? activeRefusal?.address : trimmedAddress;
    if (!submittedAddress) return;
    if (confirmed && (activeRefusal?.refusal.error !== 'confirm' || submittedAddress !== trimmedAddress)) {
      return;
    }

    const seq = ++submitSeqRef.current;
    setRefusalState(null);
    const cleanedName = sanitizeFriendNameInput(name).trim();
    const cleanedNote = sanitizeFriendNoteInput(note).trim();
    const res = await onAddFriend({
      address: submittedAddress,
      ...(cleanedName ? { name: cleanedName } : {}),
      ...(cleanedNote ? { note: cleanedNote } : {}),
      ...(sender ? { from: sender.bot } : {}),
      ...(confirmed ? { confirmed: true } : {}),
    });
    if (!mountedRef.current || seq !== submitSeqRef.current) return;
    if (res.ok) {
      handleOpenChange(false);
      onAdded?.(res.data);
      return;
    }
    setRefusalState({
      address: submittedAddress,
      refusal: res.refusal,
      timedOut: res.timedOut,
    });
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (currentFind?.result === 'known' && onOpenKnown) {
      const target = { kind: currentFind.kind, id: currentFind.id };
      handleOpenChange(false);
      onOpenKnown(target);
      return;
    }
    if (atOnce) {
      void submitPerson();
      return;
    }
    void submitRequest(false);
  };

  // Compute live lookup status line under the address field.
  // What the look-up found, in the form of a letter's line of facts: a sign, then the words. Mint for a place
  // that is there, gold for a warning; `sign: false` for what is no finding (still looking, or how to write it).
  let findLine: { text: string; tone: 'ok' | 'plain' | 'warning'; sign?: false; canRetry?: boolean } | null = null;
  if (isChecking) {
    findLine = { text: t('contacts.mailFriends.add.findChecking'), tone: 'plain', sign: false };
  } else if (findState.status === 'incomplete' && findState.query === trimmedAddress) {
    findLine = { text: t('contacts.mailFriends.add.findNeedBothHalves'), tone: 'plain', sign: false };
  } else if (findState.status === 'email' && findState.query === trimmedAddress) {
    findLine = { text: t('contacts.mailFriends.add.findEmailUnsupported'), tone: 'plain' };
  } else if (currentFind?.result === 'found') {
    if (currentFind.former) {
      findLine = {
        text: t('contacts.mailFriends.requests.warningFormerAvibe', { avibe: currentFind.avibe }),
        tone: 'warning',
      };
    } else if (currentFind.same_owner === true) {
      // Scene add-own: plain text (not green).
      findLine = { text: t('contacts.mailFriends.add.findOwn'), tone: 'plain' };
    } else {
      findLine = {
        text: t('contacts.mailFriends.add.findFound', {
          avibe: currentFind.avibe,
          local: halves?.local ?? '',
        }),
        tone: 'ok',
      };
    }
  } else if (person) {
    findLine = { text: t('contacts.mailFriends.add.findOutside'), tone: 'plain' };
  } else if (beside) {
    findLine = { text: t('contacts.mailFriends.add.findBeside', { avibe: beside.avibe }), tone: 'ok' };
  } else if (currentFind?.result === 'self') {
    findLine = { text: t('contacts.mailFriends.add.findSelf'), tone: 'plain' };
  } else if (currentFind?.result === 'known') {
    if (currentFind.kind === 'friend') {
      const cleanKnownName = currentFind.name ? sanitizeStrangerName(currentFind.name).trim() : '';
      findLine = {
        text: t('contacts.mailFriends.add.findKnownFriend', {
          name: cleanKnownName || trimmedAddress,
        }),
        tone: 'plain',
      };
    } else if (currentFind.kind === 'sent') {
      findLine = { text: t('contacts.mailFriends.add.findKnownSent'), tone: 'plain' };
    } else if (currentFind.kind === 'request') {
      findLine = { text: t('contacts.mailFriends.add.findKnownRequest'), tone: 'plain' };
    } else {
      findLine = { text: t('contacts.mailFriends.add.findKnownBlocked'), tone: 'plain' };
    }
  } else if (currentFindRefusal) {
    const canRetry = currentFindRefusal.error === 'later' || currentFindRefusal.error === 'limit';
    findLine = {
      text: formatFriendsRefusal(currentFindRefusal, t, {
        context: 'find',
        avibe: halves?.avibe,
      }),
      tone: 'plain',
      canRetry,
      // How an address is written is no finding, here as for an address with one half.
      ...(currentFindRefusal.error === 'invalid_address' ? { sign: false as const } : {}),
    };
  }

  const FindSign =
    !findLine || findLine.sign === false ? null : findLine.tone === 'ok' ? Check : findLine.tone === 'warning' ? TriangleAlert : Info;

  const isConfirm = refusal?.error === 'confirm';
  const activePairRefusal =
    refusal?.error === 'not_paired' || refusal?.error === 'pair_again'
      ? refusal
      : currentFindRefusal?.error === 'not_paired' || currentFindRefusal?.error === 'pair_again'
        ? currentFindRefusal
        : null;

  const isKnownWithOpener = currentFind?.result === 'known' && Boolean(onOpenKnown);
  const canSubmitAdd = onFindFriend
    ? (currentFind?.result === 'found' || atOnce !== null) && !submitting
    : Boolean(trimmedAddress) && !submitting;

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t(atOnce ? 'contacts.mailFriends.add.titleOutside' : 'contacts.mailFriends.add.title')}</DialogTitle>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <label htmlFor={addressId} className="text-xs font-medium text-muted">
              {t('contacts.mailFriends.add.addressLabel')}
            </label>
            <Input
              id={addressId}
              value={address}
              disabled={submitting}
              onChange={(event) => {
                submitSeqRef.current += 1;
                setAddress(event.target.value);
                setFindRetryNonce(0);
                if (refusalState) setRefusalState(null);
              }}
              onKeyDown={preventComposingEnter}
              placeholder={t('contacts.mailFriends.add.addressPlaceholder')}
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              className="font-mono"
            />
            {/* While the question below asks about the same thing, the line above it is silent: a warning stands once. */}
            {findLine && !isConfirm ? (
              <div className="flex flex-wrap items-center gap-2">
                <p
                  role="status"
                  className={cn(
                    'flex min-w-0 items-start gap-2 text-xs leading-relaxed [overflow-wrap:anywhere]',
                    findLine.tone === 'ok' ? 'text-mint-ink' : findLine.tone === 'warning' ? 'text-gold-ink' : 'text-muted',
                  )}
                >
                  {FindSign ? <FindSign aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" /> : null}
                  {findLine.text}
                </p>
                {findLine.canRetry ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    className="h-auto px-1.5 py-0.5 text-xs text-foreground"
                    disabled={submitting}
                    onClick={() => setFindRetryNonce((n) => n + 1)}
                  >
                    {t('contacts.mailFriends.add.retryFind')}
                  </Button>
                ) : null}
              </div>
            ) : null}
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor={nameId} className="text-xs font-medium text-muted">
              {t('contacts.mailFriends.add.nameLabel')}
            </label>
            <Input
              id={nameId}
              value={name}
              disabled={submitting}
              maxLength={FRIEND_NAME_MAX_LENGTH}
              onChange={(event) => {
                setName(sanitizeFriendNameInput(event.target.value));
                if (refusal?.error === 'invalid_request') setRefusalState(null);
              }}
              onKeyDown={preventComposingEnter}
              placeholder={(person?.name && sanitizeStrangerName(person.name).trim()) || t('contacts.mailFriends.add.namePlaceholder')}
            />
          </div>

          <div className={cn('flex flex-col gap-1.5', atOnce && 'hidden')}>
            <label htmlFor={noteId} className="text-xs font-medium text-muted">
              {t('contacts.mailFriends.add.noteLabel')}
            </label>
            <Input
              id={noteId}
              value={note}
              disabled={submitting}
              maxLength={FRIEND_NOTE_MAX_LENGTH}
              onChange={(event) => {
                setNote(sanitizeFriendNoteInput(event.target.value));
                if (refusal?.error === 'invalid_request') setRefusalState(null);
              }}
              onKeyDown={preventComposingEnter}
              placeholder={t('contacts.mailFriends.add.notePlaceholder')}
            />
          </div>

          {atOnce || !sender ? null : senders.length === 1 ? (
            <p className="text-xs leading-relaxed text-muted [overflow-wrap:anywhere]">{t('contacts.mailFriends.add.sentFrom', { address: sender.address })}</p>
          ) : (
            // The line itself is what he taps: the list of the system lies over it, unseen, so it opens as every other one does here and on a phone.
            <div className="relative inline-flex max-w-full items-center gap-1 self-start rounded-md text-xs leading-relaxed text-muted focus-within:ring-2 focus-within:ring-ring hover:text-foreground">
              <span aria-hidden="true" className="min-w-0 [overflow-wrap:anywhere]">{t('contacts.mailFriends.add.sentFrom', { address: sender.address })}</span>
              <ChevronDown aria-hidden="true" className="size-3.5 shrink-0" />
              <select
                aria-label={t('contacts.mailFriends.add.sentFromLabel')}
                className="absolute inset-0 size-full cursor-pointer opacity-0"
                value={sender.bot}
                disabled={submitting}
                onChange={(event) => setChosen(event.target.value)}
              >
                {senders.map((item) => (
                  <option key={item.bot} value={item.bot}>{t('contacts.mailFriends.add.sentFromOption', { name: item.name, address: item.address })}</option>
                ))}
              </select>
            </div>
          )}

          {isConfirm ? (
            <div
              role="alert"
              className="flex flex-col gap-2.5 rounded-xl border border-gold/40 bg-field px-3.5 py-3"
            >
              <p className="whitespace-pre-line text-xs leading-relaxed text-gold-ink">
                {formatFriendsRefusal(refusal, t, { context: 'add' })}
              </p>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="brand"
                  size="sm"
                  disabled={submitting}
                  onClick={() => void submitRequest(true)}
                >
                  {t('contacts.mailFriends.add.confirmSubmit')}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={submitting}
                  onClick={() => setRefusalState(null)}
                >
                  {t('common.cancel')}
                </Button>
              </div>
            </div>
          ) : refusal ? (
            <div role="alert" className="flex flex-col gap-2 text-xs leading-relaxed text-destructive-ink">
              <p>
                {formatFriendsRefusal(refusal, t, {
                  context: 'add',
                  timedOut: activeRefusal?.timedOut,
                  avibe: halves?.avibe,
                })}
              </p>
              {activePairRefusal ? (
                <Button variant="secondary" size="xs" className="self-start" asChild>
                  <ContactsActionLink href={PAIR_AVIBE_HREF} onNavigate={onNavigate}>
                    {t('letters.mailbox.open.goPair')}
                  </ContactsActionLink>
                </Button>
              ) : null}
            </div>
          ) : activePairRefusal ? (
            <Button variant="secondary" size="xs" className="self-start" asChild>
              <ContactsActionLink href={PAIR_AVIBE_HREF} onNavigate={onNavigate}>
                {t('letters.mailbox.open.goPair')}
              </ContactsActionLink>
            </Button>
          ) : null}

          {!isConfirm ? (
            <Button
              type="submit"
              variant="brand"
              size="lg"
              className="w-full"
              disabled={isKnownWithOpener ? false : !canSubmitAdd}
            >
              {isKnownWithOpener ? null : <UserPlus aria-hidden="true" />}
              {isKnownWithOpener
                ? t('contacts.mailFriends.add.openExisting')
                : submitting
                  ? t(atOnce ? 'contacts.mailFriends.strangers.addingOutside' : 'contacts.mailFriends.add.submitting')
                  : t(atOnce ? 'contacts.mailFriends.add.submitOutside' : 'contacts.mailFriends.add.submit')}
            </Button>
          ) : null}

          {atOnce ? null : (
            <p className="text-xs leading-relaxed text-muted">
              {t('contacts.mailFriends.add.footer')}
            </p>
          )}
        </form>
      </DialogContent>
    </Dialog>
  );
}
