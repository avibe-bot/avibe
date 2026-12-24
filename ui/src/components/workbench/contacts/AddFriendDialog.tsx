// 「加为好友」 (Add friend) dialog (`spec-contacts.md`: add, add-not-found, add-off, add-already, add-own).
// Debounced 500 ms `find` lookup (one at a time, stale answers discarded), optional 64-char name,
// 100-char plain-text note, 「打开它」 for known entries, and `confirm {key_changed_on}` round-trip.
import { type FormEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_NOTE_MAX_LENGTH,
  type FriendFindResult,
  type FriendKnownKind,
  type FriendsRefusal,
  type LetterSentRequest,
} from '@/components/workbench/letters/friendsApi';
import { PAIR_AVIBE_HREF } from '@/components/workbench/letters/partnerMailboxApi';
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
} from './friendsModel';

export const FIND_DEBOUNCE_MS = 500;

type FindLookupState =
  | { status: 'idle' }
  | { status: 'incomplete' }
  | { status: 'checking'; query: string }
  | { status: 'result'; query: string; data: FriendFindResult }
  | { status: 'refused'; query: string; refusal: FriendsRefusal };

export interface AddFriendDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  submitting?: boolean;
  onFindFriend?: (address: string, signal?: AbortSignal) => Promise<FriendsFindActionResult>;
  onAddFriend: (input: {
    address: string;
    name?: string;
    note?: string;
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<LetterSentRequest>>;
  onAdded?: (entry: LetterSentRequest) => void;
  onOpenKnown?: (target: { kind: FriendKnownKind; id: string }) => void;
  /** SPA navigator (passes `settingsOverlayContinuationState` for Settings links). */
  onNavigate?: (href: string) => void;
}

const preventComposingEnter = (event: KeyboardEvent<HTMLInputElement>) => {
  if (event.key === 'Enter' && isComposingKey(event)) event.preventDefault();
};

function splitAddressHalves(trimmed: string): { local: string; avibe: string } | null {
  const at = trimmed.indexOf('@');
  if (at <= 0 || at === trimmed.length - 1 || at !== trimmed.lastIndexOf('@')) return null;
  return { local: trimmed.slice(0, at), avibe: trimmed.slice(at + 1) };
}

export function AddFriendDialog({
  open,
  onOpenChange,
  submitting = false,
  onFindFriend,
  onAddFriend,
  onAdded,
  onOpenKnown,
  onNavigate,
}: AddFriendDialogProps) {
  const { t, i18n } = useTranslation();
  const addressId = useId();
  const nameId = useId();
  const noteId = useId();
  const [address, setAddress] = useState('');
  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [refusalState, setRefusalState] = useState<{ address: string; refusal: FriendsRefusal } | null>(null);
  const [findState, setFindState] = useState<FindLookupState>({ status: 'idle' });

  const findSeqRef = useRef(0);
  const findAbortRef = useRef<AbortController | null>(null);
  const submitSeqRef = useRef(0);
  const onFindRef = useRef(onFindFriend);
  useEffect(() => {
    onFindRef.current = onFindFriend;
  }, [onFindFriend]);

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
      queueMicrotask(() => setFindState({ status: 'idle' }));
      return;
    }

    const halves = splitAddressHalves(trimmed);
    const timer = window.setTimeout(() => {
      cancelInFlight();
      if (!halves) {
        setFindState({ status: 'incomplete' });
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
          if (seq !== findSeqRef.current || controller.signal.aborted) return;
          if (res.ok) {
            setFindState({ status: 'result', query: trimmed, data: res.data });
          } else {
            setFindState({ status: 'refused', query: trimmed, refusal: res.refusal });
          }
        })
        .catch(() => {
          if (seq !== findSeqRef.current || controller.signal.aborted) return;
          setFindState({ status: 'refused', query: trimmed, refusal: { error: 'later' } });
        });
    }, FIND_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      cancelInFlight();
    };
  }, [address, open]);

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      findSeqRef.current += 1;
      submitSeqRef.current += 1;
      findAbortRef.current?.abort();
      findAbortRef.current = null;
      setAddress('');
      setName('');
      setNote('');
      setRefusalState(null);
      setFindState({ status: 'idle' });
    }
    onOpenChange(next);
  };

  const trimmedAddress = address.trim();
  const refusal = refusalState?.address === trimmedAddress ? refusalState.refusal : null;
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

  const submitRequest = async (confirmed = false) => {
    if (!trimmedAddress || submitting) return;
    if (onFindFriend && currentFind?.result !== 'found') return;
    if (confirmed && (refusalState?.address !== trimmedAddress || refusalState.refusal.error !== 'confirm')) {
      return;
    }
    const submittedAddress = trimmedAddress;
    const seq = ++submitSeqRef.current;
    setRefusalState(null);
    const cleanedName = sanitizeFriendNameInput(name).trim();
    const cleanedNote = sanitizeFriendNoteInput(note).trim();
    const res = await onAddFriend({
      address: submittedAddress,
      ...(cleanedName ? { name: cleanedName } : {}),
      ...(cleanedNote ? { note: cleanedNote } : {}),
      ...(confirmed ? { confirmed: true } : {}),
    });
    if (seq !== submitSeqRef.current) return;
    if (res.ok) {
      handleOpenChange(false);
      onAdded?.(res.data);
      return;
    }
    setRefusalState({ address: submittedAddress, refusal: res.refusal });
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (currentFind?.result === 'known' && onOpenKnown) {
      const target = { kind: currentFind.kind, id: currentFind.id };
      handleOpenChange(false);
      onOpenKnown(target);
      return;
    }
    void submitRequest(false);
  };

  // Compute live lookup status line under the address field.
  let findLine: { text: string; tone: 'ok' | 'plain' } | null = null;
  if (isChecking) {
    findLine = { text: t('contacts.mailFriends.add.findChecking'), tone: 'plain' };
  } else if (findState.status === 'incomplete' && trimmedAddress) {
    findLine = { text: t('contacts.mailFriends.add.findNeedBothHalves'), tone: 'plain' };
  } else if (currentFind?.result === 'found') {
    if (currentFind.same_owner === true) {
      findLine = { text: t('contacts.mailFriends.add.findOwn'), tone: 'ok' };
    } else {
      findLine = {
        text: t('contacts.mailFriends.add.findFound', {
          avibe: currentFind.avibe,
          local: halves?.local ?? '',
        }),
        tone: 'ok',
      };
    }
  } else if (currentFind?.result === 'self') {
    findLine = { text: t('contacts.mailFriends.add.findSelf'), tone: 'plain' };
  } else if (currentFind?.result === 'known') {
    if (currentFind.kind === 'friend') {
      findLine = {
        text: t('contacts.mailFriends.add.findKnownFriend', {
          name: currentFind.name || trimmedAddress,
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
    if (currentFindRefusal.error === 'unknown_avibe' && halves?.avibe) {
      findLine = {
        text: t('contacts.mailFriends.add.findNotFound', { avibe: halves.avibe }),
        tone: 'plain',
      };
    } else if (currentFindRefusal.error === 'later') {
      findLine = { text: t('contacts.mailFriends.add.findLater'), tone: 'plain' };
    } else {
      findLine = {
        text: formatFriendsRefusal(currentFindRefusal, t, i18n.language),
        tone: 'plain',
      };
    }
  }

  const isConfirm = refusal?.error === 'confirm';
  const activePairRefusal =
    refusal?.error === 'not_paired' || refusal?.error === 'pair_again'
      ? refusal
      : currentFindRefusal?.error === 'not_paired' || currentFindRefusal?.error === 'pair_again'
        ? currentFindRefusal
        : null;

  const isKnownWithOpener = currentFind?.result === 'known' && Boolean(onOpenKnown);
  const canSubmitAdd = onFindFriend
    ? currentFind?.result === 'found' && !submitting
    : Boolean(trimmedAddress) && !submitting;

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('contacts.mailFriends.add.title')}</DialogTitle>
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
                if (refusalState) setRefusalState(null);
              }}
              onKeyDown={preventComposingEnter}
              placeholder={t('contacts.mailFriends.add.addressPlaceholder')}
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              className="font-mono"
            />
            {findLine ? (
              <p
                role="status"
                className={cn(
                  'text-xs leading-relaxed',
                  findLine.tone === 'ok' ? 'text-mint-ink' : 'text-muted',
                )}
              >
                {findLine.text}
              </p>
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
              placeholder={t('contacts.mailFriends.add.namePlaceholder')}
            />
          </div>

          <div className="flex flex-col gap-1.5">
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

          {isConfirm ? (
            <div
              role="alert"
              className="flex flex-col gap-2.5 rounded-xl border border-gold/40 bg-field px-3.5 py-3"
            >
              <p className="text-xs leading-relaxed text-gold-ink">
                {t('contacts.mailFriends.add.confirmKeyChanged')}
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
              <p>{formatFriendsRefusal(refusal, t, i18n.language)}</p>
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
              {isKnownWithOpener
                ? t('contacts.mailFriends.add.openExisting')
                : submitting
                  ? t('contacts.mailFriends.add.submitting')
                  : t('contacts.mailFriends.add.submit')}
            </Button>
          ) : null}

          <p className="text-xs leading-relaxed text-muted">
            {t('contacts.mailFriends.add.footer')}
          </p>
        </form>
      </DialogContent>
    </Dialog>
  );
}
