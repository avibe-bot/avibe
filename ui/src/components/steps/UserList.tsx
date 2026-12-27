import { platformText } from '@/lib/platforms';
import { isComposingKey } from '@/lib/imeComposition';
import type { TFunction } from 'i18next';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { ContactsActionLink } from '../workbench/contacts/contactsPrimitives';
import {
  Bot,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  KeyRound,
  Loader2,
  Lock,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  User,
  X,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { useApi } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { useBots } from '../../context/BotsContext';
import { nextBotActivityReadOrder } from '../../lib/bots';
import { useToast } from '../../context/ToastContext';
import { getEnabledPlatforms, platformSupportsToolcallDelivery } from '../../lib/platforms';
import { FolderBrowser } from '../ui/folder-browser';
import { copyTextToClipboard } from '../../lib/utils';
import { PlatformIcon } from '../visual';
import { BotRouteMeta } from '../shared/BotRouteMeta';
import { RoutingConfigPanel } from '../shared/RoutingConfigPanel';
import { ApiError } from '../../lib/apiClient/transport';
import { scopeRouteSummary } from '../../lib/scopeRouteSummary';
import { useAllKnownEffortMenus } from '../../lib/modelLabelMemory';
import { scopeSettingsChange, USER_SCOPE_FIELDS, type ScopeRoutingSettings } from '../../lib/scopeSettingsPatch';
import { startVisibleTicker } from '../../lib/useVisibleNow';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogTitle } from '../ui/dialog';
import { Input } from '../ui/input';
import { SearchBox } from '../ui/search-box';

interface UserConfig {
  expected_agent_name?: string | null;
  expected_bot_handle?: string | null;
  bot_available?: boolean;
  display_name: string;
  display_name_custom?: boolean;
  is_admin: boolean;
  bound_at: string;
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string;
  routing: ScopeRoutingSettings;
}

interface BindCodeItem {
  code: string;
  type: string;
  created_at: string;
  expires_at: string | null;
  is_active: boolean;
  used_by: string[];
}

interface AggregatedUser {
  key: string; // `${platform}::${userId}`
  platform: string;
  userId: string;
  config: UserConfig;
}

const AVATAR_TONES = [
  { textCls: 'text-mint-ink', bg: 'rgba(91,255,160,0.12)', border: 'rgba(91,255,160,0.33)' },
  { textCls: 'text-cyan-ink', bg: 'rgba(63,224,229,0.12)', border: 'rgba(63,224,229,0.33)' },
  { textCls: 'text-violet-ink', bg: 'rgba(124,91,255,0.12)', border: 'rgba(124,91,255,0.33)' },
  { textCls: 'text-gold-ink', bg: 'rgba(255,200,87,0.12)', border: 'rgba(255,200,87,0.33)' },
];

const hashCode = (s: string) => {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  return Math.abs(h);
};

const PLACEHOLDER_DISPLAY_NAMES = new Set(['wechat user']);

const realDisplayName = (displayName: string | null | undefined, userId: string): string | null => {
  const trimmed = (displayName || '').trim();
  if (!trimmed) return null;
  const lower = trimmed.toLowerCase();
  if (lower === userId.trim().toLowerCase()) return null;
  if (PLACEHOLDER_DISPLAY_NAMES.has(lower)) return null;
  return trimmed;
};

const platformDmFallback = (t: TFunction, platform: string): string => {
  switch (platform) {
    case 'slack':
      return t('userList.dmFallback.slack');
    case 'wechat':
      return t('userList.dmFallback.wechat');
    case 'discord':
      return t('userList.dmFallback.discord');
    case 'lark':
      return t('userList.dmFallback.lark');
    case 'feishu':
      return t('userList.dmFallback.feishu');
    case 'telegram':
      return t('userList.dmFallback.telegram');
    default:
      return t('userList.dmFallback.other', { platform: platformText(t, platform, 'title') });
  }
};

const compareStableUnnamed = (a: AggregatedUser, b: AggregatedUser): number => {
  const aBound = a.config.bound_at || '';
  const bBound = b.config.bound_at || '';
  if (aBound && !bBound) return -1;
  if (!aBound && bBound) return 1;
  if (aBound !== bBound) return aBound < bBound ? -1 : 1;
  return a.userId < b.userId ? -1 : a.userId > b.userId ? 1 : 0;
};

const getInitials = (name: string): string => {
  const trimmed = name.trim();
  const parts = trimmed.split(/\s+/);
  if (parts.length >= 2) {
    const first = [...parts[0]][0] || '';
    const last = [...parts[parts.length - 1]][0] || '';
    return (first + last).toUpperCase();
  }
  const onlyAlpha = trimmed.replace(/[^a-zA-Z]/g, '');
  return [...(onlyAlpha || trimmed)].slice(0, 2).join('').toUpperCase();
};

const displayNameForUser = (
  u: AggregatedUser,
  t: TFunction,
  unnamedOrdinalByKey: ReadonlyMap<string, number>,
): string => {
  const real = realDisplayName(u.config.display_name, u.userId);
  if (real) return real;
  const fallback = platformDmFallback(t, u.platform);
  const ordinal = unnamedOrdinalByKey.get(u.key);
  return ordinal !== undefined ? t('userList.dmFallback.indexed', { label: fallback, index: ordinal }) : fallback;
};

interface RemarkFieldProps {
  realName: string | null;
  rawDisplayName: string;
  isCustom: boolean;
  fallbackTitle: string;
  disabled: boolean;
  onSave: (nextDisplayName: string) => void;
}

const RemarkField: React.FC<RemarkFieldProps> = ({
  realName,
  rawDisplayName,
  isCustom,
  fallbackTitle,
  disabled,
  onSave,
}) => {
  const { t } = useTranslation();
  const inputId = useId();
  const hintId = useId();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const skipNextBlurRef = useRef(false);
  const lastSubmittedRef = useRef<string | null>(null);

  const savedValue = isCustom ? (rawDisplayName || '').trim() : '';
  const [draft, setDraft] = useState(savedValue);
  const [prevSaved, setPrevSaved] = useState(savedValue);
  if (prevSaved !== savedValue) {
    setPrevSaved(savedValue);
    setDraft(savedValue);
  }

  const placeholder = !isCustom && realName ? realName : fallbackTitle;

  const commit = (rawValue: string) => {
    if (disabled) return;
    const trimmed = rawValue.trim();
    if (trimmed === savedValue) {
      if (rawValue !== savedValue) setDraft(savedValue);
      return;
    }
    if (lastSubmittedRef.current === trimmed) return;
    lastSubmittedRef.current = trimmed;
    onSave(trimmed);
  };

  const handleClearOrReset = () => {
    if (disabled) return;
    lastSubmittedRef.current = null;
    setDraft('');
    if (isCustom) {
      lastSubmittedRef.current = '';
      onSave('');
    }
  };

  return (
    <div className="border-t border-border/60 px-5 py-3.5">
      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between sm:gap-6">
        <div className="min-w-0 flex-1">
          <label
            htmlFor={inputId}
            className="block text-scope-row font-medium text-foreground"
          >
            {t('userList.remarkLabel')}
          </label>
          <div
            id={hintId}
            className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-scope-body leading-snug text-muted"
          >
            {disabled ? (
              <span className="inline-flex items-center gap-1">
                <Lock size={12} className="shrink-0" />
                {t('channelList.botLockedOwnerOnly')}
              </span>
            ) : isCustom ? (
              <>
                <span className="text-mint-ink">{t('userList.remarkHintCustom')}</span>
                <button
                  type="button"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={handleClearOrReset}
                  className="text-muted underline decoration-border-strong underline-offset-2 transition-colors hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {t('userList.remarkReset')}
                </button>
              </>
            ) : realName ? (
              <span>{t('userList.remarkHintPlatform')}</span>
            ) : (
              <span>{t('userList.remarkHintFallback')}</span>
            )}
          </div>
        </div>
        <div className="relative w-full shrink-0 sm:w-[280px] md:w-[320px]">
          <Input
            ref={inputRef}
            id={inputId}
            type="text"
            maxLength={80}
            value={draft}
            disabled={disabled}
            placeholder={placeholder}
            aria-label={t('userList.remarkLabel')}
            aria-describedby={hintId}
            onChange={(e) => {
              lastSubmittedRef.current = null;
              setDraft(e.target.value);
            }}
            onBlur={() => {
              if (skipNextBlurRef.current) {
                skipNextBlurRef.current = false;
                return;
              }
              commit(draft);
            }}
            onKeyDown={(e) => {
              if (isComposingKey(e)) return;
              if (e.key === 'Enter') {
                e.preventDefault();
                commit(draft);
              } else if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                skipNextBlurRef.current = true;
                lastSubmittedRef.current = null;
                setDraft(savedValue);
                inputRef.current?.blur();
              }
            }}
            className={clsx(
              'h-8 text-scope-body',
              !disabled && draft.length > 0 && 'pr-8',
              disabled && 'cursor-default opacity-60',
            )}
          />
          {!disabled && draft.length > 0 && (
            <button
              type="button"
              onMouseDown={(e) => e.preventDefault()}
              onClick={handleClearOrReset}
              aria-label={t('userList.remarkClear')}
              title={t('userList.remarkClear')}
              className="absolute right-1.5 top-1/2 grid size-6 -translate-y-1/2 place-items-center rounded-md text-muted transition-colors hover:bg-wash hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X size={13} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

const formatExpiry = (expiresAt: string | null): string => {
  if (!expiresAt) return '';
  const ms = new Date(expiresAt).getTime() - Date.now();
  if (ms <= 0) return '00:00';
  const totalSeconds = Math.floor(ms / 1000);
  const days = Math.floor(totalSeconds / 86_400);
  if (days > 0) return `${days}d`;
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
};

// ─── Bind Code Section ───────────────────────────────────────────────────

interface BindCodeCardProps {
  refreshTrigger: number;
  onCodesChanged: () => void;
}

const BindCodeCard: React.FC<BindCodeCardProps> = ({ refreshTrigger, onCodesChanged }) => {
  const { t } = useTranslation();
  const api = useApi();
  const { mainBot, mainBotUnavailable, displayName: botDisplayName } = useBots();
  const { showToast } = useToast();
  const usableMainBotName = mainBot && !mainBotUnavailable ? botDisplayName(mainBot) : null;
  const [codes, setCodes] = useState<BindCodeItem[]>([]);
  const [codesLoaded, setCodesLoaded] = useState(false);
  const [codesLoading, setCodesLoading] = useState(true);
  const [codesFailed, setCodesFailed] = useState(false);
  const codesSeqRef = useRef(0);
  const [showFormModal, setShowFormModal] = useState(false);
  const [showAllModal, setShowAllModal] = useState(false);
  const [newType, setNewType] = useState<'one_time' | 'expiring'>('one_time');
  const [newExpiry, setNewExpiry] = useState('');
  const [copiedCode, setCopiedCode] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [tick, setTick] = useState(0);

  const readCodes = useCallback(async () => {
    const seq = (codesSeqRef.current += 1);
    try {
      const result = await api.getBindCodes();
      if (seq !== codesSeqRef.current) return;
      if (result?.ok && Array.isArray(result.bind_codes)) {
        setCodes(result.bind_codes);
        setCodesLoaded(true);
        setCodesFailed(false);
      } else {
        setCodesFailed(true);
      }
    } catch (e) {
      if (seq !== codesSeqRef.current) return;
      if (isAuthorizationRefusal(e)) {
        setCodes([]);
        setCodesLoaded(false);
      }
      setCodesFailed(true);
    } finally {
      if (seq === codesSeqRef.current) setCodesLoading(false);
    }
  }, [api]);

  const loadCodes = useCallback(async () => {
    setCodesLoading(true);
    setCodesFailed(false);
    await readCodes();
  }, [readCodes]);

  useEffect(() => {
    void readCodes();
  }, [readCodes, refreshTrigger]);

  const getCodeStatus = (bc: BindCodeItem) => {
    if (!bc.is_active) return bc.type === 'one_time' && bc.used_by.length > 0 ? 'used' : 'inactive';
    if (bc.type === 'expiring' && bc.expires_at && new Date(bc.expires_at) < new Date()) return 'expired';
    return 'active';
  };

  const activeCodes = useMemo(() => codes.filter((bc) => getCodeStatus(bc) === 'active'), [codes, tick]);
  const otherCodes = useMemo(() => codes.filter((bc) => getCodeStatus(bc) !== 'active'), [codes, tick]);
  const hasActiveExpiringCode = activeCodes.some((bc) => bc.type === 'expiring' && Boolean(bc.expires_at));
  const primary = activeCodes[0];
  const moreCount = Math.max(0, activeCodes.length - 1);

  // Tick every second only when an active expiring bind code exists and the tab is visible.
  useEffect(() => {
    if (!hasActiveExpiringCode) return undefined;
    let skipInitial = true;
    const stop = startVisibleTicker(() => {
      if (skipInitial) return;
      setTick((v) => v + 1);
    }, 1000);
    skipInitial = false;
    return stop;
  }, [hasActiveExpiringCode]);

  const handleCreate = async () => {
    setLoading(true);
    try {
      const result = await api.createBindCode(newType, newType === 'expiring' ? newExpiry : undefined);
      if (result.ok) {
        showToast(t('bindCode.created'));
        setShowFormModal(false);
        setNewType('one_time');
        setNewExpiry('');
        loadCodes();
        onCodesChanged();
      }
    } catch (e) {
      console.error('Failed to create bind code:', e);
    } finally {
      setLoading(false);
    }
  };

  const handleDelete = async (code: string) => {
    try {
      const result = await api.deleteBindCode(code);
      if (result.ok) {
        showToast(t('bindCode.deleted'));
        loadCodes();
        onCodesChanged();
      }
    } catch (e) {
      console.error('Failed to delete bind code:', e);
    }
  };

  const handleCopy = async (code: string) => {
    const copied = await copyTextToClipboard(`bind ${code}`);
    if (!copied) {
      showToast(t('common.copyFailed'), 'error');
      return;
    }
    setCopiedCode(code);
    setTimeout(() => setCopiedCode(null), 2000);
  };

  return (
    <>
      <div
        className="flex flex-col gap-5 rounded-2xl border bg-surface-2/40 p-5 shadow-elevation-0 md:flex-row md:flex-wrap md:items-stretch md:justify-between md:gap-6 md:p-6"
        style={{ borderColor: 'rgba(91,255,160,0.33)' }}
      >
        {/* Actions area — appears first on mobile, right on desktop */}
        <div className="-order-1 flex flex-col items-stretch gap-3 md:order-none md:shrink-0 md:items-end">
          {primary ? (
            <ActiveCodeBox
              code={primary}
              onCopy={() => handleCopy(primary.code)}
              copied={copiedCode === primary.code}
              t={t}
            />
          ) : !codesLoaded && codesLoading ? (
            <span className="inline-flex items-center gap-1.5 text-[11px] text-muted" aria-label={t('common.loading')}>
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            </span>
          ) : !codesLoaded && codesFailed ? (
            <div role="alert" className="flex items-center gap-2 text-[11px] text-destructive-ink">
              <span>{t('waits.loadErrorInitial')}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => void loadCodes()}>
                {t('common.retry')}
              </Button>
            </div>
          ) : (
            <span className="inline-flex items-center gap-1.5 font-mono text-[10px] font-bold tracking-[0.12em] text-muted">
              <span className="size-1.5 rounded-full bg-muted" />
              {t('bindCode.noActiveCode')}
            </span>
          )}
          {codesLoaded && codesFailed && (
            <div role="alert" className="flex items-center gap-2 text-[11px] text-destructive-ink">
              <span>{t('waits.loadError')}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => void loadCodes()} disabled={codesLoading}>
                {t('common.retry')}
              </Button>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-2">
            {moreCount > 0 || otherCodes.length > 0 ? (
              <Button
                type="button"
                variant="secondary"
                size="xs"
                onClick={() => setShowAllModal(true)}
                className="text-muted hover:text-foreground"
              >
                {moreCount > 0
                  ? t('bindCode.viewMore', { count: moreCount })
                  : t('bindCode.viewUnavailable', { count: otherCodes.length })}
              </Button>
            ) : null}
            {primary && (
              <Button
                type="button"
                variant="secondary"
                size="xs"
                onClick={() => handleDelete(primary.code)}
                className="text-muted hover:border-destructive/40 hover:text-destructive-ink"
              >
                {t('bindCode.revoke')}
              </Button>
            )}
            <Button type="button" variant="brand" size="xs" onClick={() => setShowFormModal(true)}>
              <Plus size={14} strokeWidth={2.4} />
              {primary ? t('bindCode.newCode') : t('bindCode.createCode')}
            </Button>
          </div>
        </div>

        {/* Invite copy — appears below actions on mobile, left on desktop */}
        <div className="flex min-w-0 flex-col gap-2.5 md:flex-1">
          <span className="inline-flex w-max items-center gap-1.5 rounded-full border border-mint/40 bg-mint-soft px-2.5 py-1 font-mono text-[10px] font-bold tracking-[0.12em] text-mint-ink">
            <KeyRound size={11} strokeWidth={2.4} />
            {t('bindCode.badge')}
          </span>
          <h3 className="text-[18px] font-bold leading-tight tracking-[-0.3px] text-foreground">
            {t('bindCode.inviteTitle')}
          </h3>
          <p className="max-w-[560px] text-[13px] leading-[1.55] text-muted">
            {usableMainBotName
              ? t('bindCode.inviteDescriptionWithBot', { bot: usableMainBotName })
              : t('bindCode.inviteDescription')}
          </p>
        </div>
      </div>

      {showFormModal && (
        <Modal title={t('bindCode.newCode')} onClose={() => setShowFormModal(false)}>
          <div className="space-y-4 p-4 text-sm">
            <div className="flex items-center gap-4">
              <span className="text-muted">{t('bindCode.codeType')}</span>
              <label className="flex items-center gap-1.5 text-foreground">
                <input
                  type="radio"
                  checked={newType === 'one_time'}
                  onChange={() => setNewType('one_time')}
                  className="text-mint-ink"
                />
                {t('bindCode.oneTime')}
              </label>
              <label className="flex items-center gap-1.5 text-foreground">
                <input
                  type="radio"
                  checked={newType === 'expiring'}
                  onChange={() => setNewType('expiring')}
                  className="text-mint-ink"
                />
                {t('bindCode.expiring')}
              </label>
            </div>
            {newType === 'expiring' && (
              <div className="flex items-center gap-3">
                <label className="text-muted">{t('bindCode.expirationDate')}</label>
                <Input
                  type="date"
                  value={newExpiry}
                  onChange={(e) => setNewExpiry(e.target.value)}
                  min={new Date().toISOString().split('T')[0]}
                />
              </div>
            )}
            <Button
              type="button"
              variant="brand"
              size="xs"
              onClick={handleCreate}
              disabled={loading || (newType === 'expiring' && !newExpiry)}
            >
              {t('bindCode.generate')}
            </Button>
          </div>
        </Modal>
      )}

      {showAllModal && (
        <Modal title={t('bindCode.allCodesTitle')} onClose={() => setShowAllModal(false)}>
          <div className="max-h-[60vh] overflow-y-auto p-2">
            {codes.length === 0 ? (
              <p className="p-4 text-sm text-muted">{t('bindCode.noCodes')}</p>
            ) : (
              <div className="divide-y divide-border">
                {codes.map((bc) => {
                  const status = getCodeStatus(bc);
                  return (
                    <div key={bc.code} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <code className="rounded border border-edge bg-surface px-2 py-0.5 font-mono text-[12px] text-foreground shadow-elevation-0">bind {bc.code}</code>
                        <span
                          className={clsx(
                            'rounded-full border px-2 py-0.5 text-[10px] font-mono font-bold tracking-[0.12em]',
                            status === 'active' && 'border-mint/40 bg-mint-soft text-mint-ink',
                            status === 'used' && 'border-edge text-muted bg-field',
                            status === 'expired' && 'border-gold/40 bg-gold/10 text-gold-ink',
                            status === 'inactive' && 'border-edge text-muted bg-field',
                          )}
                        >
                          {t(`bindCode.${status}`)}
                        </span>
                        <span className="text-[11px] text-muted">
                          {bc.type === 'one_time' ? t('bindCode.oneTime') : t('bindCode.expiring')}
                        </span>
                        {bc.used_by.length > 0 && (
                          <span className="text-[11px] text-muted">{t('bindCode.usedBy', { count: bc.used_by.length })}</span>
                        )}
                        {bc.expires_at && (
                          <span className="text-[11px] text-muted">
                            {t('bindCode.expiresAt', { date: new Date(bc.expires_at).toLocaleDateString() })}
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => handleCopy(bc.code)}
                          title={t('bindCode.copy')}
                          className="rounded p-1.5 text-muted transition-colors hover:text-foreground"
                        >
                          {copiedCode === bc.code ? <Check size={14} className="text-mint-ink" /> : <Copy size={14} />}
                        </button>
                        {bc.is_active && (
                          <button
                            type="button"
                            onClick={() => handleDelete(bc.code)}
                            title={t('bindCode.delete')}
                            className="rounded p-1.5 text-muted transition-colors hover:text-destructive-ink"
                          >
                            <Trash2 size={14} />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </Modal>
      )}
    </>
  );
};

const ActiveCodeBox: React.FC<{
  code: BindCodeItem;
  onCopy: () => void;
  copied: boolean;
  t: TFunction;
}> = ({ code, onCopy, copied, t }) => {
  const expiryLabel = code.type === 'expiring' && code.expires_at
    ? t('bindCode.expiresIn', { time: formatExpiry(code.expires_at) })
    : t('bindCode.noExpiry');

  return (
    <div className="flex flex-col items-stretch gap-1 md:items-end">
      <span className="font-mono text-[10px] font-bold tracking-[0.12em] text-gold-ink">
        {t('bindCode.activeCodeLabel')} · {expiryLabel}
      </span>
      <button
        type="button"
        onClick={onCopy}
        className="inline-flex items-center justify-between gap-2.5 rounded-lg border bg-background px-4 py-2.5 transition-colors hover:brightness-110 md:justify-start"
        style={{ borderColor: 'rgba(255,200,87,0.33)' }}
        title={t('bindCode.copy')}
      >
        <span className="font-mono text-[18px] font-bold tracking-[0.12em] text-gold-ink">bind {code.code}</span>
        {copied ? (
          <Check size={14} className="shrink-0 text-mint-ink" />
        ) : (
          <Copy size={14} className="shrink-0 text-muted" />
        )}
      </button>
    </div>
  );
};

const Modal: React.FC<{ title: string; onClose: () => void; children: React.ReactNode }> = ({ title, onClose, children }) => (
  <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
    <DialogContent
      aria-describedby={undefined}
      closeLabel={title}
      className="flex min-w-0 max-h-[calc(100dvh-2rem)] w-full max-w-2xl flex-col overflow-y-auto rounded-2xl p-0"
    >
      <div className="flex min-w-0 items-center justify-between gap-3 border-b border-border px-4 py-3">
        <DialogTitle className="min-w-0 flex-1 break-words text-base font-semibold text-foreground [overflow-wrap:anywhere]">
          {title}
        </DialogTitle>
      </div>
      {children}
    </DialogContent>
  </Dialog>
);

// ─── User List Page ──────────────────────────────────────────────────────

export const UserList: React.FC = () => {
  const { capabilities } = useInstanceAuthorization();
  const canManageAccessMembers = capabilities.can_manage_access_members;
  const { t } = useTranslation();
  const knownEffortMenusByBackend = useAllKnownEffortMenus();
  const api = useApi();
  const { botForHandle, displayName: botDisplayName, refresh: refreshBots, rosterReadOrder = 0 } = useBots();
  const navigate = useNavigate();
  const location = useLocation();
  const [pinnedBotFilterUsers, setPinnedBotFilterUsers] = useState<{
    bot: string;
    keys: ReadonlySet<string>;
  }>({ bot: '', keys: new Set() });
  const [configLoaded, setConfigLoaded] = useState(false);
  const [configFailed, setConfigFailed] = useState(false);
  const [configRetryNonce, setConfigRetryNonce] = useState(0);
  const [usersLoaded, setUsersLoaded] = useState(false);
  const [usersLoading, setUsersLoading] = useState(true);
  const [usersLoadFailed, setUsersLoadFailed] = useState(false);
  const [lastPageLoadOrder, setLastPageLoadOrder] = useState(0);
  const [lastBindingSaveOrder, setLastBindingSaveOrder] = useState(0);
  const loadUsersSeqRef = useRef(0);

  const pinBotFilterUserKeys = (targetBot: string | null, keys: string[]) => {
    if (!targetBot || keys.length === 0) return;
    setPinnedBotFilterUsers((prev) => {
      const base = prev.bot === targetBot ? prev.keys : new Set<string>();
      let changed = prev.bot !== targetBot;
      const next = new Set(base);
      for (const key of keys) {
        if (!next.has(key)) {
          next.add(key);
          changed = true;
        }
      }
      return changed ? { bot: targetBot, keys: next } : prev;
    });
  };
  const { showToast } = useToast();
  const [savingRows, setSavingRows] = useState<Record<string, number>>({});
  const [newSessionRows, setNewSessionRows] = useState<Record<string, boolean>>({});
  const [usersByPlatform, setUsersByPlatform] = useState<Record<string, Record<string, UserConfig>>>({});
  const usersByPlatformRef = useRef<Record<string, Record<string, UserConfig>>>({});
  useEffect(() => {
    usersByPlatformRef.current = usersByPlatform;
  }, [usersByPlatform]);
  const [config, setConfig] = useState<any>({});
  const [browsingCwdFor, setBrowsingCwdFor] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [showDisabled, setShowDisabled] = useState(false);
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const rowRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const [refreshTrigger, setRefreshTrigger] = useState(0);
  const userSaveVersionRef = useRef<Record<string, number>>({});
  const routeSaveVersionRef = useRef<Record<string, number>>({});
  const remarkSaveVersionRef = useRef<Record<string, number>>({});
  const remarkSavingRef = useRef<Record<string, number>>({});
  const remarkCommittedBaseRef = useRef<Record<string, { display_name: string; display_name_custom?: boolean }>>({});

  const enabledPlatforms = useMemo(() => getEnabledPlatforms(config), [config]);
  const vibeAgents = config.agent_catalog?.agents || [];
  const defaultAgentName = config.agent_catalog?.default_agent_name || null;
  const agentByName = useMemo(
    () => Object.fromEntries(vibeAgents.map((agent: any) => [agent.name, agent])),
    [vibeAgents]
  );

  useEffect(() => {
    api.getConfig().then(async (loadedConfig) => {
      try {
        const settings = await api.getSettings(loadedConfig.platform);
        setConfig({ ...loadedConfig, agent_catalog: settings.agent_catalog });
      } catch {
        setConfig(loadedConfig);
      } finally {
        setConfigFailed(false);
        setConfigLoaded(true);
      }
    }).catch((err) => {
      if (isAuthorizationRefusal(err)) {
        setUsersByPlatform({});
      }
      setConfigFailed(true);
      setConfigLoaded(true);
      setUsersLoadFailed(true);
      setUsersLoaded(false);
      setUsersLoading(false);
      setLastPageLoadOrder(nextBotActivityReadOrder());
    });
  }, [configRetryNonce]);

  const loadAllUsers = async () => {
    const seq = ++loadUsersSeqRef.current;
    if (configFailed) {
      setUsersLoading(false);
      return;
    }
    if (!enabledPlatforms.length) {
      setUsersByPlatform({});
      setUsersLoadFailed(false);
      setUsersLoaded(true);
      setUsersLoading(false);
      setLastPageLoadOrder(nextBotActivityReadOrder());
      return;
    }
    setUsersLoading(true);
    const results = await Promise.all(
      enabledPlatforms.map(async (p) => {
        try {
          const r = await api.getUsers(p);
          return [p, r.ok ? (r.users || {}) : null, !r.ok, false] as const;
        } catch (err) {
          return [p, null, true, isAuthorizationRefusal(err)] as const;
        }
      })
    );
    if (seq !== loadUsersSeqRef.current) return;
    const activeBotFilter = searchParams.get('bot')?.trim() || null;
    const matchedKeys: string[] = [];
    let hadFailure = false;
    let hadSuccess = false;
    let allRefused = results.length > 0;
    const prevUsers = usersByPlatformRef.current;
    const mergedNext: Record<string, Record<string, UserConfig>> = {};
    for (const [p, u, failed, refused] of results) {
      if (!refused) allRefused = false;
      if (failed) {
        hadFailure = true;
        if (!refused && prevUsers[p]) {
          mergedNext[p] = prevUsers[p];
        }
      } else {
        hadSuccess = true;
        mergedNext[p] = (u || {}) as Record<string, UserConfig>;
      }
    }
    usersByPlatformRef.current = mergedNext;
    setUsersByPlatform(mergedNext);
    for (const [p, map] of Object.entries(mergedNext)) {
      if (activeBotFilter) {
        for (const [userId, cfg] of Object.entries(map)) {
          if (!cfg?.routing?.agent_name && cfg?.routing?.bot_handle === activeBotFilter) {
            matchedKeys.push(`${p}::${userId}`);
          }
        }
      }
    }
    setUsersLoadFailed(hadFailure);
    if (allRefused) {
      setUsersLoaded(false);
    } else if (hadSuccess) {
      setUsersLoaded(true);
    }
    setUsersLoading(false);
    setLastPageLoadOrder(nextBotActivityReadOrder());
    pinBotFilterUserKeys(activeBotFilter, matchedKeys);
    openLinkedUser(mergedNext);
  };

  const retryLoadUsers = () => {
    if (configFailed) {
      setConfigFailed(false);
      setConfigLoaded(false);
      setUsersLoadFailed(false);
      setUsersLoading(true);
      setConfigRetryNonce((n) => n + 1);
      return;
    }
    void loadAllUsers();
  };

  // A chat that cannot show a settings form links to its row (`?platform=…&user=…`):
  // open it once it loads, then drop the link so a reload doesn't reopen it.
  const linkedScrollRef = useRef<string | null>(null);
  const openLinkedUser = (users: Record<string, Record<string, UserConfig>>) => {
    const platform = searchParams.get('platform');
    const userId = searchParams.get('user');
    const linked = platform && userId ? users[platform]?.[userId] : undefined;
    if (!platform || !userId || !linked) return;
    const key = `${platform}::${userId}`;
    setSearchQuery('');
    if (!linked.enabled) setShowDisabled(true);
    setExpandedKey(key);
    linkedScrollRef.current = key;
    setSearchParams((prev) => {
      const params = new URLSearchParams(prev);
      params.delete('platform');
      params.delete('user');
      return params;
    }, { replace: true });
  };
  useEffect(() => {
    if (!expandedKey || linkedScrollRef.current !== expandedKey) return;
    linkedScrollRef.current = null;
    rowRefs.current[expandedKey]?.scrollIntoView?.({ block: 'center' });
  }, [expandedKey]);

  useEffect(() => {
    if (!configLoaded) return;
    void loadAllUsers();
  }, [configLoaded, enabledPlatforms.join(','), refreshTrigger]);

  // Stable per-platform ordinal for 2+ unnamed users, independent of search/filter.
  const unnamedOrdinalByKey = useMemo(() => {
    const ordinals = new Map<string, number>();
    for (const [platform, users] of Object.entries(usersByPlatform)) {
      const unnamed: AggregatedUser[] = [];
      for (const [userId, cfg] of Object.entries(users)) {
        if (!realDisplayName(cfg.display_name, userId)) {
          unnamed.push({ key: `${platform}::${userId}`, platform, userId, config: cfg });
        }
      }
      if (unnamed.length >= 2) {
        unnamed.sort(compareStableUnnamed);
        unnamed.forEach((u, idx) => ordinals.set(u.key, idx + 1));
      }
    }
    return ordinals;
  }, [usersByPlatform]);

  // Aggregate users
  const aggregated = useMemo<AggregatedUser[]>(() => {
    const flat: AggregatedUser[] = [];
    for (const [platform, users] of Object.entries(usersByPlatform)) {
      for (const [userId, cfg] of Object.entries(users)) {
        flat.push({ key: `${platform}::${userId}`, platform, userId, config: cfg });
      }
    }
    return flat.sort(
      (a, b) =>
        Number(b.config.is_admin) - Number(a.config.is_admin) ||
        displayNameForUser(a, t, unnamedOrdinalByKey).localeCompare(
          displayNameForUser(b, t, unnamedOrdinalByKey),
          undefined,
          { numeric: true },
        ) ||
        a.userId.localeCompare(b.userId)
    );
  }, [usersByPlatform, t, unnamedOrdinalByKey]);

  const botFilter = searchParams.get('bot')?.trim() || null;
  const filteredBot = botFilter ? botForHandle(botFilter) : undefined;
  const botFilterName = filteredBot ? botDisplayName(filteredBot) : botFilter ? `@${botFilter}` : '';
  const otherGroupsCount = filteredBot?.rooms?.groups ?? 0;
  const clearBotFilter = () => {
    const next = new URLSearchParams(searchParams);
    next.delete('bot');
    setSearchParams(next, { replace: true });
  };

  useEffect(() => {
    if (!botFilter || (!usersLoaded && !usersLoadFailed)) return;
    void refreshBots?.();
  }, [botFilter, lastPageLoadOrder, refreshBots, usersLoadFailed, usersLoaded]);

  const activePinnedUsers = botFilter && pinnedBotFilterUsers.bot === botFilter
    ? pinnedBotFilterUsers.keys
    : null;

  // Filtered and search-applied list
  const q = searchQuery.trim().toLowerCase();
  const visibleUsers = aggregated.filter((u) => {
    const isPinnedOrExpanded = Boolean(activePinnedUsers?.has(u.key) || expandedKey === u.key);
    if (!showDisabled && !u.config.enabled && !(botFilter && isPinnedOrExpanded)) return false;
    if (
      botFilter &&
      !isPinnedOrExpanded &&
      !(!u.config.routing?.agent_name && u.config.routing?.bot_handle === botFilter)
    ) {
      return false;
    }
    if (!q) return true;
    const real = (realDisplayName(u.config.display_name, u.userId) || '').toLowerCase();
    const title = displayNameForUser(u, t, unnamedOrdinalByKey).toLowerCase();
    const platformTitle = platformText(t, u.platform, 'title').toLowerCase();
    const id = u.userId.toLowerCase();
    return real.includes(q) || title.includes(q) || platformTitle.includes(q) || id.includes(q);
  });

  // Each edit sends only what it changed on one user; the stored row it gets
  // back replaces the local one unless a newer edit of that user is in flight.
  // The row shows the save in progress; only a failure is announced.
  const persistUser = async (platform: string, userId: string, base: UserConfig, next: UserConfig) => {
    const change = scopeSettingsChange(base, next, USER_SCOPE_FIELDS);
    if (!change) return;
    const rowKey = `${platform}::${userId}`;
    const version = (userSaveVersionRef.current[rowKey] || 0) + 1;
    userSaveVersionRef.current[rowKey] = version;
    const remarkVersionAtStart = remarkSaveVersionRef.current[rowKey] || 0;
    // The session note answers the latest route change, whatever else saved since.
    const routeVersion = 'routing' in change.changes ? (routeSaveVersionRef.current[rowKey] || 0) + 1 : null;
    if (routeVersion !== null) routeSaveVersionRef.current[rowKey] = routeVersion;
    setSavingRows((prev) => ({ ...prev, [rowKey]: (prev[rowKey] || 0) + 1 }));
    try {
      const result = await api.patchScopeSettings({ platform, scope: 'user', id: userId, ...change });
      if (routeVersion !== null && routeSaveVersionRef.current[rowKey] === routeVersion) {
        setNewSessionRows((prev) => ({ ...prev, [rowKey]: result.needs_new_session === true }));
      }
      const stored = result.settings as UserConfig | undefined;
      const prevBot = base.routing?.bot_handle ?? null;
      const requestedBot = 'routing' in change.changes ? (next.routing?.bot_handle ?? null) : prevBot;
      const storedBot = stored ? (stored.routing?.bot_handle ?? null) : requestedBot;
      const bindingChanged =
        prevBot !== requestedBot ||
        prevBot !== storedBot ||
        ((base.enabled !== next.enabled || (stored && base.enabled !== stored.enabled)) &&
          Boolean(prevBot || requestedBot || storedBot));
      // Refresh before the stale-version early return so two quick edits never drop the roster sync.
      if (bindingChanged) {
        setLastBindingSaveOrder(nextBotActivityReadOrder());
        void refreshBots?.();
      }
      if (userSaveVersionRef.current[rowKey] !== version) return;
      if (stored) {
        setUsersByPlatform((prev) => {
          const current = prev[platform]?.[userId];
          const remarkChanged =
            (remarkSavingRef.current[rowKey] || 0) > 0 ||
            (remarkSaveVersionRef.current[rowKey] || 0) !== remarkVersionAtStart;
          const merged = remarkChanged && current
            ? { ...stored, display_name: current.display_name, display_name_custom: current.display_name_custom }
            : stored;
          return { ...prev, [platform]: { ...(prev[platform] || {}), [userId]: merged } };
        });
      }
    } catch (err) {
      const isConflict = err instanceof ApiError && (err.status === 409 || err.code === 'settings_conflict');
      showToast(t(isConflict ? 'userList.routeChangedElsewhere' : 'userList.settingsSaveFailed'), 'error');
      const result = await api.getUsers(platform).catch(() => null);
      if (result?.ok && userSaveVersionRef.current[rowKey] === version) {
        setUsersByPlatform((prev) => {
          const reloaded = (result.users || {}) as Record<string, UserConfig>;
          const currentMap = prev[platform] || {};
          const mergedMap: Record<string, UserConfig> = {};
          for (const [id, row] of Object.entries(reloaded)) {
            const key = `${platform}::${id}`;
            const current = currentMap[id];
            const keepRemark =
              current &&
              ((remarkSavingRef.current[key] || 0) > 0 ||
                (id === userId && (remarkSaveVersionRef.current[rowKey] || 0) !== remarkVersionAtStart));
            mergedMap[id] = keepRemark
              ? { ...row, display_name: current.display_name, display_name_custom: current.display_name_custom }
              : row;
          }
          return { ...prev, [platform]: mergedMap };
        });
      }
    } finally {
      setSavingRows((prev) => ({ ...prev, [rowKey]: Math.max(0, (prev[rowKey] || 1) - 1) }));
    }
  };

  const updateUser = (platform: string, userId: string, patch: Partial<UserConfig>) => {
    const base = (usersByPlatform[platform] || {})[userId] || defaultUserConfig();
    if (botFilter && !base.routing?.agent_name && base.routing?.bot_handle === botFilter) {
      pinBotFilterUserKeys(botFilter, [`${platform}::${userId}`]);
    }
    const next = { ...base, ...patch };
    if (!next.routing || typeof next.routing !== 'object') {
      next.routing = { agent_name: null };
    }
    setUsersByPlatform((prev) => ({ ...prev, [platform]: { ...(prev[platform] || {}), [userId]: next } }));
    void persistUser(platform, userId, base, next);
  };

  const saveRemark = async (platform: string, userId: string, rawRemark: string) => {
    if (!canManageAccessMembers) return;
    const base = (usersByPlatform[platform] || {})[userId];
    if (!base || typeof base.display_name_custom !== 'boolean') return;
    const trimmed = rawRemark.trim();
    const rowKey = `${platform}::${userId}`;
    const version = (remarkSaveVersionRef.current[rowKey] || 0) + 1;
    remarkSaveVersionRef.current[rowKey] = version;
    const prevInFlight = remarkSavingRef.current[rowKey] || 0;
    if (prevInFlight === 0) {
      remarkCommittedBaseRef.current[rowKey] = {
        display_name: base.display_name,
        display_name_custom: base.display_name_custom,
      };
    }
    remarkSavingRef.current[rowKey] = prevInFlight + 1;

    setUsersByPlatform((prev) => {
      const current = prev[platform]?.[userId];
      if (!current) return prev;
      return {
        ...prev,
        [platform]: {
          ...(prev[platform] || {}),
          [userId]: {
            ...current,
            display_name: trimmed,
            display_name_custom: trimmed.length > 0,
          },
        },
      };
    });
    setSavingRows((prev) => ({ ...prev, [rowKey]: (prev[rowKey] || 0) + 1 }));

    try {
      const result = await api.saveUsers(
        { users: { [userId]: { display_name: trimmed } } },
        platform,
      );
      if (result && (result as { ok?: boolean }).ok === false) {
        throw new Error('remark_save_failed');
      }
      const stored = (result as { users?: Record<string, UserConfig> } | null)?.users?.[userId];
      if (remarkSaveVersionRef.current[rowKey] !== version) {
        if (stored) {
          remarkCommittedBaseRef.current[rowKey] = {
            display_name: stored.display_name ?? '',
            display_name_custom: stored.display_name_custom,
          };
        }
        return;
      }
      delete remarkCommittedBaseRef.current[rowKey];
      if (stored) {
        setUsersByPlatform((prev) => {
          const current = prev[platform]?.[userId];
          if (!current) return prev;
          return {
            ...prev,
            [platform]: {
              ...(prev[platform] || {}),
              [userId]: {
                ...current,
                display_name: stored.display_name ?? '',
                display_name_custom: stored.display_name_custom,
              },
            },
          };
        });
      }
    } catch {
      showToast(t('userList.remarkSaveFailed'), 'error');
      if (remarkSaveVersionRef.current[rowKey] === version) {
        const rollback = remarkCommittedBaseRef.current[rowKey] ?? {
          display_name: base.display_name,
          display_name_custom: base.display_name_custom,
        };
        delete remarkCommittedBaseRef.current[rowKey];
        setUsersByPlatform((prev) => {
          const current = prev[platform]?.[userId];
          if (!current) return prev;
          return {
            ...prev,
            [platform]: {
              ...(prev[platform] || {}),
              [userId]: {
                ...current,
                display_name: rollback.display_name,
                display_name_custom: rollback.display_name_custom,
              },
            },
          };
        });
      }
    } finally {
      remarkSavingRef.current[rowKey] = Math.max(0, (remarkSavingRef.current[rowKey] || 1) - 1);
      setSavingRows((prev) => ({ ...prev, [rowKey]: Math.max(0, (prev[rowKey] || 1) - 1) }));
    }
  };

  const handleToggleAdmin = async (platform: string, userId: string, isAdmin: boolean) => {
    const platformUsers = usersByPlatform[platform] || {};
    const current = platformUsers[userId];
    const adminCount = Object.values(platformUsers).filter((u) => u.is_admin).length;
    if (current?.is_admin && !isAdmin && adminCount <= 1) {
      if (!confirm(t('userList.lastAdminDemoteWarning'))) return;
    }
    try {
      const result = await api.toggleAdmin(userId, isAdmin, platform);
      if (result.ok) {
        showToast(t('userList.adminToggled'));
        loadAllUsers();
      } else {
        showToast(result.error || t('userList.cannotRemoveLastAdmin'), 'error');
      }
    } catch (e) {
      console.error('Failed to toggle admin:', e);
    }
  };

  const handleRemoveUser = async (platform: string, userId: string) => {
    const platformUsers = usersByPlatform[platform] || {};
    const current = platformUsers[userId];
    const adminCount = Object.values(platformUsers).filter((u) => u.is_admin).length;
    const warningKey = current?.is_admin && adminCount <= 1 ? 'userList.lastAdminRemoveWarning' : 'userList.removeConfirm';
    if (!confirm(t(warningKey))) return;
    try {
      const result = await api.removeUser(userId, platform);
      if (result.ok) {
        showToast(t('userList.userRemoved'));
        loadAllUsers();
      } else {
        showToast(result.error || '', 'error');
      }
    } catch (e) {
      console.error('Failed to remove user:', e);
    }
  };

  const defaultUserConfig = (): UserConfig => ({
    display_name: '',
    is_admin: false,
    bound_at: '',
    enabled: true,
    show_message_types: ['assistant'],
    custom_cwd: '',
    routing: {
      agent_name: null,
      model: null,
      reasoning_effort: null,
      opencode_agent: null,
      claude_agent: null,
      codex_agent: null,
      antigravity_agent: null,
      bot_handle: null,
    },
  });

  const availableMessageTypes = (platform: string): string[] =>
    platformSupportsToolcallDelivery(config, platform) ? ['assistant', 'toolcall'] : ['assistant'];

  const anyRowSaving = Object.values(savingRows).some((count) => count > 0);
  const pageReadsPending = !configLoaded || usersLoading || (!usersLoaded && !usersLoadFailed);
  const rosterFreshForFilter = rosterReadOrder > Math.max(lastPageLoadOrder, lastBindingSaveOrder);
  const readableBoundDirect = botFilter
    ? aggregated.filter(
        (u) => u.config.enabled === true && !u.config.routing?.agent_name && u.config.routing?.bot_handle === botFilter,
      ).length
    : 0;
  const countedBoundDirect = filteredBot?.rooms?.direct ?? 0;
  const unreadableDirectCount =
    botFilter && !pageReadsPending && !anyRowSaving && rosterFreshForFilter && countedBoundDirect > readableBoundDirect
      ? countedBoundDirect - readableBoundDirect
      : 0;

  const totalCount = botFilter ? visibleUsers.length : aggregated.length;

  return (
    <>
      <div className="flex h-full flex-col gap-5">
        {/* Page header */}
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex flex-col gap-1.5">
            <h1 className="text-[28px] font-bold leading-tight tracking-[-0.4px] text-foreground">
              {t('userList.title')}
            </h1>
            <p className="text-[14px] leading-[1.55] text-muted">{t('userList.subtitle')}</p>
          </div>
          <div className="flex items-center gap-2">
            <SearchBox
              value={searchQuery}
              onValueChange={setSearchQuery}
              placeholder={t('userList.filterPlaceholder')}
              className="w-full shrink sm:w-[280px]"
            />
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => {
                if (botFilter) {
                  setPinnedBotFilterUsers({ bot: botFilter, keys: new Set() });
                }
                setRefreshTrigger((v) => v + 1);
                if (configFailed) {
                  retryLoadUsers();
                }
              }}
              title={t('common.refresh')}
              className="px-3"
            >
              <RefreshCw size={14} />
            </Button>
          </div>
        </div>

        {/* Partner filter bar when opened from a partner's settings (?bot=<handle>) */}
        {botFilter && (
          <div
            data-bot-filter={botFilter}
            className="flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5 text-xs shadow-elevation-0"
          >
            <span className="font-medium text-foreground">
              {t('userList.filteredByBot', { name: botFilterName })}
            </span>
            {otherGroupsCount > 0 && (
              <ContactsActionLink
                href={`/settings/platforms/groups?bot=${encodeURIComponent(botFilter)}`}
                onNavigate={(href) => navigate(href, { state: location.state })}
                className="font-medium text-mint-ink hover:underline"
              >
                {t('userList.moreGroups', { count: otherGroupsCount })}
              </ContactsActionLink>
            )}
            <div className="flex-1" />
            <Button type="button" variant="ghost" size="xs" onClick={clearBotFilter}>
              {t('userList.clearBotFilter')}
            </Button>
            {unreadableDirectCount > 0 && (
              <p data-bot-filter-unreadable="" className="w-full text-[11px] text-muted">
                {t('userList.unreadableRooms', { count: unreadableDirectCount })}
              </p>
            )}
          </div>
        )}

        {/* Bind code card */}
        {canManageAccessMembers && <BindCodeCard
          refreshTrigger={refreshTrigger}
          onCodesChanged={() => setRefreshTrigger((v) => v + 1)}
        />}

        {/* List header */}
        <div className="flex items-center justify-between px-1 py-2">
          <div className="flex items-center gap-2">
            <span className="text-[15px] font-semibold text-foreground">{t('userList.allUsers')}</span>
            {usersLoaded && (
              <span className="rounded-full bg-foreground/[0.08] px-1.5 py-0.5 font-mono text-[11px] font-bold text-muted">
                {totalCount}
              </span>
            )}
          </div>
          <label className="flex cursor-pointer items-center gap-1.5 text-[12px] text-muted">
            <span>{t('userList.showDisabled')}</span>
            <ToggleSwitch
              enabled={showDisabled}
              onClick={() => setShowDisabled(!showDisabled)}
            />
          </label>
        </div>

        {usersLoaded && usersLoadFailed && visibleUsers.length > 0 && !botFilter && (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
          >
            <span>{t('waits.loadError')}</span>
            <Button type="button" variant="outline" size="xs" onClick={retryLoadUsers} disabled={usersLoading}>
              {t('common.retry')}
            </Button>
          </div>
        )}

        {/* User cards (ui/design: settings/direct-messages/default) */}
        <div className="flex-1 space-y-3 overflow-y-auto p-px">
          {visibleUsers.length === 0 ? (
            pageReadsPending ? (
              <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted">
                {t('common.loading')}
              </div>
            ) : !usersLoaded && usersLoadFailed && !botFilter ? (
              <div
                role="alert"
                className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted"
              >
                <span>{t('waits.loadErrorInitial')}</span>
                <Button type="button" variant="outline" size="xs" onClick={retryLoadUsers}>
                  {t('common.retry')}
                </Button>
              </div>
            ) : searchQuery ? (
              <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted">
                {t('userList.noUsersForSearch')}
              </div>
            ) : botFilter ? (
              unreadableDirectCount > 0 ? null : (
                <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted">
                  {usersLoadFailed || (countedBoundDirect > 0 && !rosterFreshForFilter)
                    ? t('bots.settings.readFailed')
                    : t('userList.noUsersForBot', { name: botFilterName })}
                </div>
              )
            ) : usersLoadFailed ? (
              <div
                role="alert"
                className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted"
              >
                <span>{t('waits.loadErrorInitial')}</span>
                <Button type="button" variant="outline" size="xs" onClick={retryLoadUsers}>
                  {t('common.retry')}
                </Button>
              </div>
            ) : (
              <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted">
                {t('userList.noUsers')}
              </div>
            )
          ) : (
            visibleUsers.map((u) => {
              const expanded = expandedKey === u.key;
              const userConfig = u.config;
              const realName = realDisplayName(userConfig.display_name, u.userId);
              const isBot = !userConfig.is_admin && Boolean(realName && realName.toLowerCase().includes('bot'));
              const tone = AVATAR_TONES[hashCode(u.userId) % AVATAR_TONES.length];
              const displayName = displayNameForUser(u, t, unnamedOrdinalByKey);
              const baseFallback = platformDmFallback(t, u.platform);
              const ordinal = unnamedOrdinalByKey.get(u.key);
              const fallbackTitle = ordinal !== undefined
                ? t('userList.dmFallback.indexed', { label: baseFallback, index: ordinal })
                : baseFallback;
              const botHandle = userConfig.routing.bot_handle ?? null;
              const metaPrefix = userConfig.enabled
                ? (botHandle ? '' : scopeRouteSummary(userConfig.routing, agentByName, defaultAgentName, t, knownEffortMenusByBackend))
                : t('userList.disabled');
              const saving = (savingRows[u.key] || 0) > 0;

              const updateRow = (patch: Partial<UserConfig>) => updateUser(u.platform, u.userId, patch);
              const toggleEnabled = () => updateRow({ enabled: !userConfig.enabled });
              const toggleAdmin = () => canManageAccessMembers && handleToggleAdmin(u.platform, u.userId, !userConfig.is_admin);

              return (
                <div
                  key={u.key}
                  ref={(element) => { rowRefs.current[u.key] = element; }}
                  className={clsx(
                    'rounded-xl border transition-colors',
                    expanded
                      ? 'border-mint/30 bg-surface-2/70'
                      : userConfig.enabled
                        ? 'border-edge bg-surface shadow-elevation-0'
                        : 'border-edge bg-background/60 opacity-70 shadow-elevation-0'
                  )}
                >
                  {/* Master row — matches /groups layout; on phone, subtitle spans full row width below */}
                  <div
                    role="button"
                    tabIndex={0}
                    onClick={() => setExpandedKey(expanded ? null : u.key)}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === ' ' || e.key === 'Enter') {
                        e.preventDefault();
                        setExpandedKey(expanded ? null : u.key);
                      }
                    }}
                    className="grid w-full cursor-pointer grid-cols-[auto_auto_minmax(0,1fr)_auto_auto] items-center gap-x-2.5 px-4 py-3.5 text-left sm:gap-x-3.5 sm:px-5"
                  >
                    {/* Enabled toggle */}
                    <span className="col-start-1 row-start-1 sm:row-span-2" onClick={(e) => e.stopPropagation()}>
                      <ToggleSwitch
                        disabled={!canManageAccessMembers}
                        enabled={userConfig.enabled}
                        onClick={toggleEnabled}
                      />
                    </span>

                    {/* Avatar — tone-colored ring with platform corner badge */}
                    <span className="relative col-start-2 row-start-1 shrink-0 sm:row-span-2">
                      <span
                        className="flex size-[40px] items-center justify-center rounded-full border font-mono text-[13px] font-bold"
                        style={{ backgroundColor: tone.bg, borderColor: tone.border }}
                      >
                        {isBot ? (
                          <Bot size={17} className="text-muted" />
                        ) : realName ? (
                          <span className={tone.textCls}>{getInitials(realName)}</span>
                        ) : (
                          <User size={17} strokeWidth={2} className={tone.textCls} aria-hidden="true" />
                        )}
                      </span>
                      <span
                        className="absolute -bottom-1 -right-1 flex size-[20px] items-center justify-center rounded-full border border-edge shadow-[0_0_0_2px_var(--color-background)] bg-background"
                        title={platformText(t, u.platform, 'title')}
                      >
                        <PlatformIcon platform={u.platform} size={13} />
                      </span>
                    </span>

                    {/* Title */}
                    <span className="col-start-3 row-start-1 min-w-0 truncate text-[13px] font-semibold text-foreground sm:self-end">
                      {displayName}
                    </span>

                    {/* Meta + single ID — spans full card width on phone so ID is readable */}
                    <span className="col-span-5 col-start-1 row-start-2 mt-1.5 flex min-w-0 items-center gap-1 truncate font-mono text-[11px] text-muted sm:col-span-1 sm:col-start-3 sm:row-start-2 sm:mt-0 sm:self-start">
                      {userConfig.enabled && botHandle ? (
                        <>
                          <BotRouteMeta handle={botHandle} available={userConfig.bot_available} className="font-sans" />
                          <span className="min-w-0 truncate">{t('userList.botRouteMetaSuffix', { id: u.userId })}</span>
                        </>
                      ) : (
                        `${metaPrefix} · ${u.userId}`
                      )}
                    </span>

                    {/* Admin badge + saving indicator */}
                    <span className="col-start-4 row-start-1 flex shrink-0 items-center gap-2 sm:row-span-2">
                      {isBot ? (
                        <span className="inline-flex shrink-0 items-center rounded-full border border-edge px-2 py-0.5 text-[11px] font-semibold text-muted bg-field">
                          {t('userList.bot')}
                        </span>
                      ) : (
                        <span
                          role="button"
                          tabIndex={canManageAccessMembers ? 0 : -1}
                          aria-disabled={!canManageAccessMembers}
                          aria-pressed={userConfig.is_admin}
                          onClick={(e) => { e.stopPropagation(); toggleAdmin(); }}
                          onKeyDown={(e) => {
                            if (e.key === ' ' || e.key === 'Enter') {
                              e.preventDefault();
                              e.stopPropagation();
                              toggleAdmin();
                            }
                          }}
                          title={userConfig.is_admin
                            ? t('userList.demoteAdminTitle')
                            : t('userList.promoteAdminTitle')}
                          className={clsx(
                            'inline-flex shrink-0 cursor-pointer items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium transition-colors',
                            userConfig.is_admin
                              ? 'border-gold/40 bg-gold/10 font-bold text-gold-ink hover:bg-gold/15'
                              : 'border-edge text-muted hover:text-foreground bg-field'
                          )}
                        >
                          <Shield size={11} strokeWidth={2.4} />
                          {userConfig.is_admin ? t('userList.admin') : t('userList.user')}
                        </span>
                      )}

                      {saving && (
                        <Loader2 size={14} className="shrink-0 animate-spin text-muted" aria-label={t('common.saving')} />
                      )}
                    </span>

                    {/* Chevron */}
                    <span className="col-start-5 row-start-1 shrink-0 text-muted sm:row-span-2">
                      {expanded ? <ChevronUp size={18} /> : <ChevronDown size={18} />}
                    </span>
                  </div>

                  {/* Expanded body — Remark field (gated on backend partial-update flag) + RoutingConfigPanel (ui/design: settings/direct-messages/expanded) */}
                  {expanded && (
                    <>
                      {typeof userConfig.display_name_custom === 'boolean' && (
                        <RemarkField
                          realName={realName}
                          rawDisplayName={userConfig.display_name || ''}
                          isCustom={userConfig.display_name_custom}
                          fallbackTitle={fallbackTitle}
                          disabled={!canManageAccessMembers}
                          onSave={(nextName) => { void saveRemark(u.platform, u.userId, nextName); }}
                        />
                      )}
                      <RoutingConfigPanel
                        value={userConfig}
                        onChange={(patch) => updateRow(patch)}
                        onBrowseDirectory={() => setBrowsingCwdFor(u.key)}
                        globalConfig={config}
                        vibeAgents={vibeAgents}
                        defaultAgentName={defaultAgentName}
                        availableMessageTypes={availableMessageTypes(u.platform)}
                        showRequireMention={false}
                        scopeKind="user"
                        dmUser={{ name: realName ?? t('userList.dmSubjectUnnamed'), isAdmin: userConfig.is_admin }}
                        saving={saving}
                        routeNotice={newSessionRows[u.key] ? t('channelList.newSessionHint') : null}
                        footerActions={
                          <Button
                            type="button"
                            variant="secondary"
                            size="xs"
                            disabled={!canManageAccessMembers}
                            onClick={() => handleRemoveUser(u.platform, u.userId)}
                            title={t('userList.removeUser')}
                            className="text-muted hover:border-destructive/40 hover:text-destructive-ink"
                          >
                            <Trash2 size={12} />
                            {t('userList.removeUser')}
                          </Button>
                        }
                      />
                    </>
                  )}
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* Directory browser modal */}
      {browsingCwdFor && (() => {
        const found = aggregated.find((u) => u.key === browsingCwdFor);
        if (!found) return null;
        return (
          <FolderBrowser
            initialPath={found.config.custom_cwd || config.runtime?.default_cwd || '~/work'}
            onSelect={(path) => {
              updateUser(found.platform, found.userId, { custom_cwd: path });
              setBrowsingCwdFor(null);
            }}
            onClose={() => setBrowsingCwdFor(null)}
          />
        );
      })()}
    </>
  );
};
