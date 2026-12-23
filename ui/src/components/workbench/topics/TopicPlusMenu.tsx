import * as React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { FolderPlus, MessageSquarePlus, Plus } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useOpenNewSessionSheet } from '@/context/NewSessionSheetContext';
import { canCreateLocalProject } from '@/lib/sessionInfo';
import { useCommitOwnTopicAction } from '@/lib/topicList/heldOrder';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { LazyNewProjectDialog } from '../LazyNewProjectDialog';

const preloadNewProjectDialog = () => {
  void LazyNewProjectDialog.preload().catch(() => {});
};

export interface TopicPlusMenuProps {
  /** 'phone' sits in PageSectionTitle (P5); 'sidebar' sits in the desktop sidebar header (D8). */
  variant?: 'phone' | 'sidebar';
  /** Handler for "New topic". Defaults to opening the shipped new-session flow until C2 wires /topics/new. */
  onNewTopic?: () => void;
  /** Called after NewProjectDialog creates a Project. */
  onProjectCreated?: (project: WorkbenchProject) => void;
}

/**
 * The single plus on the 话题 section header (ui/design: topics/one-list/phone-plus,
 * topics/one-list/desktop-plus): offers "New topic" and "New project" (opening the shipped NewProjectDialog).
 */
export const TopicPlusMenu: React.FC<TopicPlusMenuProps> = ({
  variant = 'phone',
  onNewTopic,
  onProjectCreated,
}) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const topicListEnabled = useTopicListEnabled();
  const { capabilities } = useInstanceAuthorization();
  const openNewSessionSheet = useOpenNewSessionSheet();
  const commitOwnAction = useCommitOwnTopicAction();
  const [open, setOpen] = useState(false);
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const itemsRef = useRef<Array<HTMLButtonElement | null>>([]);

  const canNewTopic =
    capabilities.can_chat
    && (onNewTopic !== undefined || topicListEnabled || openNewSessionSheet !== null);
  const canNewProject = canCreateLocalProject(capabilities);

  useEffect(() => {
    if (open && canNewProject) preloadNewProjectDialog();
  }, [open, canNewProject]);

  const handleNewTopic = useCallback(() => {
    setOpen(false);
    if (onNewTopic) {
      onNewTopic();
    } else if (topicListEnabled) {
      navigate('/topics/new');
    } else {
      openNewSessionSheet?.();
    }
  }, [navigate, onNewTopic, openNewSessionSheet, topicListEnabled]);

  const handleNewProject = useCallback(() => {
    setOpen(false);
    setNewProjectOpen(true);
  }, []);

  if (!canNewTopic && !canNewProject) return null;

  const entries: Array<{
    id: 'topic' | 'project';
    icon: React.ComponentType<{ className?: string; 'aria-hidden'?: boolean }>;
    label: string;
    onSelect: () => void;
    dataAttr: string;
  }> = [];

  if (canNewTopic) {
    entries.push({
      id: 'topic',
      icon: MessageSquarePlus,
      label: t('topics.plus.newTopic'),
      onSelect: handleNewTopic,
      dataAttr: 'topic',
    });
  }
  if (canNewProject) {
    entries.push({
      id: 'project',
      icon: FolderPlus,
      label: t('topics.plus.newProject'),
      onSelect: handleNewProject,
      dataAttr: 'project',
    });
  }

  const moveFocus = (from: number, delta: number) => {
    if (entries.length === 0) return;
    itemsRef.current[(from + delta + entries.length) % entries.length]?.focus();
  };

  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            data-topics-plus=""
            aria-label={t('topics.plus.label')}
            title={t('topics.plus.label')}
            onPointerEnter={canNewProject ? preloadNewProjectDialog : undefined}
            onFocus={canNewProject ? preloadNewProjectDialog : undefined}
            className={clsx(
              'shrink-0 text-muted hover:text-foreground',
              variant === 'sidebar' ? 'size-7' : 'size-8',
            )}
          >
            <Plus className={variant === 'sidebar' ? 'size-4' : 'size-4.5'} />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="end"
          data-settings-interaction-owner="true"
          className="w-44 p-1"
        >
          <div role="group" aria-label={t('topics.plus.label')} className="flex flex-col">
            {entries.map((entry, index) => {
              const Icon = entry.icon;
              return (
                <button
                  key={entry.id}
                  ref={(node) => {
                    itemsRef.current[index] = node;
                  }}
                  type="button"
                  data-topics-plus-item={entry.dataAttr}
                  onClick={entry.onSelect}
                  onKeyDown={(event) => {
                    if (event.key === 'ArrowDown') {
                      event.preventDefault();
                      moveFocus(index, 1);
                    } else if (event.key === 'ArrowUp') {
                      event.preventDefault();
                      moveFocus(index, -1);
                    } else if (event.key === 'Home') {
                      event.preventDefault();
                      itemsRef.current[0]?.focus();
                    } else if (event.key === 'End') {
                      event.preventDefault();
                      itemsRef.current[entries.length - 1]?.focus();
                    }
                  }}
                  className="flex w-full items-center gap-2 rounded px-2 py-2 text-left text-scope-row text-foreground transition hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <Icon className="size-4 shrink-0 text-muted" aria-hidden />
                  <span className="min-w-0 flex-1 truncate">{entry.label}</span>
                </button>
              );
            })}
          </div>
        </PopoverContent>
      </Popover>

      {newProjectOpen && canNewProject ? (
        <LazyNewProjectDialog
          onClose={() => setNewProjectOpen(false)}
          onCreated={(project) => {
            setNewProjectOpen(false);
            commitOwnAction({ project: project.id });
            onProjectCreated?.(project);
          }}
        />
      ) : null}
    </>
  );
};
