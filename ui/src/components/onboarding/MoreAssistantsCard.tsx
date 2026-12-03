import { useEffect, useId, useState, type ReactNode } from 'react';
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { getBackendUiMeta } from '@/lib/agentBackends';
import { BackendIcon } from '../visual';
import type { AssistantId } from './collaborationTimeline';
import { mediaQuery } from './setupHandoff';

/** What a folded assistant's chip says: on, off, or that its row has something to fix. */
export type FoldedAssistantState = 'enabled' | 'notEnabled' | 'attention';

const STATE_LABEL = {
  enabled: 'onboarding.setup.enabled',
  notEnabled: 'onboarding.setup.notEnabled',
  attention: 'onboarding.setup.moreAssistantsAttention',
} as const;

/**
 * Quiet reversible disclosure row at the bottom of the grouped "Other assistants"
 * container (Proposal A). Holds less-used assistants (OpenCode) and provides the
 * structural slot for future ACP Agents, with smooth height + fade open/close motion
 * matching Avibe's disclosure tokens and full reduced-motion support.
 */
export function MoreAssistantsCard({
  backends,
  state,
  expanded,
  onToggle,
  children,
}: {
  backends: readonly AssistantId[];
  state: (backend: AssistantId) => FoldedAssistantState;
  expanded: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const panelId = useId();
  const chipsId = useId();
  const reduced = mediaQuery('(prefers-reduced-motion: reduce)');
  // Keep children mounted during the closing height transition while keeping closed
  // rows out of the accessibility tree (`inert` + unmounted once collapsed).
  const [prevExpanded, setPrevExpanded] = useState(expanded);
  const [closing, setClosing] = useState(false);
  const [visualOpen, setVisualOpen] = useState(expanded);
  const [settled, setSettled] = useState(expanded);

  if (expanded !== prevExpanded) {
    setPrevExpanded(expanded);
    if (expanded) {
      const immediate = reduced || typeof window.requestAnimationFrame !== 'function';
      setClosing(false);
      setVisualOpen(immediate);
      setSettled(immediate);
    } else {
      setVisualOpen(false);
      setSettled(false);
      setClosing(!reduced);
    }
  }

  useEffect(() => {
    if (!expanded || visualOpen || reduced || typeof window.requestAnimationFrame !== 'function') return;
    // Two frames guarantee the browser commits the 0fr start box before opening to 1fr.
    let inner = 0;
    const outer = window.requestAnimationFrame(() => {
      inner = window.requestAnimationFrame(() => setVisualOpen(true));
    });
    return () => {
      window.cancelAnimationFrame(outer);
      if (inner) window.cancelAnimationFrame(inner);
    };
  }, [expanded, visualOpen, reduced]);

  useEffect(() => {
    if (!expanded || !visualOpen || settled) return;
    const timer = window.setTimeout(() => setSettled(true), 480);
    return () => window.clearTimeout(timer);
  }, [expanded, visualOpen, settled]);

  useEffect(() => {
    if (expanded || !closing) return;
    const timer = window.setTimeout(() => setClosing(false), 380);
    return () => window.clearTimeout(timer);
  }, [expanded, closing]);

  const title = t('onboarding.setup.moreAssistants');
  const toggleLabel = t(expanded ? 'onboarding.setup.moreAssistantsHide' : 'onboarding.setup.moreAssistantsShow');

  return (
    <div className="onboarding-more-disclosure" data-expanded={expanded}>
      <button
        type="button"
        className="onboarding-more-trigger"
        aria-expanded={expanded}
        aria-controls={panelId}
        aria-label={toggleLabel}
        aria-describedby={!expanded && backends.length > 0 ? chipsId : undefined}
        onClick={onToggle}
      >
        <span className="onboarding-more-trigger-lead">
          <ChevronDown size={15} className="onboarding-more-chevron" aria-hidden="true" />
          <span className="onboarding-more-title">{title}</span>
          {!expanded && (
            <span id={chipsId} className="onboarding-more-chips">
              {backends.map((backend) => {
                const status = state(backend);
                return (
                  <span key={backend} className="onboarding-more-chip" data-backend={backend} data-state={status}>
                    <BackendIcon backend={backend} size={13} variant="brand" aria-hidden="true" />
                    <span>{getBackendUiMeta(backend).label}</span>
                    {status !== 'notEnabled' && (
                      <span className="onboarding-more-chip-state" data-state={status}>
                        {t(STATE_LABEL[status])}
                      </span>
                    )}
                  </span>
                );
              })}
            </span>
          )}
        </span>
        <span className="onboarding-more-action" aria-hidden="true">
          {t(expanded ? 'onboarding.setup.moreAssistantsCollapse' : 'onboarding.setup.moreAssistantsExpand')}
        </span>
      </button>

      <div
        id={panelId}
        className="onboarding-more-panel"
        data-open={expanded && (reduced || visualOpen)}
        data-settled={expanded && settled}
        aria-hidden={!expanded || undefined}
        inert={!expanded || undefined}
        onTransitionEnd={(event) => {
          if (event.target !== event.currentTarget) return;
          if (expanded) setSettled(true);
          else setClosing(false);
        }}
      >
        <div className="onboarding-more-panel-inner">
          {(expanded || closing) && (
            <div className="onboarding-more-panel-rows">
              {children}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
