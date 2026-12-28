// 「改名字和备注」 sheet (`kit/abilities.tsx` TagsSheet without labels, exact copy from UI lead):
// edits `name` (<=64 chars, empty restores its own name) and `remark` (<=200 chars) on this Avibe only.
// On any refusal (including `changed`), the sheet stays open with the user's draft intact.
import { type FormEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_REMARK_MAX_LENGTH,
  type FriendsEditOutcome,
  type LetterFriend,
} from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { isComposingKey } from '@/lib/imeComposition';

import {
  formatFriendsRefusal,
  sanitizeDisplayText,
  sanitizeFriendNameInput,
  sanitizeFriendRemarkInput,
} from './friendsModel';

export interface EditFriendDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  friend: LetterFriend;
  saving?: boolean;
  onSave: (input: {
    id: string;
    name?: string;
    remark?: string;
  }) => Promise<FriendsActionResult<FriendsEditOutcome>>;
}

const preventComposingEnter = (event: KeyboardEvent<HTMLInputElement>) => {
  if (event.key === 'Enter' && isComposingKey(event)) event.preventDefault();
};

export function EditFriendDialog({
  open,
  onOpenChange,
  friend,
  saving = false,
  onSave,
}: EditFriendDialogProps) {
  const { t } = useTranslation();
  const nameId = useId();
  const remarkId = useId();

  // Initial value is the name he gave it (empty when unnamed so its own name stands as placeholder).
  const initialName = friend.named ? (friend.name ?? '') : '';
  const initialRemark = friend.remark ?? '';
  const namePlaceholder =
    !friend.named && friend.name ? sanitizeDisplayText(friend.name) : friend.address;

  const [draftName, setDraftName] = useState(initialName);
  const [draftRemark, setDraftRemark] = useState(initialRemark);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [seededSessionKey, setSeededSessionKey] = useState<string | null>(null);
  const saveSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      saveSeqRef.current += 1;
    };
  }, []);

  // Seed draft only when opening the sheet (or switching to another friend id) so a background
  // refresh triggered by `changed` never overwrites what the user typed.
  const openKey = open ? friend.id : null;
  if (openKey !== seededSessionKey) {
    setSeededSessionKey(openKey);
    if (open) {
      setDraftName(initialName);
      setDraftRemark(initialRemark);
      setSaveError(null);
    }
  }

  const trimmedName = draftName.trim();
  const trimmedRemark = draftRemark.trim();
  const dirty = trimmedName !== initialName.trim() || trimmedRemark !== initialRemark.trim();

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      saveSeqRef.current += 1;
      setSaveError(null);
    }
    onOpenChange(next);
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (!dirty || saving) return;
    const seq = ++saveSeqRef.current;
    setSaveError(null);
    const res = await onSave({
      id: friend.id,
      name: trimmedName,
      remark: trimmedRemark,
    });
    if (!mountedRef.current || seq !== saveSeqRef.current) return;
    if (res.ok) {
      onOpenChange(false);
      return;
    }
    // Keep the sheet open with what he typed on every refusal, including `changed`.
    setSaveError(
      formatFriendsRefusal(res.refusal, t, {
        context: 'edit',
        timedOut: res.timedOut,
      }),
    );
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t('contacts.mailFriends.edit.title')}</DialogTitle>
        </DialogHeader>

        <form onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <label htmlFor={nameId} className="text-xs font-medium text-muted">
              {t('contacts.mailFriends.edit.nameLabel')}
            </label>
            <Input
              id={nameId}
              value={draftName}
              disabled={saving}
              maxLength={FRIEND_NAME_MAX_LENGTH}
              placeholder={namePlaceholder}
              onChange={(event) => {
                setDraftName(sanitizeFriendNameInput(event.target.value));
                if (saveError) setSaveError(null);
              }}
              onKeyDown={preventComposingEnter}
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor={remarkId} className="text-xs font-medium text-muted">
              {t('contacts.mailFriends.edit.remarkLabel')}
            </label>
            <Input
              id={remarkId}
              value={draftRemark}
              disabled={saving}
              maxLength={FRIEND_REMARK_MAX_LENGTH}
              onChange={(event) => {
                setDraftRemark(sanitizeFriendRemarkInput(event.target.value));
                if (saveError) setSaveError(null);
              }}
              onKeyDown={preventComposingEnter}
            />
          </div>

          {saveError ? (
            <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
              {saveError}
            </p>
          ) : null}

          <Button
            type="submit"
            variant="brand"
            size="lg"
            className="w-full"
            disabled={!dirty || saving}
          >
            <Check aria-hidden="true" />
            {t('contacts.mailFriends.edit.save')}
          </Button>

          <p className="text-xs leading-relaxed text-muted">
            {t('contacts.mailFriends.edit.footnote')}
          </p>
        </form>
      </DialogContent>
    </Dialog>
  );
}
