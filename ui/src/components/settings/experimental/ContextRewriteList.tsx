// Left block list for the Context Rewrite editor (desktop + phone).
// System prompt blocks are grouped and read-only; conversation blocks support
// search, filter, modifier-click multi-select delete, and ghost insert slots.
import React from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import {
  Bot,
  Check,
  ChevronDown,
  ChevronRight,
  FileText,
  Link2,
  Loader2,
  Lock,
  Plug,
  Plus,
  Sparkles,
  Trash2,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import { SegmentedRadio } from '@/components/ui/segmented';
import type { ContextRewriteBlock } from './contextRewriteApi';
import {
  formatBlockRoleLabel,
  formatContextTokens,
  formatSystemGroupLabel,
} from './contextRewriteFormat';
import type { ProjectedRow, SystemGroupKey } from './contextRewritePlan';
import { ContextChangeBadge } from './ContextRewriteMeter';
import { CTX_GLASS_CARD, CTX_ROLE_TONE } from './contextRewriteStyles';

export type ContextListFilter = 'all' | 'large' | 'changed';

export type SystemBlockGroup = {
  key: SystemGroupKey;
  blocks: ContextRewriteBlock[];
  totalTokens: number;
};

const WeightBar: React.FC<{ tokens: number; max: number }> = ({ tokens, max }) => (
  <span aria-hidden="true" className="h-1 w-9 overflow-hidden rounded-full bg-field">
    <span
      className="block h-full rounded-full bg-foreground/25"
      style={{ width: `${Math.max(6, Math.min(100, (tokens / Math.max(1, max)) * 100))}%` }}
    />
  </span>
);

const SectionHead: React.FC<{ label: string; aside?: string }> = ({ label, aside }) => (
  <div className="sticky top-0 z-10 flex items-center justify-between bg-surface/90 px-4 pb-1.5 pt-3 text-[11.5px] backdrop-blur">
    <span className="font-semibold tracking-wide text-foreground/70">{label}</span>
    {aside && <span className="text-muted">{aside}</span>}
  </div>
);

const SYSTEM_GROUP_ICON: Record<SystemGroupKey, React.ComponentType<{ className?: string }>> = {
  builtin: Lock,
  agents_md: FileText,
  skills: Sparkles,
  mcp: Plug,
  custom: Bot,
};

const GhostInsertRow: React.FC<{ role: 'user' | 'assistant'; preview: string }> = ({
  role,
  preview,
}) => {
  const { t } = useTranslation();
  return (
    <div
      data-context-ghost-insert=""
      className="relative mx-3 my-1 flex items-stretch gap-2.5 rounded-lg border border-dashed border-mint/60 bg-mint-soft/50 py-2 pl-3 pr-3 shadow-decor-sm-mint"
    >
      <span aria-hidden="true" className={clsx('w-[3px] shrink-0 rounded-full', CTX_ROLE_TONE[role].rail)} />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex items-center gap-1.5">
          <span className={clsx('text-[11px] font-semibold', CTX_ROLE_TONE[role].text)}>
            {role === 'user'
              ? t('settings.experimental.contextRewrite.roleUser')
              : t('settings.experimental.contextRewrite.roleAssistant')}
          </span>
          <Badge variant="success" className="px-1.5 py-0 text-2xs">
            <Plus className="size-2.5" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.insertTitle')}
          </Badge>
        </span>
        <span className="truncate text-[12.5px] text-foreground">
          {preview.trim() || t('settings.experimental.contextRewrite.insertDraftEmpty')}
        </span>
      </span>
    </div>
  );
};

interface ConversationRowButtonProps {
  row: ProjectedRow;
  maxTokens: number;
  selected: boolean;
  checked: boolean;
  onClick: (event: React.MouseEvent<HTMLButtonElement>) => void;
}

const ConversationRowButton: React.FC<ConversationRowButtonProps> = ({
  row,
  maxTokens,
  selected,
  checked,
  onClick,
}) => {
  const { t, i18n } = useTranslation();
  const kind = row.kind === 'insert' ? row.insert.role : row.block.kind;
  const tone = CTX_ROLE_TONE[kind];
  const gone = row.change === 'deleted';
  const toolName = row.kind === 'block' && row.block.kind === 'tool' ? row.block.tools?.[0] : undefined;
  const roleLabel = formatBlockRoleLabel(kind, t);
  const tokensLabel = formatContextTokens(row.estimatedTokens, t, i18n.language);

  return (
    <button
      type="button"
      data-ctx-row={row.id}
      aria-pressed={selected}
      onClick={onClick}
      className={clsx(
        'group relative flex w-full items-stretch gap-2.5 py-1.5 pl-4 pr-4 text-left transition-colors',
        selected
          ? 'bg-mint-soft/70'
          : checked
            ? 'bg-mint/10 ring-1 ring-inset ring-mint/40'
            : row.change === 'inserted'
              ? 'bg-mint/[0.06] hover:bg-mint/10'
              : row.change === 'edited'
                ? 'bg-gold/[0.06] hover:bg-gold/10'
                : 'hover:bg-surface-wash',
      )}
    >
      {selected && (
        <span
          aria-hidden="true"
          className="absolute inset-y-1 left-0 w-[3px] rounded-r-full bg-mint shadow-glow-dot-mint"
        />
      )}
      {checked && (
        <span
          aria-hidden="true"
          className="grid size-4 shrink-0 place-items-center self-center rounded-full bg-mint text-primary-foreground shadow-decor-sm-mint"
        >
          <Check className="size-2.5" strokeWidth={3} />
        </span>
      )}
      <span
        aria-hidden="true"
        className={clsx('w-[3px] shrink-0 rounded-full', tone.rail, gone && 'opacity-30')}
      />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex items-center gap-1.5">
          <span
            className={clsx(
              'inline-flex items-center gap-1 text-[11px] font-semibold',
              tone.text,
              gone && 'opacity-60',
            )}
          >
            {kind === 'tool' && <Link2 className="size-3" aria-hidden="true" />}
            {kind === 'tool' && toolName ? (
              <span className="font-mono">{toolName}</span>
            ) : (
              roleLabel
            )}
          </span>
          {row.change && <ContextChangeBadge change={row.change} />}
          <span className="ml-auto flex shrink-0 items-center gap-2">
            <span className="text-[10.5px] tabular-nums text-muted">{tokensLabel}</span>
            <WeightBar tokens={row.estimatedTokens} max={maxTokens} />
          </span>
        </span>
        <span
          className={clsx(
            'truncate text-[12.5px] leading-snug',
            gone
              ? 'text-muted line-through decoration-destructive/60'
              : selected
                ? 'text-foreground'
                : 'text-foreground/85',
          )}
        >
          {row.preview || t('settings.experimental.contextRewrite.emptyPreview')}
        </span>
      </span>
    </button>
  );
};

export interface ContextRewriteListProps {
  query: string;
  onQueryChange: (value: string) => void;
  filter: ContextListFilter;
  onFilterChange: (value: ContextListFilter) => void;
  systemGroups: readonly SystemBlockGroup[];
  expandedGroups: Readonly<Record<string, boolean>>;
  onToggleGroup: (key: SystemGroupKey) => void;
  conversationRows: readonly ProjectedRow[];
  activeId: string | null;
  checkedIds: readonly string[];
  readOnly: boolean;
  onSelectBlock: (id: string, event: React.MouseEvent<HTMLButtonElement>) => void;
  onSelectSystemBlock: (id: string) => void;
  onDeleteSelected: () => void;
  onClearSelected: () => void;
  ghostAfterId: string | null;
  ghostDraft: { role: 'user' | 'assistant'; text: string } | null;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
  searching: boolean;
  searchFailed?: boolean;
  onRetrySearch?: () => void;
}

export const ContextRewriteList: React.FC<ContextRewriteListProps> = ({
  query,
  onQueryChange,
  filter,
  onFilterChange,
  systemGroups,
  expandedGroups,
  onToggleGroup,
  conversationRows,
  activeId,
  checkedIds,
  readOnly,
  onSelectBlock,
  onSelectSystemBlock,
  onDeleteSelected,
  onClearSelected,
  ghostAfterId,
  ghostDraft,
  hasMore,
  loadingMore,
  onLoadMore,
  searching,
  searchFailed = false,
  onRetrySearch,
}) => {
  const { t, i18n } = useTranslation();
  const maxTokens = Math.max(
    1,
    ...conversationRows.map((row) => row.estimatedTokens),
    ...systemGroups.flatMap((group) => group.blocks.map((block) => block.estimated_tokens)),
  );
  const showSystem = !searchFailed && filter !== 'changed' && systemGroups.length > 0;

  return (
    <section
      data-context-list=""
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-col overflow-hidden')}
    >
      {checkedIds.length > 0 && !readOnly ? (
        <div
          data-context-batch-bar=""
          className="flex h-[53px] shrink-0 items-center justify-between gap-2 border-b border-mint/30 bg-mint-soft/70 px-4"
        >
          <span className="inline-flex items-center gap-2 text-[13px] font-semibold text-mint-ink">
            <span className="grid size-5 place-items-center rounded-full bg-mint text-primary-foreground shadow-decor-sm-mint">
              <Check className="size-3" strokeWidth={3} />
            </span>
            {t('settings.experimental.contextRewrite.multiSelected', { count: checkedIds.length })}
          </span>
          <span className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="destructive-soft"
              size="xs"
              data-context-batch-delete=""
              onClick={onDeleteSelected}
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.deleteSelected')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="text-muted"
              onClick={onClearSelected}
            >
              {t('common.cancel')}
            </Button>
          </span>
        </div>
      ) : (
        <div className="flex shrink-0 items-center gap-2 border-b border-border px-3 py-2.5">
          <SearchBox
            value={query}
            onValueChange={onQueryChange}
            size="sm"
            placeholder={t('settings.experimental.contextRewrite.searchPlaceholder')}
            aria-label={t('settings.experimental.contextRewrite.searchAriaLabel')}
            className="min-w-0 flex-1"
          />
          <SegmentedRadio<ContextListFilter>
            value={filter}
            onChange={onFilterChange}
            ariaLabel={t('settings.experimental.contextRewrite.filterAriaLabel')}
            className="h-8 shrink-0 [&>button]:px-2"
            options={[
              { id: 'all', label: t('settings.experimental.contextRewrite.filterAll') },
              { id: 'large', label: t('settings.experimental.contextRewrite.filterLarge') },
              { id: 'changed', label: t('settings.experimental.contextRewrite.filterChanged') },
            ]}
          />
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        {searching && (
          <div className="flex items-center gap-2 px-4 py-2 text-[12px] text-muted">
            <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.searching')}</span>
          </div>
        )}

        {showSystem && (
          <>
            <SectionHead label={t('settings.experimental.contextRewrite.sectionSystem')} />
            {systemGroups.map((group) => {
              const expanded = Boolean(expandedGroups[group.key]);
              const isBuiltin = group.key === 'builtin';
              const Icon = SYSTEM_GROUP_ICON[group.key];
              const hintKey = isBuiltin
                ? 'settings.experimental.contextRewrite.groupBuiltinHint'
                : group.key === 'agents_md'
                  ? 'settings.experimental.contextRewrite.groupAgentsMdHint'
                  : 'settings.experimental.contextRewrite.groupOwnedHint';
              return (
                <div
                  key={group.key}
                  data-system-group={group.key}
                  className={clsx(expanded && (isBuiltin ? 'bg-mint/[0.04]' : 'bg-cyan/[0.04]'))}
                >
                  <button
                    type="button"
                    aria-expanded={expanded}
                    onClick={() => onToggleGroup(group.key)}
                    className="flex w-full items-center gap-2.5 px-4 py-1.5 text-left hover:bg-surface-wash"
                  >
                    <span
                      className={clsx(
                        'grid size-6 shrink-0 place-items-center rounded-md',
                        isBuiltin
                          ? 'bg-mint-soft text-mint-ink shadow-decor-sm-mint'
                          : 'bg-cyan-soft text-cyan-ink',
                      )}
                    >
                      <Icon className="size-3.5" aria-hidden="true" />
                    </span>
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="flex items-baseline gap-1.5">
                        <span className="truncate text-[12.5px] font-semibold text-foreground">
                          {formatSystemGroupLabel(group.key, t)}
                        </span>
                        <span className="shrink-0 text-[11px] tabular-nums text-muted">
                          {t('settings.experimental.contextRewrite.groupCount', {
                            count: group.blocks.length,
                          })}
                        </span>
                        {!isBuiltin && (
                          <Lock
                            aria-label={t('settings.experimental.contextRewrite.badgeReadOnly')}
                            className="size-3 shrink-0 self-center text-muted"
                          />
                        )}
                      </span>
                      {expanded && (
                        <span className="text-[11px] leading-snug text-muted">{t(hintKey)}</span>
                      )}
                    </span>
                    <span className="shrink-0 text-[10.5px] tabular-nums text-muted">
                      {formatContextTokens(group.totalTokens, t, i18n.language)}
                    </span>
                    {expanded ? (
                      <ChevronDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                    ) : (
                      <ChevronRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                    )}
                  </button>

                  {expanded && isBuiltin && (
                    <ol className="flex flex-col pb-1.5">
                      {group.blocks.map((block, index) => {
                        const selected = block.id === activeId;
                        const label = block.label || formatSystemGroupLabel(group.key, t);
                        return (
                          <li key={block.id}>
                            <button
                              type="button"
                              data-ctx-system-row={block.id}
                              aria-pressed={selected}
                              onClick={() => onSelectSystemBlock(block.id)}
                              className={clsx(
                                'relative flex w-full items-center gap-2.5 py-[5px] pl-[52px] pr-4 text-left text-[12px] transition-colors',
                                selected
                                  ? 'bg-mint-soft/80 font-semibold text-mint-ink'
                                  : 'text-foreground/85 hover:bg-surface-wash',
                              )}
                            >
                              {selected && (
                                <span
                                  aria-hidden="true"
                                  className="absolute inset-y-0.5 left-0 w-[3px] rounded-r-full bg-mint shadow-glow-dot-mint"
                                />
                              )}
                              <span className="w-4 shrink-0 text-right font-mono text-[10.5px] tabular-nums text-muted">
                                {index + 1}
                              </span>
                              <span className="min-w-0 flex-1 truncate">{label}</span>
                              <span className="shrink-0 text-[10.5px] font-normal tabular-nums text-muted">
                                {formatContextTokens(block.estimated_tokens, t, i18n.language)}
                              </span>
                            </button>
                          </li>
                        );
                      })}
                    </ol>
                  )}

                  {expanded && !isBuiltin && group.blocks.map((block) => {
                    const selected = block.id === activeId;
                    const label = block.label || formatSystemGroupLabel(group.key, t);
                    const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);
                    return (
                      <button
                        key={block.id}
                        type="button"
                        data-ctx-system-row={block.id}
                        aria-pressed={selected}
                        onClick={() => onSelectSystemBlock(block.id)}
                        className={clsx(
                          'group relative flex w-full items-stretch gap-2.5 py-1.5 pl-7 pr-4 text-left transition-colors',
                          selected ? 'bg-mint-soft/70' : 'hover:bg-surface-wash',
                        )}
                      >
                        {selected && (
                          <span
                            aria-hidden="true"
                            className="absolute inset-y-1 left-0 w-[3px] rounded-r-full bg-mint shadow-glow-dot-mint"
                          />
                        )}
                        <span
                          aria-hidden="true"
                          className="w-[3px] shrink-0 rounded-full bg-foreground/25"
                        />
                        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                          <span className="flex items-center gap-1.5">
                            <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-foreground/80">
                              <span>{label}</span>
                              <Lock
                                aria-label={t('settings.experimental.contextRewrite.badgeReadOnly')}
                                className="size-3 text-muted"
                              />
                            </span>
                            <span className="ml-auto flex shrink-0 items-center gap-2">
                              <span className="text-[10.5px] tabular-nums text-muted">{tokensLabel}</span>
                              <WeightBar tokens={block.estimated_tokens} max={maxTokens} />
                            </span>
                          </span>
                          <span
                            className={clsx(
                              'truncate text-[12.5px] leading-snug',
                              selected ? 'text-foreground' : 'text-foreground/85',
                            )}
                          >
                            {block.preview || t('settings.experimental.contextRewrite.emptyPreview')}
                          </span>
                        </span>
                      </button>
                    );
                  })}
                </div>
              );
            })}
          </>
        )}

        {searchFailed ? (
          <div
            role="alert"
            className="mx-4 my-4 flex flex-col items-start gap-2 rounded-lg border border-destructive/35 bg-destructive/[0.06] px-3.5 py-3 text-[12.5px] text-destructive-ink"
          >
            <span>{t('waits.loadErrorInitial')}</span>
            {onRetrySearch && (
              <Button type="button" variant="outline" size="xs" onClick={onRetrySearch}>
                {t('common.retry')}
              </Button>
            )}
          </div>
        ) : (
          <>
            <SectionHead
              label={t('settings.experimental.contextRewrite.sectionConversation')}
              aside={t('settings.experimental.contextRewrite.sectionConversationAside')}
            />

            {searching && query.trim() ? (
              <div className="flex items-center justify-center gap-2 px-4 py-6 text-[12.5px] text-muted">
                <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                <span>{t('common.loading')}</span>
              </div>
            ) : conversationRows.length === 0 ? (
              <p className="px-4 py-6 text-center text-[12.5px] text-muted">
                {filter === 'changed'
                  ? t('settings.experimental.contextRewrite.emptyChanged')
                  : query.trim()
                    ? t('settings.experimental.contextRewrite.emptySearch')
                    : t('settings.experimental.contextRewrite.emptyConversation')}
              </p>
            ) : (
              conversationRows.map((row) => (
                <React.Fragment key={row.id}>
                  <ConversationRowButton
                    row={row}
                    maxTokens={maxTokens}
                    selected={row.id === activeId}
                    checked={row.kind === 'block' && checkedIds.includes(row.id)}
                    onClick={(event) => onSelectBlock(row.id, event)}
                  />
                  {ghostDraft && ghostAfterId === row.id && (
                    <GhostInsertRow role={ghostDraft.role} preview={ghostDraft.text} />
                  )}
                </React.Fragment>
              ))
            )}
          </>
        )}

        {hasMore && (
          <div className="px-4 py-3 text-center">
            <Button
              type="button"
              variant="outline"
              size="xs"
              disabled={loadingMore}
              onClick={onLoadMore}
            >
              {loadingMore && <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />}
              {t('settings.experimental.contextRewrite.loadMore')}
            </Button>
          </div>
        )}
      </div>
    </section>
  );
};
