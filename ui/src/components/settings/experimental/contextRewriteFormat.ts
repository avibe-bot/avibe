// Localized formatting helpers for Settings › Experimental › Context rewrite.
// Every i18n key is written as a full literal string so keyCoverage.test.ts verifies all keys.
import type { TFunction } from 'i18next';

import type { ContextBlockKind } from './contextRewriteApi';
import type { ContextPlanValidationError, SystemGroupKey } from './contextRewritePlan';

export function formatContextTokens(tokens: number, t: TFunction, language: string): string {
  const safe = Math.max(0, Math.round(tokens));
  const isZh = language.toLowerCase().startsWith('zh');
  if (isZh) {
    if (safe >= 10_000) {
      return t('settings.experimental.contextRewrite.tokensLarge', { count: (safe / 10_000).toFixed(1) });
    }
    if (safe >= 1_000) {
      return t('settings.experimental.contextRewrite.tokensK', { count: (safe / 1_000).toFixed(1) });
    }
    return t('settings.experimental.contextRewrite.tokensExact', { count: safe });
  }
  if (safe >= 10_000) {
    return t('settings.experimental.contextRewrite.tokensLarge', { count: Math.round(safe / 1_000).toString() });
  }
  if (safe >= 1_000) {
    return t('settings.experimental.contextRewrite.tokensK', { count: (safe / 1_000).toFixed(1) });
  }
  return t('settings.experimental.contextRewrite.tokensExact', { count: safe });
}

export function formatContextCostLine(
  tokens: number,
  costUsd: number | null,
  t: TFunction,
  language: string,
): string {
  if (tokens <= 0) {
    return t('settings.experimental.contextRewrite.costMinimal');
  }
  const tokenText = formatContextTokens(tokens, t, language);
  if (typeof costUsd === 'number' && Number.isFinite(costUsd)) {
    if (costUsd < 0.005) {
      return t('settings.experimental.contextRewrite.costSmallWithTokens', { tokens: tokenText });
    }
    return t('settings.experimental.contextRewrite.costWithPrice', {
      tokens: tokenText,
      price: costUsd.toFixed(2),
    });
  }
  return t('settings.experimental.contextRewrite.costTokensOnly', { tokens: tokenText });
}

export function formatBlockRoleLabel(kind: ContextBlockKind, t: TFunction): string {
  switch (kind) {
    case 'system':
      return t('settings.experimental.contextRewrite.roleSystem');
    case 'memo':
      return t('settings.experimental.contextRewrite.roleMemo');
    case 'user':
      return t('settings.experimental.contextRewrite.roleUser');
    case 'assistant':
      return t('settings.experimental.contextRewrite.roleAssistant');
    case 'tool':
      return t('settings.experimental.contextRewrite.roleToolPair');
  }
}

export function formatBlockHeadingLabel(kind: ContextBlockKind, t: TFunction): string {
  switch (kind) {
    case 'system':
      return t('settings.experimental.contextRewrite.roleSystem');
    case 'memo':
      return t('settings.experimental.contextRewrite.roleMemo');
    case 'user':
      return t('settings.experimental.contextRewrite.headingUser');
    case 'assistant':
      return t('settings.experimental.contextRewrite.headingAssistant');
    case 'tool':
      return t('settings.experimental.contextRewrite.roleToolPair');
  }
}

export function formatSystemGroupLabel(group: SystemGroupKey, t: TFunction): string {
  switch (group) {
    case 'builtin':
      return t('settings.experimental.contextRewrite.groupBuiltin');
    case 'agents_md':
      return t('settings.experimental.contextRewrite.groupAgentsMd');
    case 'skills':
      return t('settings.experimental.contextRewrite.groupSkills');
    case 'mcp':
      return t('settings.experimental.contextRewrite.groupMcp');
    case 'custom':
      return t('settings.experimental.contextRewrite.groupCustom');
  }
}

export function formatContextError(code: string, t: TFunction): string {
  switch (code) {
    case 'not_owner':
      return t('settings.experimental.contextRewrite.errors.notOwner');
    case 'feature_off':
      return t('settings.experimental.contextRewrite.errors.featureOff');
    case 'not_found':
      return t('settings.experimental.contextRewrite.errors.notFound');
    case 'not_vibey':
      return t('settings.experimental.contextRewrite.errors.notVibey');
    case 'archived':
      return t('settings.experimental.contextRewrite.errors.archived');
    case 'busy':
      return t('settings.experimental.contextRewrite.errors.busy');
    case 'stale_head':
      return t('settings.experimental.contextRewrite.errors.staleHead');
    case 'needs_restore_points':
      return t('settings.experimental.contextRewrite.errors.needsRestorePoints');
    case 'locked_block':
      return t('settings.experimental.contextRewrite.errors.lockedBlock');
    case 'invalid_change':
      return t('settings.experimental.contextRewrite.errors.invalidChange');
    case 'limit':
      return t('settings.experimental.contextRewrite.errors.limit');
    case 'invalid_payload':
      return t('settings.experimental.contextRewrite.errors.invalidPayload');
    default:
      return t('settings.experimental.contextRewrite.errors.unavailable');
  }
}

export function formatValidationError(error: ContextPlanValidationError, t: TFunction): string {
  switch (error) {
    case 'empty_conversation':
      return t('settings.experimental.contextRewrite.validation.emptyConversation');
    case 'first_must_be_user':
      return t('settings.experimental.contextRewrite.validation.firstMustBeUser');
    case 'empty_edit_text':
      return t('settings.experimental.contextRewrite.validation.emptyEditText');
  }
}

export function formatAutoPointPreviewName(t: TFunction, now: Date = new Date()): string {
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  return t('settings.experimental.contextRewrite.autoPointPreview', { time: `${hh}:${mm}` });
}
