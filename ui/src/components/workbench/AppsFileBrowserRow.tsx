import * as React from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { Checkbox } from '../ui/checkbox';
import { InlineNameInput } from '../ui/inline-name-input';
import { entryIconFor } from './appsFileBrowserHelpers';

export type AppsFileBrowserRowProps = {
  full: string;
  name: string;
  isDir: boolean;
  ext: string;
  folder: string;
  matchCount: number | undefined;
  sizeLabel: string;
  mtimeLabel: string;
  isSelected: boolean;
  isDropTarget: boolean;
  isRenaming: boolean;
  touchSelectionMode: boolean;
  onDragStart: (event: React.DragEvent, full: string) => void;
  onDragEnd: () => void;
  onDragOver: (event: React.DragEvent, full: string, isDir: boolean) => void;
  onDragLeave: (full: string, isDir: boolean) => void;
  onDrop: (event: React.DragEvent, full: string, isDir: boolean) => void;
  onPointerDown: (event: React.PointerEvent, full: string) => void;
  onPointerMove: (event: React.PointerEvent) => void;
  onPointerEnd: () => void;
  onSelect: (event: React.MouseEvent, full: string) => void;
  onOpen: (full: string) => void;
  onKeyDown: (event: React.KeyboardEvent, full: string) => void;
  onContextMenu: (event: React.MouseEvent, full: string) => void;
  onCommitRename: (full: string, value: string) => void;
  onCancelRename: () => void;
};

export const AppsFileBrowserRow = React.memo(function AppsFileBrowserRow({
  full,
  name,
  isDir,
  ext,
  folder,
  matchCount,
  sizeLabel,
  mtimeLabel,
  isSelected,
  isDropTarget,
  isRenaming,
  touchSelectionMode,
  onDragStart,
  onDragEnd,
  onDragOver,
  onDragLeave,
  onDrop,
  onPointerDown,
  onPointerMove,
  onPointerEnd,
  onSelect,
  onOpen,
  onKeyDown,
  onContextMenu,
  onCommitRename,
  onCancelRename,
}: AppsFileBrowserRowProps) {
  const { t } = useTranslation();
  const { Icon, color } = entryIconFor(isDir, ext);

  if (isRenaming) {
    return (
      <div className="flex items-center px-3 py-1.5" onContextMenu={(e) => e.stopPropagation()}>
        <span className="flex min-w-0 flex-1 items-center gap-2">
          <Icon className="size-4 shrink-0" style={{ color }} />
          <InlineNameInput
            initial={name}
            onCommit={(value) => onCommitRename(full, value)}
            onCancel={onCancelRename}
            className="min-w-0 flex-1 rounded border border-cyan bg-surface px-1.5 py-0.5 text-[12.5px] text-foreground placeholder:text-muted focus:outline-none"
          />
        </span>
      </div>
    );
  }

  return (
    <button
      type="button"
      draggable={!touchSelectionMode}
      role={touchSelectionMode ? 'checkbox' : undefined}
      aria-checked={touchSelectionMode ? isSelected : undefined}
      onDragStart={(e) => onDragStart(e, full)}
      onDragEnd={onDragEnd}
      onDragOver={(e) => onDragOver(e, full, isDir)}
      onDragLeave={() => onDragLeave(full, isDir)}
      onDrop={(e) => onDrop(e, full, isDir)}
      onPointerDown={(event) => onPointerDown(event, full)}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerEnd}
      onPointerCancel={onPointerEnd}
      // Mouse: plain single-click selects, modifiers extend/toggle, double-click opens.
      // Touch: tap opens until long-press enters checkbox selection mode, then toggles.
      onClick={(event) => onSelect(event, full)}
      onDoubleClick={() => onOpen(full)}
      onKeyDown={(ev) => onKeyDown(ev, full)}
      onContextMenu={(e) => onContextMenu(e, full)}
      className={clsx(
        'flex w-full items-center px-3 py-1.5 text-left text-[12.5px] transition',
        isDropTarget
          ? 'bg-cyan-soft text-foreground ring-1 ring-inset ring-cyan'
          : isSelected
            ? 'bg-cyan-soft text-foreground'
            : 'text-foreground hover:bg-wash',
      )}
    >
      {touchSelectionMode && <Checkbox checked={isSelected} presentational className="mr-2" />}
      <span className="flex min-w-0 flex-1 items-center gap-2">
        <Icon className="size-4 shrink-0" style={{ color }} />
        <span className="truncate">{name}</span>
        {folder && <span className="min-w-0 shrink truncate text-[11px] text-muted">{folder}</span>}
        {matchCount != null && (
          <span
            className="ml-auto shrink-0 rounded-full bg-surface-3 px-1.5 font-mono text-[10px] text-muted"
            title={t('apps.fileBrowser.matchCount', { count: matchCount })}
          >
            {matchCount}
          </span>
        )}
      </span>
      <span className="hidden w-20 shrink-0 text-right font-mono text-[11px] text-muted sm:block">{sizeLabel}</span>
      <span className="hidden w-36 shrink-0 pl-4 font-mono text-[11px] text-muted sm:block">{mtimeLabel}</span>
    </button>
  );
});
