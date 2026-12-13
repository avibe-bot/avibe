// Shared simple-mode draft state hook for Settings › Experimental › Information cocoon.
// Owned by SettingsSourceFilterPage so desktop header Save, desktop Variant A sheet,
// and phone panel stay synchronized without losing edits across viewport resizes.
import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  isSimpleConfigReady,
  SOURCE_FILTER_PROMPT_MAX_LENGTH,
  type SourceFilterFailurePolicy,
  type SourceFilterSimpleConfig,
  type SourceFilterSimpleTool,
  type SourceFilterStatus,
} from './sourceFilterApi';

const BASE_TOOLS: readonly SourceFilterSimpleTool[] = ['web_search', 'web_fetch', 'read', 'bash'];
const ALL_TOOLS_WITH_X: readonly SourceFilterSimpleTool[] = ['web_search', 'web_fetch', 'x_search', 'read', 'bash'];
const EMPTY_SIMPLE: SourceFilterSimpleConfig = {
  tools: [],
  model: '',
  effort: null,
  prompt: '',
  on_failure: 'block',
};

function sameSimpleConfig(a: SourceFilterSimpleConfig, b: SourceFilterSimpleConfig): boolean {
  if (a.model !== b.model || a.effort !== b.effort || a.prompt !== b.prompt || a.on_failure !== b.on_failure) {
    return false;
  }
  if (a.tools.length !== b.tools.length) return false;
  return a.tools.every((tool, idx) => tool === b.tools[idx]);
}

export interface SimpleDraftState {
  draft: SourceFilterSimpleConfig;
  visibleTools: readonly SourceFilterSimpleTool[];
  dirty: boolean;
  ready: boolean;
  promptTooLong: boolean;
  canSave: boolean;
  justSaved: boolean;
  missingItems: string[];
  toggleTool: (tool: SourceFilterSimpleTool) => void;
  setModelAndEffort: (next: { model: string; effort: string | null }) => void;
  setPrompt: (prompt: string) => void;
  setOnFailure: (onFailure: SourceFilterFailurePolicy) => void;
  handleSave: () => Promise<void>;
}

export function useSourceFilterSimpleDraft(
  status: SourceFilterStatus | null,
  saving: boolean,
  onSaveSimple: (next: SourceFilterSimpleConfig) => Promise<boolean>,
): SimpleDraftState {
  const { t } = useTranslation();
  const serverSimple = status?.simple ?? EMPTY_SIMPLE;
  const [draft, setDraft] = useState<SourceFilterSimpleConfig>(() => ({
    ...serverSimple,
    tools: [...serverSimple.tools],
  }));
  const [justSaved, setJustSaved] = useState(false);

  // Sync draft when server-stored simple config updates (e.g. after save or initial load).
  const serverKey = useMemo(
    () => JSON.stringify(serverSimple),
    [serverSimple],
  );
  const [prevServerKey, setPrevServerKey] = useState(serverKey);
  if (prevServerKey !== serverKey) {
    setPrevServerKey(serverKey);
    setDraft({
      ...serverSimple,
      tools: [...serverSimple.tools],
    });
  }

  const visibleTools = status?.x_search_supported ? ALL_TOOLS_WITH_X : BASE_TOOLS;
  const dirty = Boolean(status) && !sameSimpleConfig(draft, serverSimple);
  const ready = isSimpleConfigReady(draft);
  const promptTooLong = draft.prompt.length > SOURCE_FILTER_PROMPT_MAX_LENGTH;
  const canSave = Boolean(status) && !saving && dirty && !promptTooLong;

  const toggleTool = (tool: SourceFilterSimpleTool) => {
    setJustSaved(false);
    setDraft((prev) => {
      const exists = prev.tools.includes(tool);
      const nextTools = exists
        ? prev.tools.filter((item) => item !== tool)
        : visibleTools.filter((item) => item === tool || prev.tools.includes(item));
      return { ...prev, tools: nextTools };
    });
  };

  const setModelAndEffort = ({ model, effort }: { model: string; effort: string | null }) => {
    setJustSaved(false);
    setDraft((prev) => ({ ...prev, model, effort }));
  };

  const setPrompt = (prompt: string) => {
    setJustSaved(false);
    setDraft((prev) => ({ ...prev, prompt }));
  };

  const setOnFailure = (onFailure: SourceFilterFailurePolicy) => {
    setJustSaved(false);
    setDraft((prev) => ({ ...prev, on_failure: onFailure }));
  };

  const handleSave = async () => {
    if (!canSave) return;
    setJustSaved(false);
    const ok = await onSaveSimple({
      ...draft,
      tools: [...draft.tools],
    });
    if (ok) {
      setJustSaved(true);
    }
  };

  const missingItems = useMemo(() => {
    const items: string[] = [];
    if (draft.tools.length === 0) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingTools'));
    }
    if (!draft.model.trim()) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingModel'));
    }
    if (!draft.prompt.trim()) {
      items.push(t('settings.experimental.sourceFilter.simple.incompleteMissingPrompt'));
    }
    return items;
  }, [draft.tools.length, draft.model, draft.prompt, t]);

  return {
    draft,
    visibleTools,
    dirty,
    ready,
    promptTooLong,
    canSave,
    justSaved,
    missingItems,
    toggleTool,
    setModelAndEffort,
    setPrompt,
    setOnFailure,
    handleSave,
  };
}
