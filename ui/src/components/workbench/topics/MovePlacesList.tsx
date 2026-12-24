import * as React from 'react';
import { useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, CornerDownRight, Folder } from 'lucide-react';
import clsx from 'clsx';

import type { WorkbenchProject } from '@/context/ApiContext';
import type { TopicPlace } from '@/lib/topicList/types';

export interface MovePlacesListProps {
  projects: readonly WorkbenchProject[];
  currentPlace: TopicPlace;
  busy?: boolean;
  /** 'sheet' for phone / iPad bottom sheet (P7); 'menu' for desktop sidebar popover (D5). */
  variant: 'sheet' | 'menu';
  onSelect: (place: TopicPlace) => void;
  ariaLabel?: string;
}

interface PlaceEntry {
  id: TopicPlace;
  key: string;
  label: string;
  current: boolean;
}

/**
 * Places a topic can move to (ui/design: topics/one-list/phone-move, topics/one-list/desktop-move):
 * "No project" first, then Projects in their fixed order, with the topic's present
 * place marked and not pressable. Shared across thumb, mouse, and keyboard.
 */
export const MovePlacesList: React.FC<MovePlacesListProps> = ({
  projects,
  currentPlace,
  busy = false,
  variant,
  onSelect,
  ariaLabel,
}) => {
  const { t } = useTranslation();
  const buttonsRef = useRef<Array<HTMLButtonElement | null>>([]);

  const entries = useMemo<PlaceEntry[]>(() => {
    const writableProjects = projects.filter(
      (project) => !project.archived && (project.capabilities.can_chat || project.id === currentPlace),
    );
    return [
      {
        id: null,
        key: 'root',
        label: t('topics.menu.noProject'),
        current: currentPlace === null,
      },
      ...writableProjects.map((project) => ({
        id: project.id as TopicPlace,
        key: project.id,
        label: project.display_name,
        current: currentPlace === project.id,
      })),
    ];
  }, [projects, currentPlace, t]);

  const moveFocus = (fromIndex: number, delta: number) => {
    const enabledIndices = entries
      .map((entry, idx) => (entry.current || busy ? -1 : idx))
      .filter((idx) => idx >= 0);
    if (enabledIndices.length === 0) return;
    const pos = enabledIndices.indexOf(fromIndex);
    const nextPos = pos === -1 ? 0 : (pos + delta + enabledIndices.length) % enabledIndices.length;
    buttonsRef.current[enabledIndices[nextPos]]?.focus();
  };

  const focusEdge = (edge: 'first' | 'last') => {
    const enabledIndices = entries
      .map((entry, idx) => (entry.current || busy ? -1 : idx))
      .filter((idx) => idx >= 0);
    if (enabledIndices.length === 0) return;
    const targetIndex = edge === 'first' ? enabledIndices[0] : enabledIndices[enabledIndices.length - 1];
    buttonsRef.current[targetIndex]?.focus();
  };

  const isSheet = variant === 'sheet';
  const rowBaseClass = isSheet
    ? 'flex w-full items-center gap-3 rounded-lg px-3 py-3 text-left text-sm'
    : 'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-scope-sentence';
  const iconClass = isSheet ? 'size-4.5 shrink-0 text-muted' : 'size-3.5 shrink-0 text-muted';

  return (
    <div role="group" aria-label={ariaLabel ?? t('topics.menu.moveTitle')} className="flex flex-col">
      {entries.map((entry, index) => {
        const icon =
          entry.id === null ? (
            <CornerDownRight className={clsx(iconClass, '-scale-x-100')} aria-hidden="true" />
          ) : (
            <Folder className={iconClass} aria-hidden="true" />
          );
        const disabled = entry.current || busy;
        return (
          <button
            key={entry.key}
            ref={(node) => {
              buttonsRef.current[index] = node;
            }}
            type="button"
            disabled={disabled}
            aria-current={entry.current ? 'true' : undefined}
            data-topic-place={entry.key}
            onClick={() => {
              if (disabled) return;
              onSelect(entry.id);
            }}
            onKeyDown={(event) => {
              if (event.key === 'ArrowDown') {
                event.preventDefault();
                moveFocus(index, 1);
              } else if (event.key === 'ArrowUp') {
                event.preventDefault();
                moveFocus(index, -1);
              } else if (event.key === 'Home') {
                event.preventDefault();
                focusEdge('first');
              } else if (event.key === 'End') {
                event.preventDefault();
                focusEdge('last');
              }
            }}
            className={clsx(
              rowBaseClass,
              'transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              entry.current
                ? 'cursor-default text-muted'
                : busy
                  ? 'cursor-wait text-muted'
                  : 'text-foreground hover:bg-wash active:bg-wash-press',
            )}
          >
            {icon}
            <span className="min-w-0 flex-1 truncate">{entry.label}</span>
            {entry.current ? (
              <Check className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />
            ) : null}
          </button>
        );
      })}
    </div>
  );
};
