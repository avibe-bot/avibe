import * as React from 'react';
import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { NewTopicPicker, type NewTopicPickerHandle } from './NewTopicPicker';

export interface TopicPlusMenuProps {
  /** 'phone' sits in PageSectionTitle; 'sidebar' in the desktop sidebar's heading. */
  variant?: 'phone' | 'sidebar';
  onLeave?: () => void;
  /** Called after NewProjectDialog creates a Project. */
  onProjectCreated?: (project: WorkbenchProject) => void;
}

/** The one plus on the 话题 section header: with whom (`NewTopicPicker`), and a new Project. */
export const TopicPlusMenu: React.FC<TopicPlusMenuProps> = ({ variant = 'phone', onLeave, onProjectCreated }) => {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const pickerRef = useRef<NewTopicPickerHandle>(null);
  const [open, setOpen] = useState(false);
  // Whoever may create a Project may chat, so there is no plus with a Project alone.
  if (!capabilities.can_chat) return null;

  return (
    <>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        data-topics-plus=""
        aria-label={t('topics.plus.label')}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={t('topics.plus.label')}
        onClick={(event) => pickerRef.current?.open({ project: null, anchor: event.currentTarget })}
        className={clsx('shrink-0 text-muted hover:text-foreground', variant === 'sidebar' ? 'size-7' : 'size-8')}
      >
        <Plus className={variant === 'sidebar' ? 'size-4' : 'size-4.5'} />
      </Button>
      <NewTopicPicker
        ref={pickerRef}
        presentation={variant === 'sidebar' ? 'popover' : 'sheet'}
        offerNewProject
        onLeave={onLeave}
        onProjectCreated={onProjectCreated}
        onOpenChange={(place) => setOpen(place !== undefined)}
      />
    </>
  );
};
