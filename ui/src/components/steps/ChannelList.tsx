import { platformText } from '@/lib/platforms';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  CheckSquare,
  ChevronDown,
  ChevronUp,
  Globe,
  Hash,
  HelpCircle,
  Loader2,
  MessageSquare,
  RefreshCw,
  Square,
  Trash2,
  Users,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useApi } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { useBots } from '../../context/BotsContext';
import { nextBotActivityReadOrder } from '../../lib/bots';
import { useToast } from '../../context/ToastContext';
import { FolderBrowser } from '../ui/folder-browser';
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { ContactsActionLink } from '../workbench/contacts/contactsPrimitives';
import clsx from 'clsx';
import { getEnabledPlatforms, platformSupportsChannels, platformSupportsToolcallDelivery } from '../../lib/platforms';
import { hasUsableSecret } from '../../lib/secretFields';
import { setConfigField } from '../../lib/configMutations';
import { EyebrowBadge, PlatformIcon, WizardCard } from '../visual';
import { BotRouteMeta } from '../shared/BotRouteMeta';
import { RoutingConfigPanel } from '../shared/RoutingConfigPanel';
import { ApiError } from '../../lib/apiClient/transport';
import { scopeRouteSummary } from '../../lib/scopeRouteSummary';
import { useAllKnownEffortMenus } from '../../lib/modelLabelMemory';
import { CHANNEL_SCOPE_FIELDS, scopeSettingsChange, type ScopeRoutingSettings } from '../../lib/scopeSettingsPatch';
import { CompactSelect, ToggleSwitch } from '../settings/SettingsPrimitives';
import { Button } from '../ui/button';
import { InfoHint } from '../ui/info-hint';
import { SearchBox } from '../ui/search-box';
import { TelegramTopicList } from './TelegramTopicList';

const PLATFORM_BRAND_COLORS: Record<string, string> = {
  slack: '#4A154B',
  discord: '#5865F2',
  telegram: '#0088CC',
  lark: '#4C6EB5',
  wechat: '#07C160',
};

/** How the bot gets into a channel the list does not show. */
const inviteHintKey = (platformId: string) => {
  if (platformId === 'discord') return 'channelList.discordInviteBotHint' as const;
  if (platformId === 'lark') return 'channelList.larkInviteBotHint' as const;
  if (platformId === 'telegram') return 'channelList.telegramInviteBotHint' as const;
  return 'channelList.inviteBotHint' as const;
};

const platformBoxStyle = (platformId: string): React.CSSProperties => {
  const base = PLATFORM_BRAND_COLORS[platformId] || '#5BFFA0';
  return { backgroundColor: `${base}26`, borderColor: `${base}66` };
};

interface ChannelListProps {
  data?: any;
  onNext?: (data: any) => void;
  onBack?: () => void;
  isPage?: boolean;
  forcedPlatform?: string;
  /** When set in wizard mode, show platform tabs to switch between platforms in a single step */
  wizardPlatforms?: string[];
}

export interface ChannelConfig {
  expected_agent_name?: string | null;
  expected_bot_handle?: string | null;
  bot_available?: boolean;
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string;
  routing: ScopeRoutingSettings;
  require_mention?: boolean | null;  // null=use global default, true=require, false=don't require
  require_bind?: boolean | null;  // null/false=off, true=only bound users may use this channel
}

interface TelegramDiscoverySummary {
  discovered_count: number;
  visible_count: number;
  hidden_private_count: number;
  forum_count: number;
}

interface ChannelRefreshMeta {
  refreshing?: boolean;
  last_success_at?: string | null;
  last_attempt_at?: string | null;
  error?: string | null;
}

const getDiscordGuildAllowlist = (source: any): string[] => {
  const allowlist = source?.discordGuildAllowlist || source?.guild_allowlist || source?.discord?.guild_allowlist;
  return Array.isArray(allowlist) ? allowlist : [];
};

const buildDiscordGuildSettings = (allowlist: string[]) =>
  Object.fromEntries(allowlist.map((guildId) => [guildId, { enabled: true }]));

const addDiscordGuildToAllowlist = (allowlist: string[], selectedGuild: string): string[] => {
  const merged = [...allowlist];
  if (selectedGuild && !merged.includes(selectedGuild)) {
    merged.push(selectedGuild);
  }
  return merged;
};

/** The key a channel or Telegram topic row is tracked by on the settings page. */
const scopeRowKey = (platformId: string, channelId: string, topicId?: string) =>
  topicId ? `${platformId}::${channelId}::${topicId}` : `${platformId}::${channelId}`;

const channelScopeKey = (platformId: string, guildId: string) =>
  platformId === 'discord' ? `${platformId}:${guildId}` : platformId;

const EMPTY_CHANNEL_ROWS: never[] = [];

export const ChannelList: React.FC<ChannelListProps> = ({ data = {}, onNext, onBack, isPage, forcedPlatform, wizardPlatforms }) => {
  const { capabilities } = useInstanceAuthorization();
  const canBindBot = capabilities.can_manage_instance === true;
  const canManageAccessMembers = capabilities.can_manage_access_members;
  const { t } = useTranslation();
  const knownEffortMenusByBackend = useAllKnownEffortMenus();
  const api = useApi();
  const { botForHandle, displayName: botDisplayName, refresh: refreshBots, rosterReadOrder = 0 } = useBots();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const botFilter = searchParams.get('bot')?.trim() || null;
  const [pinnedBotFilterRows, setPinnedBotFilterRows] = useState<{
    bot: string;
    keys: ReadonlySet<string>;
  }>({ bot: '', keys: new Set() });
  const [configLoaded, setConfigLoaded] = useState(!isPage);
  const [configFailed, setConfigFailed] = useState(false);
  const [configRetryNonce, setConfigRetryNonce] = useState(0);
  const [allPlatformsLoaded, setAllPlatformsLoaded] = useState(false);
  const [loadedAllPlatforms, setLoadedAllPlatforms] = useState<ReadonlySet<string>>(() => new Set());
  const [allDiscordGuildId, setAllDiscordGuildId] = useState<string>('');
  const [allPlatformsLoadFailed, setAllPlatformsLoadFailed] = useState(false);
  const [lastPageLoadOrder, setLastPageLoadOrder] = useState(0);
  const [lastBindingSaveOrder, setLastBindingSaveOrder] = useState(0);

  const pinBotFilterKeys = (targetBot: string | null, keys: string[]) => {
    if (!targetBot || keys.length === 0) return;
    setPinnedBotFilterRows((prev) => {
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

  useEffect(() => {
    if (!isPage || !botFilter || (!allPlatformsLoaded && !allPlatformsLoadFailed)) return;
    void refreshBots?.();
  }, [allPlatformsLoadFailed, allPlatformsLoaded, botFilter, isPage, lastPageLoadOrder, refreshBots]);
  const { showToast } = useToast();
  const [loading, setLoading] = useState(false);
  // Keyed by (platform, guildId for Discord) so rows, loaded, and failed never bleed across platforms or Discord guilds.
  const [channelScopes, setChannelScopes] = useState<Record<string, { rows: any[]; loaded: boolean; failed: boolean }>>({});
  const [browseAll, setBrowseAll] = useState(false);
  const [loadingAll, setLoadingAll] = useState(false);
  const channelLoadingCountsRef = useRef({ default: 0, all: 0 });
  const allPlatformsLoadingCountRef = useRef(0);
  // Wizard multi-platform mode: show tabs instead of separate steps
  const isWizardMultiPlatform = !isPage && Array.isArray(wizardPlatforms) && wizardPlatforms.length > 1;
  const [wizardActivePlatform, setWizardActivePlatform] = useState(forcedPlatform || wizardPlatforms?.[0] || 'slack');
  const [wizardConfigsMap, setWizardConfigsMap] = useState<Record<string, Record<string, ChannelConfig>>>({});
  const scopedInitialPlatform = forcedPlatform || wizardPlatforms?.[0] || data.platform || 'slack';
  const [configs, setConfigs] = useState<Record<string, ChannelConfig>>(
    data.channelConfigsByPlatform?.[scopedInitialPlatform] || data.channelConfigs || {}
  );
  const [threadConfigs, setThreadConfigs] = useState<Record<string, Record<string, ChannelConfig>>>({});
  const [config, setConfig] = useState<any>(data);
  const [pagePlatform, setPagePlatform] = useState<string>(forcedPlatform || data.platform || 'slack');
  const [guilds, setGuilds] = useState<any[]>([]);
  const [selectedGuildIds, setSelectedGuildIds] = useState<string[]>(getDiscordGuildAllowlist(data));
  const [selectedGuild, setSelectedGuild] = useState<string>(getDiscordGuildAllowlist(data)[0] || '');
  const selectedGuildIdsRef = useRef<string[]>(getDiscordGuildAllowlist(data));
  const confirmedGuildAllowlistRef = useRef<string[]>(getDiscordGuildAllowlist(data));
  const allowlistSaveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const allowlistSaveVersionRef = useRef(0);
  const configSaveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const configVersionRef = useRef(0);
  const configRef = useRef<any>(data);
  const [telegramSummary, setTelegramSummary] = useState<TelegramDiscoverySummary | null>(null);
  const [refreshMetaByPlatform, setRefreshMetaByPlatform] = useState<Record<string, ChannelRefreshMeta>>({});
  const refreshFollowupTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const refreshFollowupVersionRef = useRef(0);
  const channelRequestVersionRef = useRef(0);
  const allPlatformsRequestVersionRef = useRef(0);
  const scopeSaveVersionRef = useRef<Record<string, number>>({});
  const routeSaveVersionRef = useRef<Record<string, number>>({});
  // Per scope row (see scopeRowKey): saves in flight, and whether the last route
  // change left a session that keeps its previous Agent.
  const [savingRows, setSavingRows] = useState<Record<string, number>>({});
  const [newSessionRows, setNewSessionRows] = useState<Record<string, boolean>>({});
  const [bindTurnedOnRows, setBindTurnedOnRows] = useState<Record<string, boolean>>({});
  const currentPlatformRef = useRef<string>('');
  // Directory browser state — tracks which channel's cwd picker is open
  const [browsingCwdFor, setBrowsingCwdFor] = useState<string | null>(null);
  // Page-mode tab/search/collapse state (only used when isPage is true)
  const [pageTab, setPageTab] = useState<string>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [expandedChannelId, setExpandedChannelId] = useState<string | null>(null);
  const [expandedTopicKey, setExpandedTopicKey] = useState<string | null>(null);
  const [showInactive, setShowInactive] = useState(true);
  // When true, also fetch channels the platform no longer returns (deleted /
  // inaccessible) so the user can review and remove them.
  const [showUnavailable, setShowUnavailable] = useState(false);
  const [removingChannelId, setRemovingChannelId] = useState<string | null>(null);
  // All-channels aggregation: keyed by platform
  const [allChannelsByPlatform, setAllChannelsByPlatform] = useState<Record<string, any[]>>({});
  const [allConfigsByPlatform, setAllConfigsByPlatform] = useState<Record<string, Record<string, ChannelConfig>>>({});
  const allChannelsByPlatformRef = useRef<typeof allChannelsByPlatform>({});
  const allConfigsByPlatformRef = useRef<Record<string, Record<string, ChannelConfig>>>({});
  useEffect(() => {
    allChannelsByPlatformRef.current = allChannelsByPlatform;
  }, [allChannelsByPlatform]);
  useEffect(() => {
    allConfigsByPlatformRef.current = allConfigsByPlatform;
  }, [allConfigsByPlatform]);
  const [allLoading, setAllLoading] = useState(false);
  const vibeAgents = config.agent_catalog?.agents || [];
  const defaultAgentName = config.agent_catalog?.default_agent_name || null;
  const agentByName = useMemo(
    () => Object.fromEntries(vibeAgents.map((agent: any) => [agent.name, agent])),
    [vibeAgents]
  );

  useEffect(() => {
    return () => {
      Object.values(refreshFollowupTimersRef.current).forEach((timer) => clearTimeout(timer));
    };
  }, []);

  const applySelectedGuildIds = (allowlist: string[]) => {
    const normalized = [...allowlist];
    selectedGuildIdsRef.current = normalized;
    setSelectedGuildIds(normalized);
  };

  const applyConfig = (nextConfig: any): number => {
    configRef.current = nextConfig;
    configVersionRef.current += 1;
    setConfig(nextConfig);
    return configVersionRef.current;
  };

  // Patch-write shape: send only the platform flag being toggled. A
  // full ``configRef`` snapshot round-trip would treat every stale field
  // it carries as intentional inside the locked merge and could revert
  // concurrent cross-process writes (installer cli_path updates, auth
  // saves, unrelated platform edits).
  const savePlatformFlagPatch = async (
    key: string,
    field: string,
    value: boolean
  ): Promise<boolean> => {
    const saveTask = configSaveQueueRef.current.then(async () => {
      await api.mutateConfig([setConfigField([key, field], value)]);
    });
    configSaveQueueRef.current = saveTask.catch(() => {});
    try {
      await saveTask;
      return true;
    } catch {
      return false;
    }
  };

  useEffect(() => {
    configRef.current = config;
  }, [config]);

  useEffect(() => {
    if (isPage) return;
    let cancelled = false;

    const targetPlatform = isWizardMultiPlatform ? wizardActivePlatform : (forcedPlatform || data.platform);
    const loadWizardPlatformSettings = async () => {
      // If we already have locally saved configs for this platform, use them
      if (isWizardMultiPlatform && wizardConfigsMap[targetPlatform]) {
        if (!cancelled) setConfigs(wizardConfigsMap[targetPlatform]);
        return;
      }
      try {
        const settings = await api.getSettings(targetPlatform);
        if (!cancelled && settings) {
          setConfig((current: any) => ({ ...current, agent_catalog: settings.agent_catalog || current.agent_catalog }));
          setConfigs(settings.channels || {});
          if (targetPlatform === 'telegram') setThreadConfigs(settings.threads || {});
        }
      } catch {
        if (!cancelled) {
          // Fallback to wizard-local state if API fetch fails.
          setConfigs(data.channelConfigsByPlatform?.[targetPlatform || 'slack'] || data.channelConfigs || {});
        }
      }
    };

    loadWizardPlatformSettings();
    return () => {
      cancelled = true;
    };
  }, [isPage, data.platform, data.channelConfigsByPlatform, forcedPlatform]);

  useEffect(() => {
    if (!isPage) {
      const allowlist = getDiscordGuildAllowlist(data);
      confirmedGuildAllowlistRef.current = allowlist;
      applySelectedGuildIds(allowlist);
      setSelectedGuild(allowlist[0] || '');
    }
  }, [data.discordGuildAllowlist, data.discord?.guild_allowlist, isPage]);


  useEffect(() => {
    if (isPage) {
      api.getConfig().then(c => {
        setConfigFailed(false);
        applyConfig(c);
        setConfigLoaded(true);
        const allowlist = getDiscordGuildAllowlist(c);
        confirmedGuildAllowlistRef.current = allowlist;
        applySelectedGuildIds(allowlist);
        setSelectedGuild(allowlist[0] || '');
        const defaultPlatform = forcedPlatform || getEnabledPlatforms(c).find((p) => platformSupportsChannels(c, p)) || c?.platform || 'slack';
        setPagePlatform(defaultPlatform);
        api.getSettings(defaultPlatform).then(s => {
          setConfig((current: any) => ({ ...current, agent_catalog: s.agent_catalog || current.agent_catalog }));
          setConfigs(s.channels || {});
          if (defaultPlatform === 'telegram') setThreadConfigs(s.threads || {});
          if (botFilter) {
            const matched: string[] = [];
            const threadsMap = (s.threads || {}) as Record<string, Record<string, ChannelConfig>>;
            for (const [cid, cfg] of Object.entries((s.channels || {}) as Record<string, ChannelConfig>)) {
              const directMatch = !cfg?.routing?.agent_name && cfg?.routing?.bot_handle === botFilter;
              const topicMatch = defaultPlatform === 'telegram' && Object.values(threadsMap[cid] || {}).some(
                (tc) => !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter,
              );
              if (directMatch || topicMatch) matched.push(scopeRowKey(defaultPlatform, cid));
            }
            pinBotFilterKeys(botFilter, matched);
          }
          if (defaultPlatform === 'discord') {
            const allowlist = getDiscordGuildAllowlist(s);
            confirmedGuildAllowlistRef.current = allowlist;
            applySelectedGuildIds(allowlist);
            setSelectedGuild(allowlist[0] || '');
          }
        }).catch(() => {});
      }).catch((err) => {
        if (isAuthorizationRefusal(err)) {
          setAllChannelsByPlatform({});
          setAllConfigsByPlatform({});
          setChannelScopes({});
          setLoadedAllPlatforms(new Set());
          setAllDiscordGuildId('');
        }
        setConfigFailed(true);
        setConfigLoaded(true);
        setAllPlatformsLoadFailed(true);
        setAllPlatformsLoaded(false);
        setLastPageLoadOrder(nextBotActivityReadOrder());
      });
    }
  }, [configRetryNonce, forcedPlatform, isPage]);

  const platform = isWizardMultiPlatform
    ? wizardActivePlatform
    : (forcedPlatform || pagePlatform || config.platform || data.platform || 'slack');
  const activeScopeKey = channelScopeKey(platform, selectedGuild);
  const activeScope = channelScopes[activeScopeKey];
  const channels = activeScope?.rows ?? EMPTY_CHANNEL_ROWS;
  const singlePlatformLoaded = activeScope?.loaded === true;
  const singlePlatformLoadFailed = activeScope?.failed === true;
  useEffect(() => {
    currentPlatformRef.current = platform;
  }, [platform]);
  const channelPlatforms = getEnabledPlatforms(config).filter((p) => platformSupportsChannels(config, p));
  const knownDiscordGuilds = [
    ...guilds,
    ...selectedGuildIds
      .filter((id) => !guilds.some((guild) => guild.id === id))
      .map((id) => ({ id, name: id })),
  ];

  // Switch platforms in wizard multi-platform mode
  const switchWizardPlatform = (newPlatform: string) => {
    if (newPlatform === wizardActivePlatform) return;
    // Save current platform's configs to map
    setWizardConfigsMap(prev => ({ ...prev, [wizardActivePlatform]: configs }));
    // Load new platform's configs from map, then from data, then empty
    const saved = wizardConfigsMap[newPlatform];
    setConfigs(saved || data.channelConfigsByPlatform?.[newPlatform] || {});
    setWizardActivePlatform(newPlatform);
    setBrowseAll(false);
    setTelegramSummary(null);
  };

  useEffect(() => {
    if (!isPage) return;
    if (!platform) return;
    let cancelled = false;
    api.getSettings(platform).then((settings) => {
      if (cancelled) return;
      const stored = (settings.channels || {}) as Record<string, ChannelConfig>;
      setConfigs(stored);
      setAllConfigsByPlatform((prev) => ({ ...prev, [platform]: stored }));
      if (platform === 'telegram') setThreadConfigs(settings.threads || {});
      if (botFilter) {
        const matched: string[] = [];
        const threadsMap = (settings.threads || {}) as Record<string, Record<string, ChannelConfig>>;
        for (const [cid, cfg] of Object.entries((settings.channels || {}) as Record<string, ChannelConfig>)) {
          const directMatch = !cfg?.routing?.agent_name && cfg?.routing?.bot_handle === botFilter;
          const topicMatch = platform === 'telegram' && Object.values(threadsMap[cid] || {}).some(
            (tc) => !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter,
          );
          if (directMatch || topicMatch) matched.push(scopeRowKey(platform, cid));
        }
        pinBotFilterKeys(botFilter, matched);
      }
      if (platform === 'discord') {
        const allowlist = getDiscordGuildAllowlist(settings);
        confirmedGuildAllowlistRef.current = allowlist;
        applySelectedGuildIds(allowlist);
        setSelectedGuild((current) => current || allowlist[0] || '');
      }
    }).catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [api, isPage, platform]);
  const botToken = platform === 'discord'
    ? (config.discord?.bot_token || data.discord?.bot_token || '')
    : platform === 'telegram'
      ? (config.telegram?.bot_token || data.telegram?.bot_token || '')
    : platform === 'lark'
      ? '' // Lark uses app_id + app_secret, not bot_token
      : (config.slack?.bot_token || config.slackBotToken || '');
  const larkAppId = config.lark?.app_id || data.lark?.app_id || '';
  const larkAppSecret = config.lark?.app_secret || data.lark?.app_secret || '';
  const larkDomain = config.lark?.domain || data.lark?.domain || 'feishu';
  const hasChannelCredentials = (platformId: string, source: any = config) => {
    if (platformId === 'lark') {
      return Boolean(source.lark?.app_id && hasUsableSecret(source.lark, 'app_secret'));
    }
    if (platformId === 'slack') return hasUsableSecret(source.slack, 'bot_token', source.slackBotToken);
    if (platformId === 'discord') return hasUsableSecret(source.discord, 'bot_token');
    if (platformId === 'telegram') return hasUsableSecret(source.telegram, 'bot_token');
    return false;
  };

  const clearRefreshFollowups = () => {
    refreshFollowupVersionRef.current += 1;
    Object.values(refreshFollowupTimersRef.current).forEach((timer) => clearTimeout(timer));
    refreshFollowupTimersRef.current = {};
  };

  const invalidateChannelContext = () => {
    clearRefreshFollowups();
    channelRequestVersionRef.current += 1;
    allPlatformsRequestVersionRef.current += 1;
  };

  const nextChannelRequestVersion = () => {
    clearRefreshFollowups();
    channelRequestVersionRef.current += 1;
    return channelRequestVersionRef.current;
  };

  const nextAllPlatformsRequestVersion = () => {
    clearRefreshFollowups();
    allPlatformsRequestVersionRef.current += 1;
    return allPlatformsRequestVersionRef.current;
  };

  const beginChannelLoading = (all: boolean) => {
    const key: 'default' | 'all' = all ? 'all' : 'default';
    channelLoadingCountsRef.current[key] += 1;
    if (all) {
      setLoadingAll(true);
    } else {
      setLoading(true);
    }
    return key;
  };

  const endChannelLoading = (key: 'default' | 'all') => {
    channelLoadingCountsRef.current[key] = Math.max(0, channelLoadingCountsRef.current[key] - 1);
    if (key === 'all') {
      if (channelLoadingCountsRef.current.all === 0) setLoadingAll(false);
    } else if (channelLoadingCountsRef.current.default === 0) {
      setLoading(false);
    }
  };

  const beginAllPlatformsLoading = () => {
    allPlatformsLoadingCountRef.current += 1;
    setAllLoading(true);
  };

  const endAllPlatformsLoading = () => {
    allPlatformsLoadingCountRef.current = Math.max(0, allPlatformsLoadingCountRef.current - 1);
    if (allPlatformsLoadingCountRef.current === 0) setAllLoading(false);
  };

  useEffect(() => () => {
    invalidateChannelContext();
  }, [platform, selectedGuild, botToken, larkAppId, larkAppSecret, larkDomain]);

  useEffect(() => {
    if (platform !== 'discord') return;
    if (selectedGuild) return;
    const preferredGuild = selectedGuildIdsRef.current[0] || getDiscordGuildAllowlist(data)[0] || '';
    if (preferredGuild) {
      setSelectedGuild(preferredGuild);
    }
  }, [platform, data.discordGuildAllowlist, selectedGuild]);

  const updateSelectedGuild = (guildId: string) => {
    setSelectedGuild(guildId);
  };

  const toggleAllowedGuild = async (guildId: string, checked: boolean) => {
    const current = selectedGuildIdsRef.current;
    const next = checked
      ? addDiscordGuildToAllowlist(current, guildId)
      : current.filter(id => id !== guildId);
    const version = allowlistSaveVersionRef.current + 1;
    allowlistSaveVersionRef.current = version;
    applySelectedGuildIds(next);
    if (!isPage) return;

    const saveTask = allowlistSaveQueueRef.current.then(async () => {
      const saved = await persistDiscordGuildAllowlist(next);
      if (saved) {
        confirmedGuildAllowlistRef.current = next;
      } else if (allowlistSaveVersionRef.current === version) {
        const confirmed = confirmedGuildAllowlistRef.current;
        applySelectedGuildIds(confirmed);
      }
    });
    allowlistSaveQueueRef.current = saveTask.catch(() => {});
    await saveTask;
  };

  const persistDiscordGuildAllowlist = async (allowlist: string[]): Promise<boolean> => {
    if (!isPage) return true;
    try {
      await api.saveSettings({ guilds: buildDiscordGuildSettings(allowlist) }, 'discord');
      showToast(t('common.saved'), 'success');
      return true;
    } catch {
      showToast(t('channelList.settingsSaveFailed'), 'error');
      return false;
    }
  };

  const loadGuilds = async () => {
    if (!botToken && !hasChannelCredentials('discord')) return;
    try {
      const result = await api.discordGuilds(botToken);
      if (result.ok) {
        setGuilds(result.guilds || []);
      }
    } catch (e) {
      console.error('Failed to load guilds:', e);
    }
  };

  const recordRefreshMeta = (platformId: string, result: any) => {
    setRefreshMetaByPlatform((prev) => ({
      ...prev,
      [platformId]: {
        refreshing: Boolean(result.refreshing),
        last_success_at: result.last_success_at || null,
        last_attempt_at: result.last_attempt_at || null,
        error: result.error || null,
      },
    }));
  };

  const scheduleRefreshFollowup = (platformId: string, all?: boolean) => {
    const existing = refreshFollowupTimersRef.current[platformId];
    if (existing) clearTimeout(existing);
    const scheduledVersion = refreshFollowupVersionRef.current;
    refreshFollowupTimersRef.current[platformId] = setTimeout(() => {
      delete refreshFollowupTimersRef.current[platformId];
      if (refreshFollowupVersionRef.current !== scheduledVersion) return;
      void loadChannels(all, false);
    }, 3000);
  };

  const scheduleAllPlatformsRefreshFollowup = () => {
    const timerKey = '__all__';
    const existing = refreshFollowupTimersRef.current[timerKey];
    if (existing) clearTimeout(existing);
    const scheduledVersion = refreshFollowupVersionRef.current;
    refreshFollowupTimersRef.current[timerKey] = setTimeout(() => {
      delete refreshFollowupTimersRef.current[timerKey];
      if (refreshFollowupVersionRef.current !== scheduledVersion) return;
      void loadAllPlatformsData(false);
    }, 3000);
  };

  const loadChannels = async (all?: boolean, force = false) => {
    const requestVersion = nextChannelRequestVersion();
    if (platform === 'lark') {
      if (!larkAppId || !hasChannelCredentials('lark')) return;
    } else if (!botToken && !hasChannelCredentials(platform)) {
      return;
    }
    const targetScopeKey = channelScopeKey(platform, selectedGuild);
    const isAll = all ?? browseAll;
    const loadingKey = beginChannelLoading(isAll);
    const setScopeLoaded = (rows: typeof channels) => {
      setChannelScopes((prev) => ({
        ...prev,
        [targetScopeKey]: { rows, loaded: true, failed: false },
      }));
    };
    const setScopeFailed = (refused: boolean) => {
      setChannelScopes((prev) => {
        const cur = prev[targetScopeKey];
        if (refused) {
          return { ...prev, [targetScopeKey]: { rows: [], loaded: false, failed: true } };
        }
        return {
          ...prev,
          [targetScopeKey]: {
            rows: cur?.rows ?? [],
            loaded: cur?.loaded ?? false,
            failed: true,
          },
        };
      });
      if (refused) {
        const nextAllChannels = { ...allChannelsByPlatformRef.current };
        delete nextAllChannels[platform];
        allChannelsByPlatformRef.current = nextAllChannels;
        setAllChannelsByPlatform(nextAllChannels);
        const nextAllConfigs = { ...allConfigsByPlatformRef.current };
        delete nextAllConfigs[platform];
        allConfigsByPlatformRef.current = nextAllConfigs;
        setAllConfigsByPlatform(nextAllConfigs);
        setLoadedAllPlatforms((prev) => {
          if (!prev.has(platform)) return prev;
          const next = new Set(prev);
          next.delete(platform);
          return next;
        });
        if (platform === 'discord') {
          setAllDiscordGuildId((cur) => (cur === selectedGuild ? '' : cur));
        }
      }
    };
    setChannelScopes((prev) => {
      const cur = prev[targetScopeKey];
      if (!cur || !cur.failed) return prev;
      return { ...prev, [targetScopeKey]: { ...cur, failed: false } };
    });
    try {
      if (platform === 'lark') {
        const result = await api.larkChats(larkAppId, larkAppSecret, larkDomain, force, showUnavailable, { quiet: true });
        if (channelRequestVersionRef.current !== requestVersion) return;
        recordRefreshMeta(platform, result);
        if (result.ok) {
          setScopeLoaded(result.channels || []);
          // Feishu's bot token can only ever list chats the bot already belongs
          // to — there is no member-vs-all-workspace distinction like Slack, so
          // "Browse All Groups" is simply a full re-discovery of the bot's
          // groups. Deliberately do NOT flip browseAll here: the "showing all
          // workspace groups" badge would be misleading for Lark.
          if (result.refreshing) scheduleRefreshFollowup(platform, isAll);
        } else {
          setScopeFailed(false);
        }
      } else if (platform === 'telegram') {
        const result = await api.telegramChats(false, showUnavailable);
        if (channelRequestVersionRef.current !== requestVersion) return;
        recordRefreshMeta(platform, result);
        if (result.ok) {
          setScopeLoaded(result.channels || []);
          setTelegramSummary(result.summary || null);
        } else {
          setScopeFailed(false);
        }
      } else if (platform === 'discord') {
        if (!selectedGuild) {
          return;
        }
        const result = await api.discordChannels(botToken, selectedGuild, force, showUnavailable);
        if (channelRequestVersionRef.current !== requestVersion) return;
        recordRefreshMeta(platform, result);
        if (result.ok) {
          const filtered = (result.channels || []).filter((c: any) => c.type === 0 || c.type === 5);
          setScopeLoaded(filtered);
          if (result.refreshing) scheduleRefreshFollowup(platform, isAll);
        } else {
          setScopeFailed(false);
        }
      } else {
        const result = await api.slackChannels(botToken, isAll, force, showUnavailable);
        if (channelRequestVersionRef.current !== requestVersion) return;
        recordRefreshMeta(platform, result);
        if (result.ok) {
          setScopeLoaded(result.channels || []);
          if (isAll) setBrowseAll(true);
          if (result.refreshing) scheduleRefreshFollowup(platform, isAll);
        } else {
          setScopeFailed(false);
        }
      }
    } catch (e) {
      if (channelRequestVersionRef.current !== requestVersion) return;
      setScopeFailed(isAuthorizationRefusal(e));
      console.error('Failed to load channels:', e);
    } finally {
      endChannelLoading(loadingKey);
    }
  };

  useEffect(() => {
    if (platform === 'lark') {
      if (larkAppId && hasChannelCredentials('lark')) {
        loadChannels();
      }
      return;
    }
    if (!botToken && !hasChannelCredentials(platform)) return;
    if (platform === 'discord') {
      loadGuilds();
      if (selectedGuild) {
        loadChannels();
      }
    } else {
      loadChannels();
    }
  }, [
    botToken,
    platform,
    selectedGuild,
    larkAppId,
    larkAppSecret,
    config.slack?.has_bot_token,
    config.discord?.has_bot_token,
    config.telegram?.has_bot_token,
    config.lark?.has_app_secret,
  ]);

  // Reload the inventory shown by the current view. In the All tab the renderer
  // uses the per-platform `channels` state for the currently selected platform
  // and `allChannelsByPlatform` for the rest, so refresh both.
  const reloadCurrentView = async (force = false) => {
    if (configFailed) {
      setConfigFailed(false);
      setConfigLoaded(false);
      setAllPlatformsLoadFailed(false);
      setConfigRetryNonce((n) => n + 1);
      return;
    }
    if (isPage && pageTab === 'all') {
      await Promise.all([loadAllPlatformsData(force), loadChannels(undefined, force)]);
    } else {
      await loadChannels(undefined, force);
    }
  };

  // Reload when the user toggles "show unavailable" so the request carries the
  // updated include_not_returned flag.
  const showUnavailableInitRef = useRef(true);
  useEffect(() => {
    if (showUnavailableInitRef.current) {
      showUnavailableInitRef.current = false;
      return;
    }
    void reloadCurrentView();
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [showUnavailable]);

  const handleRemoveChannel = async (rowPlatform: string, channelId: string, channelName?: string) => {
    const confirmed = typeof window === 'undefined'
      || window.confirm(t('channelList.removeChannelConfirm', { name: channelName || channelId }));
    if (!confirmed) return;
    setRemovingChannelId(channelId);
    try {
      const result = await api.deleteChannel(rowPlatform, channelId);
      if (result?.ok) {
        // Drop the removed channel's local settings so a later edit of another
        // channel doesn't re-persist (and thus recreate) the deleted scope.
        if (rowPlatform === platform) {
          setConfigs((prev) => {
            if (!(channelId in prev)) return prev;
            const next = { ...prev };
            delete next[channelId];
            return next;
          });
        }
        setAllConfigsByPlatform((prev) => {
          const platformConfigs = prev[rowPlatform];
          if (!platformConfigs || !(channelId in platformConfigs)) return prev;
          const nextPlatform = { ...platformConfigs };
          delete nextPlatform[channelId];
          return { ...prev, [rowPlatform]: nextPlatform };
        });
        await reloadCurrentView();
      }
    } catch (e) {
      console.error('Failed to remove channel:', e);
    } finally {
      setRemovingChannelId(null);
    }
  };

  const isChannelEnabled = (channelId: string) => {
    const channel = configs[channelId];
    return channel ? channel.enabled !== false : false;
  };

  // Setup-wizard edits stay local until the wizard saves them; the settings
  // page edits through updateConfigForPlatform.
  const updateConfig = (channelId: string, patch: Partial<ChannelConfig>) => {
    const base = configs[channelId] || defaultConfig();
    const next = { ...base, ...patch };
    if (!next.show_message_types) {
      next.show_message_types = defaultConfig().show_message_types;
    }
    if (!next.routing || typeof next.routing !== 'object') {
      next.routing = { agent_name: null };
    }
    setConfigs({ ...configs, [channelId]: next });
  };

  const defaultConfig = (): ChannelConfig => ({
    enabled: false,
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
    require_mention: null,
    require_bind: null,
  });

  const availableMessageTypes = (platformId: string): string[] =>
    platformSupportsToolcallDelivery(config, platformId) ? ['assistant', 'toolcall'] : ['assistant'];

  const selectedCount = channels.filter((channel) => isChannelEnabled(channel.id)).length;
  const currentRefreshMeta = refreshMetaByPlatform[platform] || {};
  const refreshStatusText = React.useMemo(() => {
    if (currentRefreshMeta.refreshing) return t('channelList.refreshingCache');
    if (currentRefreshMeta.error) return t('channelList.refreshFailed');
    if (currentRefreshMeta.last_success_at) {
      const parsed = new Date(currentRefreshMeta.last_success_at);
      if (!Number.isNaN(parsed.getTime())) {
        return t('channelList.lastSynced', { time: parsed.toLocaleString() });
      }
    }
    return '';
  }, [currentRefreshMeta, t]);

  // ---- Page-mode all-platforms aggregation ----
  const reloadChannelConfigs = async (platformId: string) => {
    const settings = await api.getSettings(platformId).catch(() => null);
    if (!settings) return;
    const stored = (settings.channels || {}) as Record<string, ChannelConfig>;
    setAllConfigsByPlatform((prev) => ({ ...prev, [platformId]: stored }));
    if (currentPlatformRef.current === platformId) setConfigs(stored);
    if (platformId === 'telegram') setThreadConfigs(settings.threads || {});
  };

  // Each edit sends only what it changed on one scope. Resolves to the stored
  // row, or null when nothing was sent, the save failed (the page then reloads
  // the platform), or a newer edit of the same scope owns the local row. The
  // row shows the save in progress; only a failure is announced.
  const persistScopeChange = async (
    platformId: string,
    scope: { kind: 'channel' | 'thread'; id: string; threadId?: string },
    base: ChannelConfig,
    next: ChannelConfig,
    { create = false }: { create?: boolean } = {},
  ): Promise<ChannelConfig | null> => {
    const change = scopeSettingsChange(base, next, CHANNEL_SCOPE_FIELDS) || (create ? { changes: {} } : null);
    if (!change) return null;
    const rowKey = scopeRowKey(platformId, scope.id, scope.threadId);
    const version = (scopeSaveVersionRef.current[rowKey] || 0) + 1;
    scopeSaveVersionRef.current[rowKey] = version;
    // The session note answers the latest route change, whatever else saved since.
    const routeVersion = 'routing' in change.changes ? (routeSaveVersionRef.current[rowKey] || 0) + 1 : null;
    if (routeVersion !== null) routeSaveVersionRef.current[rowKey] = routeVersion;
    setSavingRows((prev) => ({ ...prev, [rowKey]: (prev[rowKey] || 0) + 1 }));
    const requestDefaultBotOnEnable =
      canBindBot && change.changes.enabled === true && !('routing' in change.changes);
    try {
      const result = await api.patchScopeSettings({
        platform: platformId,
        scope: scope.kind,
        id: scope.id,
        ...(scope.threadId ? { thread_id: scope.threadId } : {}),
        ...(requestDefaultBotOnEnable ? { default_bot_on_enable: true } : {}),
        ...change,
      });
      if (routeVersion !== null && routeSaveVersionRef.current[rowKey] === routeVersion) {
        setNewSessionRows((prev) => ({ ...prev, [rowKey]: result.needs_new_session === true }));
      }
      const stored = result.settings as ChannelConfig | undefined;
      const prevBotHandle = base.routing?.bot_handle ?? null;
      const requestedBotHandle = 'routing' in change.changes ? (next.routing?.bot_handle ?? null) : prevBotHandle;
      const storedBotHandle = stored ? (stored.routing?.bot_handle ?? null) : requestedBotHandle;
      const bindingChanged =
        prevBotHandle !== requestedBotHandle ||
        prevBotHandle !== storedBotHandle ||
        ((base.enabled !== next.enabled || (stored && base.enabled !== stored.enabled)) &&
          Boolean(prevBotHandle || requestedBotHandle || storedBotHandle));
      // Refresh before the stale-version early return so two quick edits never drop the roster sync.
      if (bindingChanged) {
        setLastBindingSaveOrder(nextBotActivityReadOrder());
        void refreshBots?.();
      }
      if (scopeSaveVersionRef.current[rowKey] !== version) return null;
      if (!stored) return null;
      setBindTurnedOnRows((prev) => {
        const wasBot = base.routing?.bot_handle ?? null;
        const nowBot = stored.routing?.bot_handle ?? null;
        if (nowBot && nowBot !== wasBot && base.require_bind !== true && stored.require_bind === true) {
          return { ...prev, [rowKey]: true };
        }
        if (!nowBot || stored.require_bind !== true) {
          if (!prev[rowKey]) return prev;
          const nextRows = { ...prev };
          delete nextRows[rowKey];
          return nextRows;
        }
        return prev;
      });
      if (
        requestDefaultBotOnEnable &&
        !base.enabled &&
        stored.enabled &&
        Boolean(stored.routing?.bot_handle) &&
        !base.routing?.bot_handle
      ) {
        if (scope.kind === 'channel') {
          setExpandedChannelId(rowKey);
        } else if (scope.kind === 'thread' && scope.threadId) {
          setExpandedTopicKey(`${scope.id}::${scope.threadId}`);
        }
      }
      return stored;
    } catch (err) {
      const isConflict = err instanceof ApiError && (err.status === 409 || err.code === 'settings_conflict');
      showToast(
        isConflict
          ? t(scope.kind === 'thread' ? 'channelList.topicRouteChangedElsewhere' : 'channelList.routeChangedElsewhere')
          : t('channelList.settingsSaveFailed'),
        'error',
      );
      setBindTurnedOnRows((prev) => {
        if (!prev[rowKey]) return prev;
        const nextRows = { ...prev };
        delete nextRows[rowKey];
        return nextRows;
      });
      if (scopeSaveVersionRef.current[rowKey] === version) await reloadChannelConfigs(platformId);
      return null;
    } finally {
      setSavingRows((prev) => ({ ...prev, [rowKey]: Math.max(0, (prev[rowKey] || 1) - 1) }));
    }
  };

  const updateConfigForPlatform = async (
    platformId: string,
    channelId: string,
    patch: Partial<ChannelConfig>
  ) => {
    const platformConfigs = (allConfigsByPlatform[platformId] || (platformId === platform ? configs : {})) as Record<
      string,
      ChannelConfig
    >;
    const base = platformConfigs[channelId] || defaultConfig();
    if (botFilter) {
      const rowMatched =
        (!base.routing?.agent_name && base.routing?.bot_handle === botFilter) ||
        (platformId === 'telegram' &&
          Object.values(threadConfigs[channelId] || {}).some(
            (tc) => !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter,
          ));
      if (rowMatched) {
        pinBotFilterKeys(botFilter, [scopeRowKey(platformId, channelId)]);
      }
    }
    const next = { ...base, ...patch };
    if (!next.show_message_types) {
      next.show_message_types = defaultConfig().show_message_types;
    }
    if (!next.routing || typeof next.routing !== 'object') {
      next.routing = { agent_name: null };
    }
    setAllConfigsByPlatform((prev) => ({
      ...prev,
      [platformId]: { ...(prev[platformId] || platformConfigs), [channelId]: next },
    }));
    if (platformId === platform) {
      setConfigs((prev) => ({ ...prev, [channelId]: next }));
    }
    if (!isPage) return;
    const stored = await persistScopeChange(platformId, { kind: 'channel', id: channelId }, base, next);
    if (!stored) return;
    // The stored row replaces the page's copy on whichever views hold that platform.
    setAllConfigsByPlatform((prev) => ({
      ...prev,
      [platformId]: { ...(prev[platformId] || {}), [channelId]: stored },
    }));
    if (currentPlatformRef.current === platformId) {
      setConfigs((prev) => ({ ...prev, [channelId]: stored }));
    }
  };

  // A topic without an override shows its channel's settings; customizing it
  // creates the override from the channel's stored settings.
  const saveTelegramTopicConfig = async (
    channelId: string,
    topicId: string,
    patch: Partial<ChannelConfig>,
    inherited?: ChannelConfig,
  ) => {
    const existing = threadConfigs[channelId]?.[topicId];
    const base = existing || inherited || defaultConfig();
    if (botFilter) {
      const channelCfg = allConfigsByPlatform.telegram?.[channelId] || configs[channelId];
      const rowMatched =
        (!channelCfg?.routing?.agent_name && channelCfg?.routing?.bot_handle === botFilter) ||
        (!base.routing?.agent_name && base.routing?.bot_handle === botFilter) ||
        Object.values(threadConfigs[channelId] || {}).some(
          (tc) => !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter,
        );
      if (rowMatched) {
        pinBotFilterKeys(botFilter, [scopeRowKey('telegram', channelId)]);
      }
    }
    const next = { ...base, ...patch };
    const setTopic = (config: ChannelConfig) => setThreadConfigs((current) => ({
      ...current,
      [channelId]: { ...(current[channelId] || {}), [topicId]: config },
    }));
    setTopic(next);
    const stored = await persistScopeChange(
      'telegram',
      { kind: 'thread', id: channelId, threadId: topicId },
      base,
      next,
      { create: !existing },
    );
    if (stored) setTopic(stored);
  };

  // Page mode keys the open directory picker by `${platform}::${channelId}[::${topicId}]`.
  const selectBrowsedDirectory = (path: string) => {
    const [browsePlatform, browseChannelId, browseTopicId] = (browsingCwdFor || '').split('::');
    setBrowsingCwdFor(null);
    if (!browsePlatform || !browseChannelId) return;
    if (browseTopicId && threadConfigs[browseChannelId]?.[browseTopicId]) {
      void saveTelegramTopicConfig(browseChannelId, browseTopicId, { custom_cwd: path });
    } else {
      void updateConfigForPlatform(browsePlatform, browseChannelId, { custom_cwd: path });
    }
  };

  const resetTelegramTopicConfig = async (channelId: string, topicId: string) => {
    const previousTopic = threadConfigs[channelId]?.[topicId];
    if (botFilter && !previousTopic?.routing?.agent_name && previousTopic?.routing?.bot_handle === botFilter) {
      pinBotFilterKeys(botFilter, [scopeRowKey('telegram', channelId)]);
    }
    try {
      await api.deleteThreadSettings('telegram', channelId, topicId);
      setThreadConfigs((current) => {
        const nextChannel = { ...(current[channelId] || {}) };
        delete nextChannel[topicId];
        return { ...current, [channelId]: nextChannel };
      });
      if (previousTopic?.routing?.bot_handle) {
        setLastBindingSaveOrder(nextBotActivityReadOrder());
        void refreshBots?.();
      }
      setExpandedTopicKey((current) => current === `${channelId}::${topicId}` ? null : current);
      const topicRowKey = scopeRowKey('telegram', channelId, topicId);
      setBindTurnedOnRows((prev) => {
        if (!prev[topicRowKey]) return prev;
        const nextRows = { ...prev };
        delete nextRows[topicRowKey];
        return nextRows;
      });
      setNewSessionRows((prev) => {
        if (!prev[topicRowKey]) return prev;
        const nextRows = { ...prev };
        delete nextRows[topicRowKey];
        return nextRows;
      });
      showToast(t('channelList.settingsSaved'));
    } catch {
      showToast(t('channelList.settingsSaveFailed'), 'error');
    }
  };

  const loadAllPlatformsData = async (force = false) => {
    if (!isPage || configFailed) return;
    const platforms = getEnabledPlatforms(config).filter((p) => platformSupportsChannels(config, p));
    if (platforms.length === 0) {
      setAllChannelsByPlatform({});
      setAllConfigsByPlatform({});
      setLoadedAllPlatforms(new Set());
      setAllPlatformsLoadFailed(false);
      setAllPlatformsLoaded(true);
      setLastPageLoadOrder(nextBotActivityReadOrder());
      return;
    }
    const requestVersion = nextAllPlatformsRequestVersion();
    beginAllPlatformsLoading();
    setAllPlatformsLoadFailed(false);
    try {
      const results = await Promise.all(
        platforms.map(async (p) => {
          let channelsList: any[] | null = null;
          let configsMap: Record<string, ChannelConfig> | null = null;
          let threadConfigsMap: Record<string, Record<string, ChannelConfig>> | null = null;
          let discordGuildId = '';
          let asked = false;
          let refreshing = false;
          let failed = false;
          let refused = false;
          try {
            const settings = await api.getSettings(p);
            configsMap = (settings.channels || {}) as Record<string, ChannelConfig>;
            if (p === 'telegram') {
              threadConfigsMap = (settings.threads || {}) as Record<string, Record<string, ChannelConfig>>;
            }
            if (p === 'lark') {
              const appId = config.lark?.app_id || '';
              const appSecret = config.lark?.app_secret || '';
              const domain = config.lark?.domain || 'feishu';
              if (appId && hasChannelCredentials('lark')) {
                asked = true;
                const result = await api.larkChats(appId, appSecret, domain, force, showUnavailable, { quiet: true });
                recordRefreshMeta(p, result);
                refreshing = Boolean(result.refreshing);
                if (result.ok) channelsList = result.channels || [];
                else failed = true;
              }
            } else if (p === 'telegram') {
              if (hasChannelCredentials('telegram')) {
                asked = true;
                const result = await api.telegramChats(false, showUnavailable);
                if (result.ok) channelsList = result.channels || [];
                else failed = true;
              }
            } else if (p === 'discord') {
              const allowlist = getDiscordGuildAllowlist(settings);
              const guildId = allowlist[0] || selectedGuildIdsRef.current[0] || selectedGuild;
              discordGuildId = guildId;
              const token = config.discord?.bot_token || '';
              if (guildId && hasChannelCredentials('discord')) {
                asked = true;
                const result = await api.discordChannels(token, guildId, force, showUnavailable);
                recordRefreshMeta(p, result);
                refreshing = Boolean(result.refreshing);
                if (result.ok) {
                  channelsList = (result.channels || []).filter((c: any) => c.type === 0 || c.type === 5);
                } else {
                  failed = true;
                }
              }
            } else if (p === 'slack') {
              if (hasChannelCredentials('slack')) {
                asked = true;
                const result = await api.slackChannels(config.slack?.bot_token || '', false, force, showUnavailable);
                recordRefreshMeta(p, result);
                refreshing = Boolean(result.refreshing);
                if (result.ok) channelsList = result.channels || [];
                else failed = true;
              }
            }
          } catch (err) {
            failed = true;
            refused = isAuthorizationRefusal(err);
            channelsList = null;
            if (refused) {
              configsMap = null;
              threadConfigsMap = null;
            }
          }
          return { platform: p, channels: channelsList, configs: configsMap, threadConfigs: threadConfigsMap, discordGuildId, asked, refreshing, failed, refused };
        })
      );
      if (allPlatformsRequestVersionRef.current !== requestVersion) return;
      const prevChannels = allChannelsByPlatformRef.current;
      const prevConfigs = allConfigsByPlatformRef.current;
      const mergedChannels: Record<string, any[]> = {};
      const mergedConfigs: Record<string, Record<string, ChannelConfig>> = {};
      for (const r of results) {
        if (r.channels !== null) {
          mergedChannels[r.platform] = r.channels;
        } else if (!r.refused && prevChannels[r.platform]) {
          mergedChannels[r.platform] = prevChannels[r.platform];
        }
        if (r.configs !== null) {
          mergedConfigs[r.platform] = r.configs;
        } else if (!r.refused && prevConfigs[r.platform]) {
          mergedConfigs[r.platform] = prevConfigs[r.platform];
        }
      }
      allChannelsByPlatformRef.current = mergedChannels;
      allConfigsByPlatformRef.current = mergedConfigs;
      setAllChannelsByPlatform(mergedChannels);
      setAllConfigsByPlatform(mergedConfigs);
      const telegramResult = results.find((result) => result.platform === 'telegram');
      if (telegramResult?.threadConfigs) setThreadConfigs(telegramResult.threadConfigs);
      if (botFilter) {
        const matched: string[] = [];
        for (const r of results) {
          const rows = mergedChannels[r.platform] || [];
          const cfgs = mergedConfigs[r.platform] || {};
          for (const ch of rows) {
            const cfg = cfgs[ch.id];
            const directMatch = !cfg?.routing?.agent_name && cfg?.routing?.bot_handle === botFilter;
            const topicMatch =
              r.platform === 'telegram' &&
              Object.values((r.threadConfigs ?? {})[ch.id] || {}).some(
                (tc) => !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter,
              );
            if (directMatch || topicMatch) matched.push(scopeRowKey(r.platform, ch.id));
          }
        }
        pinBotFilterKeys(botFilter, matched);
      }
      const discordResult = results.find((result) => result.platform === 'discord');
      if (discordResult) {
        if (discordResult.asked && !discordResult.failed && discordResult.discordGuildId) {
          setAllDiscordGuildId(discordResult.discordGuildId);
        } else if (discordResult.refused) {
          setAllDiscordGuildId('');
        }
      }
      const refusedPlatforms = new Set(results.filter((r) => r.refused).map((r) => r.platform));
      if (refusedPlatforms.size > 0) {
        setChannelScopes((prev) => {
          let changed = false;
          const next: typeof prev = {};
          for (const [key, entry] of Object.entries(prev)) {
            const owner = key.includes(':') ? key.slice(0, key.indexOf(':')) : key;
            if (refusedPlatforms.has(owner)) {
              changed = true;
            } else {
              next[key] = entry;
            }
          }
          return changed ? next : prev;
        });
      }
      const anyFailed = results.some((r) => r.failed);
      const anySucceeded = results.some((r) => !r.failed);
      const allRefused = results.length > 0 && results.every((r) => r.refused);
      setLoadedAllPlatforms((prev) => {
        const next = new Set(prev);
        for (const r of results) {
          if (r.asked && !r.failed) next.add(r.platform);
          else if (r.refused) next.delete(r.platform);
        }
        return next;
      });
      setAllPlatformsLoadFailed(anyFailed);
      if (allRefused) {
        setAllPlatformsLoaded(false);
      } else if (anySucceeded) {
        setAllPlatformsLoaded(true);
      }
      setLastPageLoadOrder(nextBotActivityReadOrder());
      if (results.some((r) => r.refreshing)) scheduleAllPlatformsRefreshFollowup();
    } finally {
      endAllPlatformsLoading();
    }
  };

  // Load aggregated data on first All-tab activation, and refresh when config keys change
  useEffect(() => {
    if (!isPage || !configLoaded) return;
    if (pageTab !== 'all') return;
    void loadAllPlatformsData();
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [
    isPage,
    configLoaded,
    pageTab,
    config.slack?.bot_token,
    config.slack?.has_bot_token,
    config.discord?.bot_token,
    config.discord?.has_bot_token,
    selectedGuild,
    config.telegram?.bot_token,
    config.telegram?.has_bot_token,
    config.lark?.app_id,
    config.lark?.app_secret,
    config.lark?.has_app_secret,
  ]);

  // When the user picks a per-platform tab, sync pagePlatform so existing flow loads it
  useEffect(() => {
    if (!isPage) return;
    if (pageTab === 'all') return;
    if (pageTab !== pagePlatform) {
      setPagePlatform(pageTab);
    }
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [isPage, pageTab]);

  type AggregatedRow = {
    platform: string;
    channel: any;
    config: ChannelConfig;
  };

  const scopeStateForPlatform = useCallback(
    (p: string) => channelScopes[channelScopeKey(p, p === 'discord' ? selectedGuild : '')],
    [channelScopes, selectedGuild],
  );

  // Joint (All-tab) rows for a platform. For Discord, the joint read applies only
  // to the guild it was read for; switching to another guild uses that guild's own scope.
  const jointRowsForPlatform = useCallback(
    (p: string) => {
      if (!loadedAllPlatforms.has(p)) return null;
      if (p === 'discord' && selectedGuild && allDiscordGuildId && allDiscordGuildId !== selectedGuild) {
        return null;
      }
      return allChannelsByPlatform[p] ?? null;
    },
    [allChannelsByPlatform, allDiscordGuildId, loadedAllPlatforms, selectedGuild],
  );

  // Single source of truth for which read supplies a platform's rows and counts:
  // - All tab: the joint answer if present, else the platform's own rows if loaded.
  // - Platform tab: the platform's own rows if loaded (preserving e.g. Slack browse-all),
  //   else the joint answer so a failed own read keeps known rows and counts intact.
  const resolvePlatformRows = useCallback(
    (p: string, mode: 'all' | 'tab') => {
      const own = scopeStateForPlatform(p);
      const joint = jointRowsForPlatform(p);
      if (mode === 'all') {
        return joint ?? (own?.loaded ? own.rows : EMPTY_CHANNEL_ROWS);
      }
      return own?.loaded ? own.rows : (joint ?? EMPTY_CHANNEL_ROWS);
    },
    [jointRowsForPlatform, scopeStateForPlatform],
  );

  const configsForPlatform = useCallback(
    (p: string) => allConfigsByPlatform[p] || (p === platform ? configs : {}),
    [allConfigsByPlatform, configs, platform],
  );

  const platformChannelCounts = useMemo(() => {
    const counts: Record<string, { total: number; active: number }> = {};
    const platforms = getEnabledPlatforms(config).filter((p) => platformSupportsChannels(config, p));
    for (const p of platforms) {
      const channelList = resolvePlatformRows(p, pageTab === p ? 'tab' : 'all');
      const configMap = configsForPlatform(p);
      const total = channelList.length;
      const active = channelList.filter((c: any) => configMap[c.id]?.enabled !== false && configMap[c.id]?.enabled !== undefined && configMap[c.id]?.enabled).length;
      counts[p] = { total, active };
    }
    return counts;
  }, [config, configsForPlatform, pageTab, resolvePlatformRows]);

  const allTabCounts = useMemo(() => {
    let total = 0;
    let active = 0;
    for (const key of Object.keys(platformChannelCounts)) {
      total += platformChannelCounts[key].total;
      active += platformChannelCounts[key].active;
    }
    return { total, active };
  }, [platformChannelCounts]);

  // Sort channels: enabled channels first
  const sortedChannels = React.useMemo(() => {
    return [...channels].sort((a, b) => {
      const enabledDelta = Number(isChannelEnabled(b.id)) - Number(isChannelEnabled(a.id));
      if (enabledDelta !== 0) return enabledDelta;

      if (platform === 'telegram') {
        const topicDelta = Number(Boolean(b.supports_topics)) - Number(Boolean(a.supports_topics));
        if (topicDelta !== 0) return topicDelta;

        const rank = (channel: any) => {
          if (channel.supports_topics) return 3;
          if (channel.type === 'supergroup') return 2;
          if (channel.type === 'group') return 1;
          return 0;
        };
        const rankDelta = rank(b) - rank(a);
        if (rankDelta !== 0) return rankDelta;

        const timeDelta = (Date.parse(b.last_seen_at || '') || 0) - (Date.parse(a.last_seen_at || '') || 0);
        if (timeDelta !== 0) return timeDelta;
      }

      return String(a.name || a.id).localeCompare(String(b.name || b.id));
    });
  }, [channels, configs, platform]);

  const formatTelegramLastSeen = (value?: string) => {
    if (!value) return '';
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return '';
    return parsed.toLocaleString();
  };

  const navigate = useNavigate();

  // WeChat: no channels, redirect to user settings
  if (platform === 'wechat') {
    // In wizard mode, skip channel step entirely
    if (!isPage) {
      return (
        <div className="flex w-full justify-center">
          <WizardCard className="gap-6">
            <div className="space-y-2">
              <EyebrowBadge tone="mint">{t('channelList.eyebrow')}</EyebrowBadge>
              <h2 className="text-[28px] font-bold leading-tight tracking-[-0.4px] text-foreground">
                {t('channelList.title')}
              </h2>
              <p className="text-[14px] leading-[1.55] text-muted">{t('wechat.noChannels')}</p>
            </div>
            <div className="flex flex-col items-center gap-3 rounded-xl border border-cyan/30 bg-cyan/[0.06] px-6 py-10 text-center">
              <div className="flex size-14 items-center justify-center rounded-full border border-cyan/30 bg-cyan/[0.08] text-cyan-ink">
                <MessageSquare size={26} />
              </div>
              <p className="text-[12px] text-muted">{t('wechat.noChannels')}</p>
            </div>
            <div className="flex items-center justify-between gap-3 border-t border-border pt-4">
              <Button
                type="button"
                variant="secondary"
                size="default"
                onClick={onBack}
                className="font-semibold"
              >
                <ArrowLeft size={14} strokeWidth={2.25} />
                {t('common.back')}
              </Button>
              <Button
                type="button"
                variant="brand"
                size="default"
                onClick={() => onNext && onNext({})}
                className="flex-1 sm:flex-none"
              >
                {t('common.continue')}
                <ArrowRight size={14} strokeWidth={2.25} />
              </Button>
            </div>
          </WizardCard>
        </div>
      );
    }

    // In page mode, show notice and link to user settings
    return (
      <div className="max-w-5xl mx-auto flex flex-col h-full">
        <div className="flex justify-between items-center mb-6">
          <div>
            <h2 className="text-3xl font-display font-bold">{t('channelList.title')}</h2>
            <p className="text-muted">{t('wechat.noChannels')}</p>
          </div>
        </div>
        <div className="rounded-2xl border border-edge bg-surface-2/40 p-8 text-center shadow-elevation-0">
          <div className="w-16 h-16 bg-accent/10 text-accent-ink rounded-full flex items-center justify-center border border-accent/20 mx-auto mb-4">
            <MessageSquare size={32} />
          </div>
          <p className="text-muted mb-6">{t('wechat.noChannels')}</p>
          <Button
            type="button"
            variant="brand"
            size="default"
            onClick={() =>
              navigate(
                botFilter
                  ? `/settings/platforms/users?bot=${encodeURIComponent(botFilter)}`
                  : '/settings/platforms/users',
                { state: location.state },
              )
            }
          >
            <Users size={18} />
            {t('wechat.manageUserSettings')}
          </Button>
        </div>
      </div>
    );
  }

  // Toggle a platform-level group default (require_mention / require_bind).
  // The default seeds newly-enabled groups (copy-on-enable). A per-group value
  // always overrides it.
  //
  // require_mention still inherits at runtime for groups whose value is unset
  // (null), so before flipping that default we snapshot already-enabled null
  // groups with the OLD default — the change then only affects groups enabled
  // from now on, never existing ones. require_bind is seed-only (null = "anyone"
  // at runtime), so flipping it never affects existing groups and needs no
  // snapshot.
  const savePlatformFlag = async (
    key: string,
    field: 'require_mention' | 'require_bind',
  ) => {
    const currentConfig = configRef.current;
    const current = !!(currentConfig as any)[key]?.[field];

    if (field === 'require_mention') {
      // Fetch the target platform's authoritative settings before snapshotting.
      // In-memory maps (configs / allConfigsByPlatform[key]) can be stale or
      // empty right after a tab switch, and saving those back would clobber the
      // target platform's channel settings.
      let platformConfigs: Record<string, ChannelConfig>;
      try {
        const settings = await api.getSettings(key);
        platformConfigs = (settings.channels || {}) as Record<string, ChannelConfig>;
      } catch {
        showToast(t('channelList.settingsSaveFailed'), 'error');
        return;
      }
      const inheriting = Object.keys(platformConfigs).filter((cid) => {
        const cfg = platformConfigs[cid];
        return cfg?.enabled === true && (cfg.require_mention === null || cfg.require_mention === undefined);
      });
      if (inheriting.length) {
        const nextPlatformConfigs = { ...platformConfigs };
        try {
          const results = await Promise.all(inheriting.map((cid) => api.patchScopeSettings({
            platform: key,
            scope: 'channel',
            id: cid,
            changes: { require_mention: current },
          })));
          inheriting.forEach((cid, index) => {
            nextPlatformConfigs[cid] = (results[index].settings as ChannelConfig) || nextPlatformConfigs[cid];
          });
        } catch {
          showToast(t('channelList.settingsSaveFailed'), 'error');
          await reloadChannelConfigs(key);
          return;
        }
        setAllConfigsByPlatform((prev) => ({ ...prev, [key]: nextPlatformConfigs }));
        if (currentPlatformRef.current === key) setConfigs(nextPlatformConfigs);
      }
    }

    const updated = {
      ...currentConfig,
      [key]: { ...(currentConfig as any)[key], [field]: !current },
    };
    const version = applyConfig(updated);
    const saved = await savePlatformFlagPatch(key, field, !current);
    if (saved) {
      showToast(t('common.saved'), 'success');
    } else {
      if (configVersionRef.current === version) applyConfig(currentConfig);
      showToast(t('channelList.settingsSaveFailed'), 'error');
    }
  };

  // ====================================================================
  // PAGE MODE (ui/design: settings/groups/default)
  // - Header with title + 240px search + Rescan
  // - Tabs row (All channels + per-platform with PlatformIcon + counts)
  // - Per-tab notes (Discord guild picker, Telegram discovery info)
  // - List header (count summary + Show inactive toggle)
  // - Collapsible channel rows with platform-colored icon box + status badge
  // ====================================================================
  if (isPage) {
    const tabPlatforms = getEnabledPlatforms(config).filter((p) => platformSupportsChannels(config, p));

    const buildRowsForPlatform = (p: string, mode: 'all' | 'tab' = 'all'): AggregatedRow[] => {
      const channelList = resolvePlatformRows(p, mode);
      const configsMap = configsForPlatform(p);
      return channelList.map((c: any) => ({
        platform: p,
        channel: c,
        config: configsMap[c.id] || defaultConfig(),
      }));
    };

    const allPlatformRows: AggregatedRow[] = tabPlatforms.flatMap((p) => buildRowsForPlatform(p, 'all'));
    const rawRows: AggregatedRow[] = pageTab === 'all'
      ? allPlatformRows
      : buildRowsForPlatform(pageTab, 'tab');

    const filteredBot = botFilter ? botForHandle(botFilter) : undefined;
    const botFilterName = filteredBot ? botDisplayName(filteredBot) : botFilter ? `@${botFilter}` : '';
    const otherDirectCount = filteredBot?.rooms?.direct ?? 0;
    const clearBotFilter = () => {
      const next = new URLSearchParams(searchParams);
      next.delete('bot');
      setSearchParams(next, { replace: true });
    };

    const activePinnedKeys = botFilter && pinnedBotFilterRows.bot === botFilter
      ? pinnedBotFilterRows.keys
      : null;

    const rowHasMatchingTopic = (r: AggregatedRow, includeInactive: boolean): boolean => {
      if (!botFilter || r.platform !== 'telegram') return false;
      return Object.values(threadConfigs[r.channel.id] || {}).some(
        (tc) =>
          !tc?.routing?.agent_name &&
          tc?.routing?.bot_handle === botFilter &&
          (includeInactive || tc?.enabled === true),
      );
    };

    const rowMatchesBotFilter = (r: AggregatedRow): boolean => {
      if (!botFilter) return true;
      const rowKey = scopeRowKey(r.platform, r.channel.id);
      if (activePinnedKeys?.has(rowKey) || expandedChannelId === rowKey) return true;
      if (!r.config.routing?.agent_name && r.config.routing?.bot_handle === botFilter) return true;
      return rowHasMatchingTopic(r, showInactive);
    };

    const rowIsActiveForDisplay = (r: AggregatedRow): boolean =>
      r.config.enabled === true || rowHasMatchingTopic(r, false);

    const lowerQuery = searchQuery.trim().toLowerCase();
    const visibleRows = rawRows
      .filter((r) => {
        const rowKey = scopeRowKey(r.platform, r.channel.id);
        const isPinnedOrExpanded = Boolean(activePinnedKeys?.has(rowKey) || expandedChannelId === rowKey);
        const enabled = rowIsActiveForDisplay(r);
        const isUnavailable = r.channel.visibility_status === 'not_returned';
        // "Show inactive" hides unconfigured rows, but never the unavailable
        // rows the user explicitly opted to review via "Show unavailable", nor
        // rows pinned/expanded under an active `?bot=` filter.
        if (!showInactive && !enabled && !isUnavailable && !(botFilter && isPinnedOrExpanded)) return false;
        if (!rowMatchesBotFilter(r)) return false;
        if (!lowerQuery) return true;
        const name = String(r.channel.name || r.channel.id || '').toLowerCase();
        const id = String(r.channel.id || '').toLowerCase();
        return name.includes(lowerQuery) || id.includes(lowerQuery);
      })
      .sort((a, b) => {
        const aOn = rowIsActiveForDisplay(a);
        const bOn = rowIsActiveForDisplay(b);
        if (aOn !== bOn) return aOn ? -1 : 1;
        return String(a.channel.name || a.channel.id).localeCompare(String(b.channel.name || b.channel.id));
      });

    const handleRescan = () => {
      if (botFilter) {
        setPinnedBotFilterRows({ bot: botFilter, keys: new Set() });
      }
      if (configFailed) {
        void reloadCurrentView(true);
        return;
      }
      if (pageTab === 'all') {
        void loadAllPlatformsData(true);
      } else {
        void loadChannels(false, true);
      }
    };

    const isRescanLoading = pageTab === 'all' ? allLoading : (loading || loadingAll);

    const displayedPlatformCounts: Record<string, { total: number; active: number }> = botFilter
      ? Object.fromEntries(
          tabPlatforms.map((p) => {
            const matched = buildRowsForPlatform(p, pageTab === p ? 'tab' : 'all').filter(rowMatchesBotFilter);
            return [
              p,
              {
                total: matched.length,
                active: matched.filter(rowIsActiveForDisplay).length,
              },
            ];
          }),
        )
      : platformChannelCounts;

    const displayedAllTabCounts = botFilter
      ? Object.values(displayedPlatformCounts).reduce(
          (acc, c) => ({ total: acc.total + c.total, active: acc.active + c.active }),
          { total: 0, active: 0 },
        )
      : allTabCounts;

    const summary = pageTab === 'all'
      ? { active: displayedAllTabCounts.active, total: displayedAllTabCounts.total }
      : displayedPlatformCounts[pageTab] || { active: 0, total: 0 };

    const readableBoundGroups = botFilter
      ? allPlatformRows.reduce((sum, r) => {
          let n = 0;
          if (r.config.enabled === true && !r.config.routing?.agent_name && r.config.routing?.bot_handle === botFilter) {
            n += 1;
          }
          if (r.platform === 'telegram') {
            for (const tc of Object.values(threadConfigs[r.channel.id] || {})) {
              if (tc?.enabled === true && !tc?.routing?.agent_name && tc?.routing?.bot_handle === botFilter) {
                n += 1;
              }
            }
          }
          return sum + n;
        }, 0)
      : 0;
    const anyRowSaving = Object.values(savingRows).some((count) => count > 0);
    const activeTabScope = pageTab === 'all' ? undefined : scopeStateForPlatform(pageTab);
    const platformCountKnown = (p: string) =>
      jointRowsForPlatform(p) !== null || scopeStateForPlatform(p)?.loaded === true;
    const allTabCountKnown =
      allPlatformsLoaded && (tabPlatforms.length === 0 || tabPlatforms.some(platformCountKnown));
    const activeTabLoaded =
      pageTab === 'all'
        ? allTabCountKnown
        : platformCountKnown(pageTab);
    const activeTabLoadFailed = configFailed || (
      pageTab === 'all'
        ? (allPlatformsLoadFailed || (singlePlatformLoadFailed && jointRowsForPlatform(platform) === null))
        : (activeTabScope?.failed === true || (!activeTabScope?.loaded && allPlatformsLoadFailed && jointRowsForPlatform(pageTab) === null))
    );
    const pageReadsPending =
      !configLoaded ||
      isRescanLoading ||
      (pageTab === 'all' && !allPlatformsLoaded && !allPlatformsLoadFailed);
    const rosterFreshForFilter = rosterReadOrder > Math.max(lastPageLoadOrder, lastBindingSaveOrder);
    const countedBoundGroups = filteredBot?.rooms?.groups ?? 0;
    const unreadableGroupsCount =
      botFilter && !pageReadsPending && !anyRowSaving && rosterFreshForFilter && countedBoundGroups > readableBoundGroups
        ? countedBoundGroups - readableBoundGroups
        : 0;

    return (
      <>
        <div className="flex h-full flex-col gap-5">
          {/* Page header */}
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="flex flex-col gap-1.5">
              <h1 className="text-[28px] font-bold leading-tight tracking-[-0.4px] text-foreground">
                {t('channelList.title')}
              </h1>
              <p className="text-[14px] leading-[1.55] text-muted">{t('channelList.subtitle')}</p>
            </div>
            <div className="flex items-center gap-2">
              <SearchBox
                value={searchQuery}
                onValueChange={setSearchQuery}
                placeholder={t('channelList.filterPlaceholder')}
                className="w-full shrink sm:w-[240px]"
              />
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={handleRescan}
                disabled={isRescanLoading}
              >
                <RefreshCw size={14} className={isRescanLoading ? 'animate-spin' : ''} />
                {t('channelList.rescan')}
              </Button>
              {pageTab !== 'all' && refreshStatusText && (
                <span className="text-xs text-muted">{refreshStatusText}</span>
              )}
            </div>
          </div>

          {/* Partner filter bar when opened from a partner's settings (?bot=<handle>) */}
          {botFilter && (
            <div
              data-bot-filter={botFilter}
              className="flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5 text-xs shadow-elevation-0"
            >
              <span className="font-medium text-foreground">
                {t('channelList.filteredByBot', { name: botFilterName })}
              </span>
              {otherDirectCount > 0 && (
                <ContactsActionLink
                  href={`/settings/platforms/users?bot=${encodeURIComponent(botFilter)}`}
                  onNavigate={(href) => navigate(href, { state: location.state })}
                  className="font-medium text-mint-ink hover:underline"
                >
                  {t('channelList.moreDirectChats', { count: otherDirectCount })}
                </ContactsActionLink>
              )}
              <div className="flex-1" />
              <Button type="button" variant="ghost" size="xs" onClick={clearBotFilter}>
                {t('channelList.clearBotFilter')}
              </Button>
              {unreadableGroupsCount > 0 && (
                <p data-bot-filter-unreadable="" className="w-full text-[11px] text-muted">
                  {t('channelList.unreadableRooms', { count: unreadableGroupsCount })}
                </p>
              )}
            </div>
          )}

          {/* Platform Tabs */}
          <div className="flex items-end gap-1 overflow-x-auto border-b border-border">
            <button
              type="button"
              onClick={() => setPageTab('all')}
              className={clsx(
                '-mb-px flex shrink-0 items-center gap-2 border-b-2 px-3 pb-2.5 pt-2 text-[13px] font-medium transition-colors',
                pageTab === 'all'
                  ? 'border-mint text-foreground'
                  : 'border-transparent text-muted hover:text-foreground'
              )}
            >
              <Globe size={16} className={pageTab === 'all' ? 'text-mint-ink' : 'text-muted'} />
              <span>{t('channelList.allChannelsTab')}</span>
              {allTabCountKnown && (
                <span
                  className={clsx(
                    'rounded-full px-1.5 py-0.5 font-mono text-[10px]',
                    pageTab === 'all' ? 'bg-mint-soft text-mint-ink' : 'bg-foreground/[0.06] text-muted'
                  )}
                >
                  {displayedAllTabCounts.active}
                </span>
              )}
            </button>
            {tabPlatforms.map((p) => {
              const counts = displayedPlatformCounts[p] || { active: 0, total: 0 };
              const active = pageTab === p;
              const showPill = platformCountKnown(p);
              return (
                <button
                  key={p}
                  type="button"
                  onClick={() => setPageTab(p)}
                  className={clsx(
                    '-mb-px flex shrink-0 items-center gap-2 border-b-2 px-3 pb-2.5 pt-2 text-[13px] font-medium transition-colors',
                    active
                      ? 'border-mint text-foreground'
                      : 'border-transparent text-muted hover:text-foreground'
                  )}
                >
                  <PlatformIcon platform={p} size={16} />
                  <span>{platformText(t, p, 'title')}</span>
                  {showPill && (
                    <span
                      className={clsx(
                        'rounded-full px-1.5 py-0.5 font-mono text-[10px]',
                        active ? 'bg-mint-soft text-mint-ink' : 'bg-foreground/[0.06] text-muted'
                      )}
                    >
                      {counts.active}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          {/* Group defaults for the selected platform — compact switch row.
              These seed newly-enabled groups (copy-on-enable); a per-group value
              overrides. Hidden on "All channels" since defaults are per-platform. */}
          {pageTab !== 'all' && (
            <div className="flex flex-wrap items-center gap-x-6 gap-y-2 rounded-xl border border-edge bg-surface-2/40 px-4 py-2.5 shadow-elevation-0">
              <span
                className="text-[11px] font-medium uppercase tracking-[0.14em] text-muted"
                title={t('channelList.groupDefaultsHint') as string}
              >
                {t('channelList.groupDefaultsTitle')}
              </span>
              <label className="inline-flex items-center gap-2 text-[13px] text-foreground">
                <span>{t('channelList.requireMention')}</span>
                <ToggleSwitch
                  enabled={!!(config as any)[pageTab]?.require_mention}
                  onClick={() => savePlatformFlag(pageTab, 'require_mention')}
                />
              </label>
              {pageTab !== 'wechat' && (
                <label className="inline-flex items-center gap-2 text-[13px] text-foreground">
                  <span>{t('channelList.requireBind')}</span>
                  <ToggleSwitch
                    disabled={!canManageAccessMembers}
                    enabled={!!(config as any)[pageTab]?.require_bind}
                    onClick={() => savePlatformFlag(pageTab, 'require_bind')}
                  />
                </label>
              )}
            </div>
          )}

          {/* Discord guild picker — only on Discord tab */}
          {pageTab === 'discord' && (
            <div className="rounded-xl border border-edge bg-surface-2/40 p-3 text-sm shadow-elevation-0">
              <div className="grid gap-3 md:grid-cols-[minmax(220px,280px)_1fr]">
                <div className="space-y-1">
                  <label className="font-medium text-foreground">{t('channelList.guildBrowse')}</label>
                  <CompactSelect
                    value={selectedGuild}
                    onChange={(e) => updateSelectedGuild(e.target.value)}
                    className="w-full"
                  >
                    <option value="">{t('channelList.guildPlaceholder')}</option>
                    {knownDiscordGuilds.map((g) => (
                      <option key={g.id} value={g.id}>{g.name}</option>
                    ))}
                  </CompactSelect>
                </div>
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-medium text-foreground">{t('channelList.guildAccess')}</span>
                    <span className="text-xs text-muted">
                      {t('channelList.guildAccessCount', { count: selectedGuildIds.length })}
                    </span>
                  </div>
                  {knownDiscordGuilds.length > 0 && (
                    <div className="flex flex-wrap gap-2">
                      {knownDiscordGuilds.map((g) => (
                        <label
                          key={g.id}
                          className={clsx(
                            'inline-flex items-center gap-2 rounded-lg border px-2 py-1 text-xs transition-colors',
                            selectedGuildIds.includes(g.id)
                              ? 'border-mint/40 bg-mint-soft text-foreground'
                              : 'border-edge text-muted hover:text-foreground bg-field hover:bg-field-hover'
                          )}
                        >
                          <input
                            type="checkbox"
                            disabled={!canManageAccessMembers}
                          checked={selectedGuildIds.includes(g.id)}
                            onChange={(e) => toggleAllowedGuild(g.id, e.target.checked)}
                            className="h-3.5 w-3.5 accent-accent"
                          />
                          <span>{g.name}</span>
                        </label>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* Telegram discovery info — only on Telegram tab */}
          {pageTab === 'telegram' && (
            <div className="rounded-xl border border-cyan/30 bg-cyan-soft/20 p-3">
              <div className="text-sm font-medium text-foreground">{t('channelList.telegramDiscoveryTitle')}</div>
              <div className="mt-1 text-sm text-muted">{t('channelList.telegramDiscoveryInfo')}</div>
              <div className="mt-2 text-xs text-muted">
                {t('channelList.telegramDiscoveryStats', {
                  visible: telegramSummary?.visible_count || 0,
                  forum: telegramSummary?.forum_count || 0,
                  hidden: telegramSummary?.hidden_private_count || 0,
                })}
              </div>
            </div>
          )}

          {/* Browse all + Can't find hint — per-platform tabs only */}
          {pageTab !== 'all' && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 px-0.5">
              {!['telegram'].includes(pageTab) && (
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  onClick={() => loadChannels(true, true)}
                  disabled={loadingAll}
                  className="hover:border-cyan/40"
                >
                  <Globe size={13} className={loadingAll ? 'animate-spin' : ''} />
                  {loadingAll ? t('common.loading') : t('channelList.browseAll')}
                </Button>
              )}
              {browseAll && pageTab === platform && (
                <span className="text-[11px] text-muted">{t('channelList.showingAll')}</span>
              )}
              <InfoHint
                hover
                collisionPadding={8}
                label={t('channelList.cantFindChannel')}
                className="rounded focus-visible:ring-2 focus-visible:ring-ring"
                contentClassName="whitespace-pre-line"
                trigger={(
                  <span className="flex cursor-help items-center gap-1 text-[12px] text-muted">
                    <HelpCircle size={13} />
                    {t('channelList.cantFindChannel')}
                  </span>
                )}
                content={t(inviteHintKey(pageTab))}
              />
            </div>
          )}

          {/* List header */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="text-[13px] text-muted">
              {!pageReadsPending && (activeTabLoaded || visibleRows.length > 0) && (
                pageTab === 'all'
                  ? t('channelList.headerSummary', { active: summary.active, discovered: summary.total })
                  : t('channelList.headerSummaryPlatform', {
                      platform: platformText(t, pageTab, 'title'),
                      active: summary.active,
                      discovered: summary.total,
                    })
              )}
            </div>
            <div className="flex items-center gap-4">
              <label className="inline-flex cursor-pointer items-center gap-2">
                <span className="text-[12px] text-muted">{t('channelList.showUnavailable')}</span>
                <ToggleSwitch
                  enabled={showUnavailable}
                  onClick={() => setShowUnavailable(!showUnavailable)}
                />
              </label>
              <label className="inline-flex cursor-pointer items-center gap-2">
                <span className="text-[12px] text-muted">{t('channelList.showInactive')}</span>
                <ToggleSwitch
                  enabled={showInactive}
                  onClick={() => setShowInactive(!showInactive)}
                />
              </label>
            </div>
          </div>

          {activeTabLoadFailed && visibleRows.length > 0 && !botFilter && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
            >
              <span>{t('waits.loadError')}</span>
              <Button type="button" variant="outline" size="xs" onClick={() => void reloadCurrentView()} disabled={isRescanLoading}>
                {t('common.retry')}
              </Button>
            </div>
          )}

          {/* Channel rows */}
          <div className="flex-1 space-y-3 overflow-y-auto p-px">
            {visibleRows.length === 0 && (
              pageReadsPending ? (
                <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
                  {t('common.loading')}
                </div>
              ) : activeTabLoadFailed && !botFilter ? (
                <div
                  role="alert"
                  className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted"
                >
                  <span>{t('waits.loadErrorInitial')}</span>
                  <Button type="button" variant="outline" size="xs" onClick={() => void reloadCurrentView()}>
                    {t('common.retry')}
                  </Button>
                </div>
              ) : searchQuery ? (
                <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
                  {t('channelList.noChannelsForSearch')}
                </div>
              ) : botFilter ? (
                unreadableGroupsCount > 0 ? null : (
                  <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
                    {activeTabLoadFailed || (countedBoundGroups > 0 && !rosterFreshForFilter)
                      ? t('bots.settings.readFailed')
                      : t('channelList.noChannelsForBot', { name: botFilterName })}
                  </div>
                )
              ) : (
                <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
                  {pageTab === 'discord' && !selectedGuild
                    ? t('channelList.discordNeedsGuild')
                    : t('channelList.noChannelsLoaded')}
                </div>
              )
            )}
            {visibleRows.map((row) => {
              const channel = row.channel;
              const channelPlatform = row.platform;
              const rawConfig = row.config;
              const def = defaultConfig();
              const channelEnabled = rawConfig.enabled === true;
              const isUnavailable = channel.visibility_status === 'not_returned';
              const channelConfig = {
                ...def,
                ...rawConfig,
                enabled: channelEnabled,
                show_message_types: rawConfig.show_message_types || def.show_message_types,
                custom_cwd: rawConfig.custom_cwd ?? def.custom_cwd,
                routing: { ...def.routing, ...(rawConfig.routing || {}) },
                require_mention: rawConfig.require_mention !== undefined ? rawConfig.require_mention : def.require_mention,
                require_bind: rawConfig.require_bind !== undefined ? rawConfig.require_bind : def.require_bind,
              };
              const rowKey = scopeRowKey(channelPlatform, channel.id);
              const expanded = expandedChannelId === rowKey;
              const saving = (savingRows[rowKey] || 0) > 0;

              const updateRow = (patch: Partial<ChannelConfig>) => {
                void updateConfigForPlatform(channelPlatform, channel.id, patch);
              };

              // Enabling a group snapshots the current platform group defaults
              // into this group as explicit booleans (copy-on-enable), but only
              // for values not already explicitly set — preserving any prior
              // per-group override. Later changes to the platform default do not
              // retro-affect already-enabled groups.
              const toggleEnabled = () => {
                if (channelEnabled) {
                  updateRow({ enabled: false });
                  return;
                }
                const platformDefaults = (config as any)[channelPlatform] || {};
                const patch: Partial<ChannelConfig> = { enabled: true };
                if (rawConfig.require_mention === null || rawConfig.require_mention === undefined) {
                  patch.require_mention = !!platformDefaults.require_mention;
                }
                if (canManageAccessMembers && (rawConfig.require_bind === null || rawConfig.require_bind === undefined)) {
                  patch.require_bind = !!platformDefaults.require_bind;
                }
                updateRow(patch);
              };

              const botHandle = channelConfig.routing.bot_handle ?? null;
              const agentSummary = botHandle
                ? ''
                : scopeRouteSummary(channelConfig.routing, agentByName, defaultAgentName, t, knownEffortMenusByBackend);

              return (
                <div
                  key={rowKey}
                  className={clsx(
                    'rounded-xl border transition-colors',
                    expanded
                      ? 'border-mint/30 bg-surface-2/70'
                      : 'border-edge bg-surface shadow-elevation-0'
                  )}
                >
                  {/* Top row */}
                  <div
                    role="button"
                    tabIndex={0}
                    onClick={() => setExpandedChannelId(expanded ? null : rowKey)}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === ' ' || e.key === 'Enter') {
                        e.preventDefault();
                        setExpandedChannelId(expanded ? null : rowKey);
                      }
                    }}
                    className="flex w-full cursor-pointer items-center gap-3.5 px-5 py-3.5 text-left"
                  >
                    {/* Toggle */}
                    <span onClick={(e) => e.stopPropagation()}>
                      <ToggleSwitch
                        enabled={channelEnabled}
                        onClick={toggleEnabled}
                      />
                    </span>

                    {/* Platform-tinted icon box */}
                    <span
                      className="flex size-[34px] shrink-0 items-center justify-center rounded-md border"
                      style={platformBoxStyle(channelPlatform)}
                    >
                      <PlatformIcon platform={channelPlatform} size={18} />
                    </span>

                    {/* Name + meta */}
                    <span className="min-w-0 flex-1">
                      <span className="block truncate font-mono text-[13px] font-semibold text-foreground">
                        {channel.name || channel.id}
                      </span>
                      <span className="flex items-center gap-1 truncate text-[11px] text-muted">
                        {channelEnabled ? (
                          botHandle ? (
                            <>
                              <BotRouteMeta handle={botHandle} available={channelConfig.bot_available} />
                              <span className="truncate">{t('channelList.botRouteMetaSuffix', { id: channel.id })}</span>
                            </>
                          ) : (
                            `${agentSummary} · ID: ${channel.id}`
                          )
                        ) : (
                          `ID: ${channel.id}`
                        )}
                      </span>
                    </span>

                    {/* Status badge */}
                    {isUnavailable ? (
                      <span
                        className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[11px] font-medium text-amber-500"
                        title={channel.metadata?.last_missing_at ? t('channelList.unavailableSince', { at: channel.metadata.last_missing_at }) : undefined}
                      >
                        <span className="size-1.5 rounded-full bg-amber-500" />
                        {t('channelList.unavailableBadge')}
                      </span>
                    ) : (
                      <span
                        className={clsx(
                          'inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium',
                          channelEnabled
                            ? 'border-mint/40 bg-mint-soft text-mint-ink'
                            : 'border-edge text-muted bg-field'
                        )}
                      >
                        <span
                          className={clsx(
                            'size-1.5 rounded-full',
                            channelEnabled ? 'bg-mint shadow-glow-dot-mint' : 'bg-muted'
                          )}
                        />
                        {channelEnabled ? t('common.enabled') : t('common.disabled')}
                      </span>
                    )}

                    {/* Remove (only for channels no longer on the platform) */}
                    {isUnavailable && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleRemoveChannel(channelPlatform, channel.id, channel.name);
                        }}
                        disabled={removingChannelId === channel.id}
                        className="inline-flex items-center gap-1 rounded-full border border-edge px-2 py-0.5 text-[11px] font-medium text-muted hover:border-red-500/50 hover:text-red-500 disabled:opacity-50 bg-field"
                        title={t('channelList.removeChannel')}
                      >
                        <Trash2 size={12} />
                        {t('channelList.removeChannel')}
                      </button>
                    )}

                    {saving && (
                      <Loader2 size={14} className="shrink-0 animate-spin text-muted" aria-label={t('common.saving')} />
                    )}

                    {/* Chevron */}
                    {expanded ? (
                      <ChevronUp size={18} className="shrink-0 text-muted" />
                    ) : (
                      <ChevronDown size={18} className="shrink-0 text-muted" />
                    )}
                  </div>

                  {/* Expanded body — RoutingConfigPanel, shared with /users */}
                  {expanded && (
                    <>
                      <RoutingConfigPanel
                        value={channelConfig}
                        onChange={(patch) => updateRow(patch)}
                        onBrowseDirectory={() => setBrowsingCwdFor(rowKey)}
                        globalConfig={config}
                        vibeAgents={vibeAgents}
                        defaultAgentName={defaultAgentName}
                        availableMessageTypes={availableMessageTypes(channelPlatform)}
                        showRequireMention={true}
                        scopeKind="group"
                        bindTurnedOn={Boolean(bindTurnedOnRows[rowKey])}
                        inheritsFromKey={channelPlatform}
                        saving={saving}
                        routeNotice={newSessionRows[rowKey] ? t('channelList.newSessionHint') : null}
                      />
                      {channelPlatform === 'telegram' && channel.supports_topics && (
                        <TelegramTopicList<ChannelConfig>
                          topics={channel.topics || []}
                          configs={threadConfigs[channel.id] || {}}
                          expandedTopicId={
                            expandedTopicKey?.startsWith(`${channel.id}::`)
                              ? expandedTopicKey.slice(channel.id.length + 2)
                              : null
                          }
                          onToggleExpanded={(topicId) => {
                            const key = `${channel.id}::${topicId}`;
                            setExpandedTopicKey((current) => current === key ? null : key);
                          }}
                          onCustomize={(topicId) => {
                            const snapshot: ChannelConfig = {
                              ...channelConfig,
                              show_message_types: [...channelConfig.show_message_types],
                              routing: { ...channelConfig.routing },
                            };
                            void saveTelegramTopicConfig(channel.id, topicId, {}, snapshot);
                            setExpandedTopicKey(`${channel.id}::${topicId}`);
                          }}
                          onReset={(topicId) => void resetTelegramTopicConfig(channel.id, topicId)}
                          onSetEnabled={(topicId, enabled) => {
                            const topicConfig = threadConfigs[channel.id]?.[topicId];
                            if (topicConfig) void saveTelegramTopicConfig(channel.id, topicId, { enabled });
                          }}
                          renderEditor={(topicId, topicConfig) => {
                            const topicRowKey = scopeRowKey('telegram', channel.id, topicId);
                            return (
                              <RoutingConfigPanel
                                value={topicConfig}
                                onChange={(patch) => void saveTelegramTopicConfig(channel.id, topicId, patch)}
                                onBrowseDirectory={() => setBrowsingCwdFor(topicRowKey)}
                                saving={(savingRows[topicRowKey] || 0) > 0}
                                routeNotice={
                                  newSessionRows[topicRowKey]
                                    ? t('channelList.newSessionHint')
                                    : null
                                }
                                globalConfig={config}
                                vibeAgents={vibeAgents}
                                defaultAgentName={defaultAgentName}
                                availableMessageTypes={availableMessageTypes('telegram')}
                                showRequireMention={true}
                                scopeKind="topic"
                                bindTurnedOn={Boolean(bindTurnedOnRows[topicRowKey])}
                                inheritsFromKey="telegram"
                                containerClass="border-t border-cyan/20 bg-background/35 px-5 py-2"
                              />
                            );
                          }}
                        />
                      )}
                    </>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        {/* Directory browser modal — page mode keys by `${platform}::${channelId}` */}
        {browsingCwdFor && (() => {
          const [browsePlatform, browseChannelId, browseTopicId] = browsingCwdFor.split('::');
          if (!browsePlatform || !browseChannelId) return null;
          const platformConfigs = browsePlatform === platform ? configs : (allConfigsByPlatform[browsePlatform] || {});
          const selectedConfig = browseTopicId
            ? threadConfigs[browseChannelId]?.[browseTopicId]
            : platformConfigs[browseChannelId];
          return (
            <FolderBrowser
              initialPath={selectedConfig?.custom_cwd || config.runtime?.default_cwd || '~/work'}
              onSelect={selectBrowsedDirectory}
              onClose={() => setBrowsingCwdFor(null)}
            />
          );
        })()}
      </>
    );
  }

  const Wrapper: React.FC<{ children: React.ReactNode }> = ({ children }) =>
    isPage ? (
      <div className="flex h-full flex-col mx-auto max-w-6xl">{children}</div>
    ) : (
      <div className="flex w-full justify-center">
        <WizardCard className="gap-6">{children}</WizardCard>
      </div>
    );

  return (
    <>
    <Wrapper>
      <div className={clsx('space-y-4', !isPage && 'space-y-2')}>
        <div>
          {!isPage && <EyebrowBadge tone="mint">{t('channelList.eyebrow')}</EyebrowBadge>}
          <h2
            className={clsx(
              'font-bold tracking-[-0.4px] text-foreground',
              isPage ? 'text-3xl font-semibold tracking-tight' : 'mt-2 text-[28px] leading-tight'
            )}
          >
            {t('channelList.title')}
          </h2>
          <p className={clsx('text-muted', isPage ? '' : 'mt-2 max-w-[560px] text-[14px] leading-[1.55]')}>
            {t('channelList.subtitle')}
          </p>
        </div>

        {isPage && (
          <div className="flex flex-wrap items-center gap-3 rounded-2xl border border-edge bg-surface-2/40 px-4 py-3 text-sm text-muted shadow-elevation-0">
            <span className="rounded-full border border-mint/40 bg-mint-soft px-2.5 py-1 text-xs font-medium text-mint-ink">
              {t('channelList.enabledCount', { count: selectedCount })}
            </span>
            <span>{t('dashboard.metricGroupsHint', { count: channels.length })}</span>
            <span className="hidden h-1 w-1 rounded-full bg-border md:inline-block" />
            <span className="font-mono text-xs uppercase tracking-[0.18em]">{platformText(t, platform, 'title')}</span>
          </div>
        )}
      </div>

      {((isPage && channelPlatforms.length > 1) || isWizardMultiPlatform) && (
        <div className="flex flex-wrap gap-2">
          {(isWizardMultiPlatform ? wizardPlatforms! : channelPlatforms).map((candidate) => (
            <button
              key={candidate}
              type="button"
              onClick={() => isWizardMultiPlatform ? switchWizardPlatform(candidate) : setPagePlatform(candidate)}
              className={clsx(
                'rounded-full border px-3 py-1.5 text-[12px] font-medium transition-colors',
                platform === candidate
                  ? 'border-mint/50 bg-mint/[0.16] text-mint-ink'
                  : 'border-edge text-foreground bg-field'
              )}
            >
              {platformText(t, candidate, 'title')}
            </button>
          ))}
        </div>
      )}

      <div className="mb-4 space-y-3 rounded-2xl border border-edge bg-surface-2/40 p-4 shadow-elevation-0">
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => loadChannels(browseAll, true)}
              className="hover:border-cyan/40"
            >
              <RefreshCw size={14} className={loading ? 'animate-spin' : ''} /> {t('channelList.refreshList')}
            </Button>
            {!browseAll && !['telegram'].includes(platform) && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => loadChannels(true, true)}
                disabled={loadingAll}
                className="hover:border-cyan/40"
              >
                <Globe size={14} className={loadingAll ? 'animate-spin' : ''} />
                {loadingAll ? t('common.loading') : t('channelList.browseAll')}
              </Button>
            )}
            {browseAll && (
              <span className="text-xs text-muted">{t('channelList.showingAll')}</span>
            )}
            {refreshStatusText && (
              <span className="text-xs text-muted">{refreshStatusText}</span>
            )}
            <InfoHint
              hover
              collisionPadding={8}
              label={t('channelList.cantFindChannel')}
              className="rounded focus-visible:ring-2 focus-visible:ring-ring"
              contentClassName="whitespace-pre-line"
              trigger={(
                <span className="flex cursor-help items-center gap-1 text-sm text-muted">
                  <HelpCircle size={14} />
                  {t('channelList.cantFindChannel')}
                </span>
              )}
              content={t(inviteHintKey(platform))}
            />
            {singlePlatformLoaded && channels.length === 0 && !loading && !singlePlatformLoadFailed && (
              <span className="text-sm text-gold-ink">{t('channelList.noChannelsFound')}</span>
            )}
          </div>
          {singlePlatformLoaded && (
            <span className="text-sm text-muted font-mono">{t('channelList.enabledCount', { count: selectedCount })}</span>
          )}
        </div>
        {platform === 'discord' && (
          <div className="rounded-xl border border-edge bg-surface-3/60 p-3 text-sm shadow-elevation-0">
            <div className="grid gap-3 md:grid-cols-[minmax(220px,280px)_1fr]">
              <div className="space-y-1">
                <label className="font-medium text-foreground">{t('channelList.guildBrowse')}</label>
                <CompactSelect
                  value={selectedGuild}
                  onChange={(e) => updateSelectedGuild(e.target.value)}
                  className="w-full"
                >
                  <option value="">{t('channelList.guildPlaceholder')}</option>
                  {knownDiscordGuilds.map((g) => (
                    <option key={g.id} value={g.id}>{g.name}</option>
                  ))}
                </CompactSelect>
              </div>
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium text-foreground">{t('channelList.guildAccess')}</span>
                  <span className="text-xs text-muted">
                    {t('channelList.guildAccessCount', { count: selectedGuildIds.length })}
                  </span>
                </div>
                {knownDiscordGuilds.length > 0 && (
                  <div className="flex flex-wrap gap-2">
                    {knownDiscordGuilds.map((g) => (
                      <label
                        key={g.id}
                        className={clsx(
                           'inline-flex items-center gap-2 rounded-lg border px-2 py-1 text-xs transition-colors',
                           selectedGuildIds.includes(g.id)
                             ? 'border-mint/40 bg-mint-soft text-foreground'
                             : 'border-edge text-muted hover:text-foreground bg-field hover:bg-field-hover'
                         )}
                      >
                        <input
                          type="checkbox"
                          disabled={!canManageAccessMembers}
                          checked={selectedGuildIds.includes(g.id)}
                          onChange={(e) => toggleAllowedGuild(g.id, e.target.checked)}
                          className="h-3.5 w-3.5 accent-accent"
                        />
                        <span>{g.name}</span>
                      </label>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
        {isPage && (
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <span className="text-muted">
              {platform === 'discord' ? t('channelList.accessPolicyDiscord') : t('channelList.accessPolicy')}
            </span>
            <span className="text-xs text-muted">
              {platform === 'discord' ? t('channelList.accessPolicyHintDiscord') : t('channelList.accessPolicyHint')}
            </span>
          </div>
        )}
        {platform === 'telegram' && (
          <div className="rounded-xl border border-cyan/30 bg-cyan-soft/20 p-3">
            <div className="text-sm font-medium text-foreground">{t('channelList.telegramDiscoveryTitle')}</div>
            <div className="mt-1 text-sm text-muted">{t('channelList.telegramDiscoveryInfo')}</div>
            <div className="mt-2 text-xs text-muted">
              {t('channelList.telegramDiscoveryStats', {
                visible: telegramSummary?.visible_count || 0,
                forum: telegramSummary?.forum_count || 0,
                hidden: telegramSummary?.hidden_private_count || 0,
              })}
            </div>
          </div>
        )}
      </div>

      <div className="flex-1 overflow-y-auto rounded-2xl border border-edge bg-surface-2/40 p-3 shadow-elevation-0 space-y-3">
        {singlePlatformLoadFailed && channels.length > 0 && (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
          >
            <span>{t('waits.loadError')}</span>
            <Button type="button" variant="outline" size="xs" onClick={() => void loadChannels(browseAll, true)} disabled={loading}>
              {t('common.retry')}
            </Button>
          </div>
        )}
        {loading && channels.length === 0 && (
          <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
            {t('common.loading')}
          </div>
        )}
        {!loading && channels.length === 0 && singlePlatformLoadFailed && (
          <div
            role="alert"
            className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted"
          >
            <span>{t('waits.loadErrorInitial')}</span>
            <Button type="button" variant="outline" size="xs" onClick={() => void loadChannels(browseAll, true)}>
              {t('common.retry')}
            </Button>
          </div>
        )}
        {!loading && channels.length === 0 && !singlePlatformLoadFailed && !botToken && platform !== 'lark' && (
          <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-muted">
            {t('channelList.addTokenFirst')}
          </div>
        )}
        {!loading && singlePlatformLoaded && channels.length === 0 && !singlePlatformLoadFailed && platform === 'telegram' && !!botToken && (
          <div className="rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center">
            <div className="text-sm font-medium text-foreground">{t('channelList.telegramDiscoveryEmptyTitle')}</div>
            <div className="mt-2 text-sm text-muted">{t('channelList.telegramDiscoveryEmptyDesc')}</div>
          </div>
        )}
        {sortedChannels.map((channel) => {
          const rawConfig = configs[channel.id] || {};
          const def = defaultConfig();
          const channelConfig = {
            ...def,
            ...rawConfig,
            enabled: isChannelEnabled(channel.id),
            show_message_types: rawConfig.show_message_types || def.show_message_types,
            custom_cwd: rawConfig.custom_cwd ?? def.custom_cwd,
            routing: {
              ...def.routing,
              ...(rawConfig.routing || {}),
            },
            // Preserve require_mention from rawConfig (can be null, true, or false)
            require_mention: rawConfig.require_mention !== undefined ? rawConfig.require_mention : def.require_mention,
            require_bind: rawConfig.require_bind !== undefined ? rawConfig.require_bind : def.require_bind,
          };
          return (
            <div key={channel.id} className="rounded-xl border border-edge bg-surface-3/60 p-4 transition-colors hover:bg-surface-2/70 shadow-elevation-0">
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 flex-1 items-center gap-3">
                  <button
                    onClick={() => {
                      if (channelConfig.enabled) {
                        updateConfig(channel.id, { enabled: false });
                        return;
                      }
                      // Copy-on-enable: snapshot platform group defaults into
                      // unset per-group values (preserve any prior override).
                      const platformDefaults = (config as any)[platform] || {};
                      const patch: Partial<ChannelConfig> = { enabled: true };
                      if (rawConfig.require_mention === null || rawConfig.require_mention === undefined) {
                        patch.require_mention = !!platformDefaults.require_mention;
                      }
                      if (canManageAccessMembers && (rawConfig.require_bind === null || rawConfig.require_bind === undefined)) {
                        patch.require_bind = !!platformDefaults.require_bind;
                      }
                      updateConfig(channel.id, patch);
                    }}
                    className={clsx('shrink-0', channelConfig.enabled ? 'text-accent-ink' : 'text-muted')}
                  >
                    {channelConfig.enabled ? <CheckSquare size={20} /> : <Square size={20} />}
                  </button>
                  <div className="min-w-0">
                    <div className="flex items-center gap-1 font-medium text-foreground">
                      <Hash size={14} className="shrink-0 text-muted" /> <span className="truncate">{channel.name}</span>
                    </div>
                    <div className="truncate text-xs text-muted font-mono">ID: {channel.id}</div>
                    {platform === 'telegram' && (channel.username || channel.last_seen_at) && (
                      <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted">
                        {channel.username && <span>@{channel.username}</span>}
                        {channel.last_seen_at && (
                          <span>{t('channelList.telegramLastSeen', { time: formatTelegramLastSeen(channel.last_seen_at) })}</span>
                        )}
                      </div>
                    )}
                  </div>
                </div>
                <span
                  className={clsx(
                    'shrink-0 whitespace-nowrap text-xs px-2 py-0.5 rounded-full border',
                    platform === 'discord'
                      ? 'text-foreground border-edge bg-field'
                      : platform === 'telegram'
                        ? channel.supports_topics
                          ? 'bg-accent/10 text-accent-ink border-accent/20'
                          : channel.type === 'supergroup'
                            ? 'bg-mint/10 text-mint-ink border-mint/20'
                            : channel.is_private
                              ? 'bg-gold/10 text-gold-ink border-gold/20'
                              : 'text-foreground border-edge bg-field'
                      : channel.is_private
                        ? 'bg-gold/10 text-gold-ink border-gold/20'
                        : 'bg-mint/10 text-mint-ink border-mint/20'
                  )}
                >
                  {platform === 'discord'
                    ? (channel.type === 5 ? t('channelList.discordNews') : t('channelList.discordText'))
                    : platform === 'telegram'
                      ? channel.supports_topics
                        ? t('channelList.telegramForum')
                        : channel.type === 'supergroup'
                          ? t('channelList.telegramSupergroup')
                          : channel.type === 'group'
                            ? t('channelList.telegramGroup')
                            : channel.is_private
                              ? t('common.private')
                              : t('channelList.telegramChat')
                    : channel.is_private ? t('common.private') : t('common.public')}
                </span>
              </div>

              {channelConfig.enabled && (
                <RoutingConfigPanel
                  value={channelConfig}
                  onChange={(patch) => updateConfig(channel.id, patch)}
                  onBrowseDirectory={() => setBrowsingCwdFor(channel.id)}
                  globalConfig={config}
                  vibeAgents={vibeAgents}
                  defaultAgentName={defaultAgentName}
                  availableMessageTypes={availableMessageTypes(platform)}
                  showRequireMention={true}
                  inheritsFromKey={platform}
                  containerClass="mt-4 pl-8"
                />
              )}
            </div>
          );
        })}
        {singlePlatformLoaded && channels.length === 0 && !loading && !singlePlatformLoadFailed && (
          <div className="p-8 text-center text-muted">
            {t('channelList.noChannelsLoaded')}
          </div>
        )}
      </div>

      {!isPage && (
        <div className="flex items-center justify-between gap-3 border-t border-border pt-4">
          <Button
            type="button"
            variant="secondary"
            size="default"
            onClick={onBack}
            className="font-semibold"
          >
            <ArrowLeft size={14} strokeWidth={2.25} />
            {t('common.back')}
          </Button>
          <Button
            type="button"
            variant="brand"
            size="default"
            className="flex-1 sm:flex-none"
            onClick={() => {
              const discordGuildAllowlist = selectedGuildIds;
              if (isWizardMultiPlatform) {
                // Merge configs from all visited platforms
                const allConfigs = { ...wizardConfigsMap, [wizardActivePlatform]: configs };
                onNext?.({
                  channelConfigsByPlatform: {
                    ...(data.channelConfigsByPlatform || {}),
                    ...allConfigs,
                  },
                  ...(getEnabledPlatforms(data).includes('discord') ? { discordGuildAllowlist } : {}),
                });
              } else {
                onNext?.({
                  channelConfigsByPlatform: {
                    ...(data.channelConfigsByPlatform || {}),
                    [platform]: configs,
                  },
                  settingsPlatform: platform,
                  ...(platform === 'discord' ? { discordGuildAllowlist } : {}),
                });
              }
            }}
          >
            {t('common.continue')}
            <ArrowRight size={14} strokeWidth={2.25} />
          </Button>
        </div>
      )}
    </Wrapper>

    {/* Directory browser modal */}
    {browsingCwdFor && (
      <FolderBrowser
        initialPath={configs[browsingCwdFor]?.custom_cwd || config.runtime?.default_cwd || '~/work'}
        onSelect={(path) => {
          updateConfig(browsingCwdFor, { custom_cwd: path });
          setBrowsingCwdFor(null);
        }}
        onClose={() => setBrowsingCwdFor(null)}
      />
    )}
    </>
  );
};
