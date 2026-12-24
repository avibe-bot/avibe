// 「改名字和备注」 sheet (`kit/abilities.tsx` TagsSheet without labels, exact copy from UI lead):
// edits `name` (<=64 chars, empty restores its own name) and `remark` (<=200 chars) on this Avibe only.
import { type FormEvent, type KeyboardEvent, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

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

import { sanitizeFriendNameInput, sanitizeFriendRemarkInput } from './friendsModel';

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
  /** Called when `changed` is returned so the container can close the sheet if the friend is gone. */
  onChanged?: () => void;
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
  onChanged,
}: EditFriendDialogProps) {
  const { t } = useTranslation();
  const nameId = useId();
  const remarkId = useId();

  // Initial value is the name he gave it (empty when unnamed so its own name stands as placeholder).
  const initialName = friend.named ? (friend.name ?? '') : '';
  const initialRemark = friend.remark ?? '';
  const namePlaceholder = !friend.named && friend.name ? friend.name : friend.address;

  const [draftName, setDraftName] = useState(initialName);
  const [draftRemark, setDraftRemark] = useState(initialRemark);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [draftForId, setDraftForId] = useState(`${friend.id}:${initialName}:${initialRemark}`);
  const saveSeqRef = useRef(0);

  const currentSeed = `${friend.id}:${initialName}:${initialRemark}`;
  if (draftForId !== currentSeed) {
    setDraftForId(currentSeed);
    setDraftName(initialName);
    setDraftRemark(initialRemark);
    setSaveError(null);
  }

  const trimmedName = draftName.trim();
  const trimmedRemark = draftRemark.trim();
  const dirty = trimmedName !== initialName.trim() || trimmedRemark !== initialRemark.trim();

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      saveSeqRef.current += 1;
      setDraftName(initialName);
      setDraftRemark(initialRemark);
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
    if (seq !== saveSeqRef.current) return;
    if (res.ok) {
      onOpenChange(false);
      return;
    }
    if (res.refusal.error === 'changed') {
      onChanged?.();
      return;
    }
    setSaveError(t('contacts.mailFriends.edit.saveFailed'));
  };

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="sm:max-w-md">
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
