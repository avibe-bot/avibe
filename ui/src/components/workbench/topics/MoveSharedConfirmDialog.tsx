import type * as React from 'react';
import { useTranslation } from 'react-i18next';

import { ConfirmDialog } from '@/components/ui/confirm-dialog';

export interface MoveSharedConfirmDialogProps {
  open: boolean;
  projectName: string;
  onConfirm: () => void | Promise<void>;
  onCancel: () => void;
}

/**
 * Confirmation before moving a topic into a Project others can read
 * (ui/design: topics/one-list/phone-move-ask, topics/one-list/desktop-move-ask). Moving out asks nothing.
 */
export const MoveSharedConfirmDialog: React.FC<MoveSharedConfirmDialogProps> = ({
  open,
  projectName,
  onConfirm,
  onCancel,
}) => {
  const { t } = useTranslation();

  return (
    <ConfirmDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onCancel();
      }}
      title={t('topics.menu.sharedTitle', { name: projectName })}
      description={t('topics.menu.sharedDescription')}
      confirmLabel={t('topics.menu.sharedConfirm')}
      cancelLabel={t('topics.menu.sharedCancel')}
      onConfirm={onConfirm}
    />
  );
};
