import { useTranslation } from 'react-i18next';
import { Check, EyeOff, FolderClosed, X } from 'lucide-react';
import clsx from 'clsx';

import { BACKEND_TEXT, type Backend } from '../../lib/backendAccent';
import { backendDisplayLabel, isConfiguredAssistantId } from '../../lib/agentBackends';
import { formatRelativeTime } from '../../lib/relativeTime';
import {
  type AgentGraphNode,
  formatElapsed,
  isBackground,
  nodeDisplayTitle,
  statusMeta,
} from '../../lib/agentGraph';

// Border/tint by status tone. Selected wins (mint ring + glow). Failed nodes carry a destructive tint; live-active a mint
// hint; everything else the neutral surface. Non-live nodes are dimmed by the
// caller via ``faded``.
function shellClass(node: AgentGraphNode, selected: boolean): string {
  if (selected) return 'border-mint/70 bg-mint-soft';
  const tone = statusMeta(node.status).tone;
  if (tone === 'destructive') return 'border-destructive/40 bg-destructive/[0.05]';
  if (node.status === 'active') return 'border-mint/40 bg-surface';
  if (node.status === 'queued') return 'border-gold/40 bg-surface';
  return 'border-edge bg-surface shadow-elevation-0';
}

interface AgentGraphNodeCardProps {
  node: AgentGraphNode;
  selected?: boolean;
  // Dim when a hovered node's up/down-stream highlight excludes this one.
  faded?: boolean;
  onClick?: () => void;
  onDoubleClick?: () => void;
  className?: string;
}

// One session card — the shared visual used both as a React Flow canvas node
// and as a mobile grouped-list row. Fills its parent (the parent owns the box
// size so the dagre layout and the card stay in lockstep).
export const AgentGraphNodeCard: React.FC<AgentGraphNodeCardProps> = ({
  node,
  selected = false,
  faded = false,
  onClick,
  onDoubleClick,
  className,
}) => {
  const { t } = useTranslation();
  const backendClass = BACKEND_TEXT[node.agent_backend as Backend] ?? 'text-muted';
  const background = isBackground(node);
  const timeLabel = node.live
    ? formatElapsed(node.elapsed_seconds, t)
    : formatRelativeTime(node.last_active_at ?? node.created_at, t);

  const removedFallback = t('common.removedAssistant');
  const displayTitle = nodeDisplayTitle(node, removedFallback);
  const agentName =
    node.agent_display_name && !isConfiguredAssistantId(node.agent_display_name)
      ? node.agent_display_name
      : node.agent_display_state === 'removed'
        ? removedFallback
        : node.agent_name && !isConfiguredAssistantId(node.agent_name)
          ? node.agent_name
          : isConfiguredAssistantId(node.agent_name) || isConfiguredAssistantId(node.agent_backend)
            ? removedFallback
            : null;
  const backendText =
    node.backend_display_name && !isConfiguredAssistantId(node.backend_display_name)
      ? node.backend_display_name
      : node.agent_backend && isConfiguredAssistantId(node.agent_backend)
        ? backendDisplayLabel(
            node.agent_backend,
            node.agent_name === node.agent_backend ? node.agent_display_name : null,
            removedFallback,
          )
        : node.agent_backend || null;
  const showBackendBadge = Boolean(
    backendText && !(isConfiguredAssistantId(node.agent_backend) && backendText === agentName),
  );

  return (
    <button
      type="button"
      onClick={onClick}
      onDoubleClick={onDoubleClick}
      title={displayTitle}
      className={clsx(
        'flex h-full w-full flex-col gap-1.5 rounded-xl border px-3 py-2.5 text-left transition',
        shellClass(node, selected),
        !node.live && !selected && 'opacity-65',
        faded && 'opacity-25',
        onClick && 'hover:border-border-strong',
        className,
      )}
    >
      {/* Header: status glyph · agent · backend badge · visibility eye */}
      <div className="flex min-w-0 items-center gap-1.5">
        <StatusGlyph node={node} />
        <span className="min-w-0 truncate text-[12px] font-semibold text-foreground" title={agentName ?? undefined}>
          {agentName ?? '—'}
        </span>
        {showBackendBadge && backendText && (
          <span
            title={backendText}
            className={clsx(
              'max-w-[96px] shrink-0 truncate rounded border border-edge bg-foreground/[0.04] px-1 py-0 font-mono text-[9px] font-bold shadow-elevation-0',
              backendClass,
            )}
          >
            {backendText}
          </span>
        )}
        <span className="flex-1" />
        {background && <EyeOff className="size-3 shrink-0 text-muted" aria-label={t('agents.graph.detail.background')} />}
      </div>

      {/* Title */}
      <div className="min-w-0 truncate text-[13px] font-semibold text-foreground">
        {displayTitle}
      </div>

      {/* Footer: scope (or 独立) · elapsed / relative time */}
      <div className="flex min-w-0 items-center gap-1.5 text-[11px] text-muted">
        <FolderClosed className="size-3 shrink-0" />
        <span className="min-w-0 flex-1 truncate">
          {node.scope_label ?? t('agents.graph.detail.standalone')}
        </span>
        <span className="shrink-0 font-mono text-[10px]">{timeLabel}</span>
      </div>
    </button>
  );
};

// Status glyph: colored dot (live/queued), check (succeeded), or cross
// (failed/canceled) — mirrors the spec frame node states.
const StatusGlyph: React.FC<{ node: AgentGraphNode }> = ({ node }) => {
  const meta = statusMeta(node.status);
  if (meta.glyph === 'check') return <Check className="size-3 shrink-0 text-muted" />;
  if (meta.glyph === 'cross') {
    return <X className={clsx('size-3 shrink-0', meta.tone === 'destructive' ? 'text-destructive-ink' : 'text-muted')} />;
  }
  return <span className={clsx('size-2 shrink-0 rounded-full', meta.dotClass, node.status === 'active' && 'animate-pulse')} />;
};
