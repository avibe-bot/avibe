import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useBotOrderHold, useBots } from '@/context/BotsContext';
import React, { useEffect, useId, useRef, useState } from 'react';
import { Bot as BotIcon, Check, ChevronDown, FolderOpen, HelpCircle, Info, Loader2, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { AgentRoutePicker } from '../workbench/AgentRoutePicker';
import type { VibeAgentBrief } from '../../context/ApiContext';
import { agentDisplayLabel } from '../../lib/agentBackends';
import { botRole } from '../../lib/bots';
import type { ScopeRoutingSettings } from '../../lib/scopeSettingsPatch';

// ui/design: settings/im-bot-binding/groups-bot-m, settings/im-bot-binding/dm-bot.
// Shared between groups (channels), Telegram topics, and bound DM users:
// `绑定到 伙伴 | Agent` comes first because it decides which other fields apply.

export interface RoutingConfigValue {
  custom_cwd: string;
  routing: ScopeRoutingSettings;
  show_message_types: string[];
  require_mention?: boolean | null;
  require_bind?: boolean | null;
  bot_available?: boolean;
}

export interface RoutingConfigPanelProps {
  value: RoutingConfigValue;
  onChange: (patch: Partial<RoutingConfigValue>) => void;
  onBrowseDirectory: () => void;
  globalConfig: any;
  /** Show the require-@mention and bound-only on/off switches (channels and topics only). */
  showRequireMention?: boolean;
  /** Which scope surface owns this editor — sets the live sentence copy. */
  scopeKind?: 'group' | 'topic' | 'user';
  /** Bound DM user identity, used for the DM Bot-binding sentence. */
  dmUser?: { name: string; isAdmin: boolean };
  /** True right after binding a room to a Bot turned `require_bind` on in the same write. */
  bindTurnedOn?: boolean;
  /** Platform key used to derive inherited @mention default (e.g., 'slack', 'discord'). */
  inheritsFromKey?: string;
  /** Vibe Agent catalog — passed already-loaded from the parent. */
  vibeAgents?: VibeAgentBrief[];
  defaultAgentName?: string | null;
  availableMessageTypes?: string[];
  /** Custom footer slot — e.g., admin/remove actions on the users page. */
  footerActions?: React.ReactNode;
  /** Wrapper class — controls outer padding/border. Default: 'border-t border-border/60 px-5 py-4'. */
  containerClass?: string;
  /** A save of this scope is in flight — shown on the route picker. */
  saving?: boolean;
  /** Shown under the route picker, e.g. that the current session keeps its Agent. */
  routeNotice?: string | null;
}

const botOnlyRouting = (handle: string): ScopeRoutingSettings => ({
  agent_name: null,
  model: null,
  reasoning_effort: null,
  opencode_agent: null,
  claude_agent: null,
  codex_agent: null,
  antigravity_agent: null,
  bot_handle: handle,
});

/** Input that only commits value on blur */
function BlurInput({
  value,
  onCommit,
  ...props
}: { value: string; onCommit: (v: string) => void } & Omit<React.InputHTMLAttributes<HTMLInputElement>, 'value' | 'onChange' | 'onBlur'>) {
  const [local, setLocal] = useState(value);
  useEffect(() => setLocal(value), [value]);
  return (
    <Input
      {...props}
      value={local}
      onChange={(e) => setLocal(e.target.value)}
      onBlur={() => { if (local !== value) onCommit(local); }}
    />
  );
}

export const RoutingConfigPanel: React.FC<RoutingConfigPanelProps> = ({
  value,
  onChange,
  onBrowseDirectory,
  globalConfig,
  showRequireMention = true,
  scopeKind,
  dmUser,
  bindTurnedOn = false,
  inheritsFromKey,
  vibeAgents = [],
  defaultAgentName,
  availableMessageTypes = ['assistant', 'toolcall'],
  footerActions,
  containerClass = 'border-t border-border/60 px-5 py-4',
  saving = false,
  routeNotice,
}) => {
  const { capabilities } = useInstanceAuthorization();
  const isOwner = capabilities.is_instance_owner === true;
  const canManageAccessMembers = capabilities.can_manage_access_members;
  const { bots, listed: botsListed, botForHandle, displayName: botDisplayName } = useBots();
  const { t } = useTranslation();

  const storedBotHandle = value.routing.bot_handle ?? null;
  const [choosingBot, setChoosingBot] = useState(false);
  const [botMenuOpen, setBotMenuOpen] = useState(false);
  const lockReasonId = useId();
  const botRadioRef = useRef<HTMLButtonElement | null>(null);
  const agentRadioRef = useRef<HTMLButtonElement | null>(null);

  const hasStoredBot = storedBotHandle !== null;
  const activeChoosingBot = isOwner && !hasStoredBot && choosingBot;
  // Selecting "伙伴" opens the Bot picker without hiding the Agent fields until
  // a Bot is actually chosen and stored.
  const showBotPicker = hasStoredBot || activeChoosingBot;
  // Non-owners cannot bind, rebind, or unbind a Bot: a Bot-bound room is locked
  // whole, while an Agent room stays editable with only the Bot side locked.
  const readOnly = !isOwner && hasStoredBot;
  const botLocked = !isOwner && !hasStoredBot;
  const effectiveBotMenuOpen = !readOnly && botMenuOpen;
  useBotOrderHold(effectiveBotMenuOpen);

  const resolvedBot = storedBotHandle ? (botForHandle(storedBotHandle) ?? null) : null;
  const isBotUnavailable = Boolean(storedBotHandle) && (value.bot_available === false || (botsListed && !resolvedBot));
  const chosenBotName = resolvedBot ? botDisplayName(resolvedBot) : (storedBotHandle ?? '');
  const chosenBotRole = resolvedBot ? botRole(resolvedBot, t('bots.mainRole')) : '';

  const effectiveScopeKind: 'group' | 'topic' | 'user' = scopeKind ?? (showRequireMention ? 'group' : 'user');
  const effectiveRequireMention =
    value.require_mention === null || value.require_mention === undefined
      ? !!(globalConfig as any)?.[inheritsFromKey || '']?.require_mention
      : value.require_mention;
  const effectiveRequireBind = value.require_bind === true;

  const selectedVibeAgent = vibeAgents.find((agent) => agent.name === value.routing.agent_name) || null;
  const defaultVibeAgent = vibeAgents.find((agent) => agent.name === defaultAgentName) || null;

  const handleSelectTarget = (target: 'bot' | 'agent') => {
    if (readOnly) return;
    if (target === 'bot') {
      if (botLocked) return;
      if (hasStoredBot) {
        setBotMenuOpen(true);
        return;
      }
      // Choosing "Bot" does not save until a specific Bot is selected.
      setChoosingBot(true);
      setBotMenuOpen(true);
      return;
    }
    setBotMenuOpen(false);
    setChoosingBot(false);
    if (hasStoredBot) {
      onChange({ routing: { ...value.routing, bot_handle: null } });
    }
  };

  const handleTargetRadioKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>, current: 'bot' | 'agent') => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight' && event.key !== 'ArrowUp' && event.key !== 'ArrowDown') {
      return;
    }
    event.preventDefault();
    if (readOnly) return;
    const next: 'bot' | 'agent' = current === 'bot' ? 'agent' : 'bot';
    if (next === 'bot' && botLocked) return;
    (next === 'bot' ? botRadioRef.current : agentRadioRef.current)?.focus();
    handleSelectTarget(next);
  };

  const handleSelectBot = (handle: string) => {
    setBotMenuOpen(false);
    setChoosingBot(false);
    if (handle === storedBotHandle) return;
    onChange({
      routing: botOnlyRouting(handle),
      ...(value.bot_available === false ? { bot_available: undefined } : {}),
    });
  };

  const botSentence = (() => {
    if (!hasStoredBot || isBotUnavailable) return null;
    if (effectiveScopeKind === 'user') {
      return t(
        dmUser?.isAdmin ? 'channelList.botSentenceDmAdmin' : 'channelList.botSentenceDmMember',
        { user: dmUser?.name || '', bot: chosenBotName },
      );
    }
    const place = effectiveScopeKind === 'topic' ? t('channelList.placeTopic') : t('channelList.placeGroup');
    const sentenceKey = effectiveRequireBind
      ? (effectiveRequireMention ? 'channelList.botSentenceBoundMention' : 'channelList.botSentenceBoundAll')
      : (effectiveRequireMention ? 'channelList.botSentenceAnyoneMention' : 'channelList.botSentenceAnyoneAll');
    return t(sentenceKey, { place, bot: chosenBotName });
  })();

  const showBindTurnedOnNote =
    bindTurnedOn && hasStoredBot && !isBotUnavailable && !readOnly && canManageAccessMembers && effectiveRequireBind;

  const fieldLabelClass = 'text-xs font-medium uppercase text-muted';
  const responsiveRowLabelClass = hasStoredBot
    ? 'text-[13px] text-foreground md:text-xs md:font-medium md:uppercase md:text-muted'
    : fieldLabelClass;

  return (
    <div className={clsx('space-y-5', containerClass)}>
      {/* 1. Bind target first: Bot | Agent */}
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
          <label className={clsx(fieldLabelClass, 'flex items-center gap-1.5')}>
            <BotIcon size={12} className="text-muted" />
            {t('channelList.bindTo')}
          </label>
          <div
            role="radiogroup"
            aria-label={t('channelList.bindTo')}
            aria-describedby={readOnly || botLocked ? lockReasonId : undefined}
            className={clsx(
              'inline-flex rounded-lg border border-edge bg-field p-0.5',
              readOnly && 'opacity-60',
            )}
          >
            {(['bot', 'agent'] as const).map((each) => {
              const selected = (showBotPicker ? 'bot' : 'agent') === each;
              const disabled = readOnly || (each === 'bot' && botLocked);
              return (
                <button
                  key={each}
                  ref={each === 'bot' ? botRadioRef : agentRadioRef}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  tabIndex={disabled ? -1 : selected ? 0 : -1}
                  disabled={disabled}
                  onClick={() => handleSelectTarget(each)}
                  onKeyDown={(event) => handleTargetRadioKeyDown(event, each)}
                  className={clsx(
                    'inline-flex items-center gap-1.5 rounded-md px-3 py-2 text-[12px] font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring md:py-1',
                    selected ? 'bg-surface text-foreground shadow-elevation-1' : 'text-muted hover:text-foreground',
                    disabled && 'cursor-default hover:text-muted',
                    each === 'bot' && botLocked && 'opacity-60',
                  )}
                >
                  {each === 'bot' && botLocked && <Lock size={11} />}
                  {each === 'bot' ? t('channelList.bindTargetBot') : t('channelList.bindTargetAgent')}
                </button>
              );
            })}
          </div>
          {(readOnly || botLocked) && (
            <span id={lockReasonId} className="inline-flex items-center gap-1 text-[12px] text-muted">
              {!botLocked && <Lock size={12} />}
              {botLocked ? t('channelList.botTargetOwnerOnly') : t('channelList.botLockedOwnerOnly')}
            </span>
          )}
        </div>

        <div className="grid grid-cols-1 items-start gap-x-6 gap-y-2 md:grid-cols-[minmax(0,40%)_1fr]">
          <div>
            {showBotPicker ? (
              <Popover
                open={effectiveBotMenuOpen}
                onOpenChange={(next) => {
                  if (readOnly) return;
                  setBotMenuOpen(next);
                  if (!next && !hasStoredBot) {
                    setChoosingBot(false);
                  }
                }}
              >
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    disabled={readOnly}
                    aria-expanded={effectiveBotMenuOpen}
                    className={clsx(
                      'flex h-11 w-full items-center gap-2.5 rounded-lg border px-3 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                      readOnly
                        ? 'cursor-default border-edge bg-field'
                        : isBotUnavailable
                          ? 'border-gold/50 bg-gold-soft/30 hover:border-gold/70'
                          : effectiveBotMenuOpen
                            ? 'border-mint/60 bg-surface'
                            : 'border-mint/30 bg-surface hover:border-mint/50',
                    )}
                  >
                    {storedBotHandle ? (
                      <>
                        <span className={clsx('shrink-0', isBotUnavailable && 'opacity-50')}>
                          <BotAvatar avatar={resolvedBot?.avatar ?? null} name={chosenBotName} size={26} />
                        </span>
                        <span
                          className={clsx(
                            'truncate text-[13px] font-medium',
                            isBotUnavailable ? 'text-muted line-through' : 'text-foreground',
                          )}
                        >
                          {chosenBotName}
                        </span>
                        {isBotUnavailable ? (
                          <span className="shrink-0 rounded-full border border-gold/40 bg-gold-soft px-2 py-0.5 text-[11px] font-medium text-gold-ink">
                            {t('channelList.botArchivedBadge')}
                          </span>
                        ) : chosenBotRole ? (
                          <span className="truncate text-[12px] text-muted">{chosenBotRole}</span>
                        ) : null}
                      </>
                    ) : (
                      <span className="text-[13px] text-muted">{t('channelList.botChoosePlaceholder')}</span>
                    )}
                    <span className="flex-1" />
                    {saving ? (
                      <Loader2 size={14} className="shrink-0 animate-spin text-muted" aria-label={t('common.saving')} />
                    ) : !readOnly ? (
                      <ChevronDown size={14} className="shrink-0 text-muted" />
                    ) : null}
                  </button>
                </PopoverTrigger>
                <PopoverContent
                  align="start"
                  sideOffset={6}
                  className="w-[var(--radix-popover-trigger-width)] rounded-xl border border-edge bg-popover p-1.5 shadow-elevation-2"
                >
                  <div role="listbox" aria-label={t('channelList.bindTargetBot')} className="max-h-72 space-y-0.5 overflow-y-auto">
                    {bots.length === 0 ? (
                      <div className="px-2.5 py-2 text-[12px] text-muted">
                        {botsListed ? t('channelList.botEmptyList') : t('common.loading')}
                      </div>
                    ) : (
                      bots.map((each) => {
                        const name = botDisplayName(each);
                        const role = botRole(each, t('bots.mainRole'));
                        const selected = storedBotHandle === each.handle;
                        return (
                          <button
                            key={each.handle}
                            type="button"
                            role="option"
                            aria-selected={selected}
                            onClick={() => handleSelectBot(each.handle)}
                            className={clsx(
                              'flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left transition-colors',
                              selected ? 'bg-mint-soft' : 'hover:bg-wash',
                            )}
                          >
                            <BotAvatar avatar={each.avatar} name={name} size={28} inList />
                            <span className="min-w-0 flex-1">
                              <span className="block truncate text-[13px] font-medium text-foreground">{name}</span>
                              {role && <span className="block truncate text-[11px] text-muted">{role}</span>}
                            </span>
                            {selected && <Check size={14} className="shrink-0 text-mint-ink" />}
                          </button>
                        );
                      })
                    )}
                  </div>
                </PopoverContent>
              </Popover>
            ) : (
              <>
                <AgentRoutePicker
                  value={{
                    // Resolve the DISPLAYED route. An explicit agent with an empty
                    // model/effort means "inherit that agent's", so fall back to the
                    // selected agent's own model/effort — otherwise the effort column
                    // resolves options without the inherited Agent model (e.g. a Claude
                    // agent's xhigh/max would vanish).
                    // agent_backend also falls back to the default agent so the columns
                    // resolve while inheriting the global default.
                    agent_backend: selectedVibeAgent?.backend ?? defaultVibeAgent?.backend ?? null,
                    agent_name: value.routing.agent_name ?? null,
                    model: value.routing.model ?? selectedVibeAgent?.model ?? null,
                    reasoning_effort: value.routing.reasoning_effort ?? selectedVibeAgent?.reasoning_effort ?? null,
                  }}
                  agents={vibeAgents}
                  onChange={(patch) => {
                    // Concrete routes, matching the workbench picker + the other call
                    // sites: merge only the keys PRESENT in the (partial) patch. A
                    // present field wins (incl. an explicit null that clears it); an
                    // absent field keeps its stored value. We deliberately do NOT
                    // special-case agent picks to null model/effort — that discarded the
                    // first model pick on an inherited-default route, where the pick
                    // arrives as the materialized agent_name + the chosen model together.
                    const next = { ...value.routing };
                    if ('agent_name' in patch) next.agent_name = patch.agent_name ?? null;
                    if ('model' in patch) next.model = patch.model ?? null;
                    if ('reasoning_effort' in patch) next.reasoning_effort = patch.reasoning_effort ?? null;
                    if (next.bot_handle != null) next.bot_handle = null;
                    onChange({ routing: next });
                  }}
                  defaultLabel={
                    defaultVibeAgent
                      ? `${t('common.default')} · ${agentDisplayLabel(defaultVibeAgent, t('common.removedAssistant'))}`
                      : t('common.default')
                  }
                  defaultRoute={
                    defaultVibeAgent
                      ? {
                          agent_backend: defaultVibeAgent.backend,
                          agent_name: defaultVibeAgent.name,
                          model: defaultVibeAgent.model,
                          reasoning_effort: defaultVibeAgent.reasoning_effort,
                        }
                      : undefined
                  }
                  // Only a FULLY-inheriting scope (no overrides at all) displays the
                  // default route. A scope that inherits the agent but overrides
                  // model/effort must show its own values, not the default agent's,
                  // otherwise the override is masked and silently overwritten.
                  isDefaultRoute={
                    !value.routing.agent_name && !value.routing.model && !value.routing.reasoning_effort
                  }
                  saving={saving}
                  align="start"
                  triggerClassName="w-full"
                />
                {routeNotice && (
                  <p role="status" className="pt-1 text-[11px] leading-snug text-gold-ink">{routeNotice}</p>
                )}
              </>
            )}
          </div>

          {hasStoredBot && isBotUnavailable ? (
            <p className="flex gap-2 pt-1.5 text-[12.5px] leading-relaxed text-gold-ink">
              <Info size={14} className="mt-0.5 shrink-0" />
              <span>{t(readOnly ? 'channelList.botArchivedNotice' : 'channelList.botArchivedNoticeOwner')}</span>
            </p>
          ) : hasStoredBot && botSentence ? (
            <p className="flex gap-2 pt-1.5 text-[12.5px] leading-relaxed text-foreground/80">
              <Info size={14} className="mt-0.5 shrink-0 text-gold-ink" />
              <span>{botSentence}</span>
            </p>
          ) : null}
        </div>
      </div>

      {/* 2. Working directory, then who may talk (groups and topics). On narrow
             screens when bound to a Bot, each item renders as a compact key/value
             row matching the phone frame without duplicating controls. */}
      <div
        className={clsx(
          hasStoredBot
            ? clsx(
                'divide-y divide-border/60 border-t border-border/60 md:grid md:gap-3 md:divide-y-0 md:border-t-0',
                showRequireMention ? 'md:grid-cols-3' : 'md:grid-cols-1',
              )
            : clsx('grid grid-cols-1 gap-3', showRequireMention ? 'md:grid-cols-3' : 'md:grid-cols-1'),
        )}
      >
        <div
          className={clsx(
            hasStoredBot ? 'flex items-center justify-between gap-3 py-3 md:block md:space-y-1 md:py-0' : 'space-y-1',
            !showRequireMention && 'md:max-w-[40%]',
          )}
        >
          <label className={responsiveRowLabelClass}>{t('channelList.workingDirectory')}</label>
          {hasStoredBot ? (
            <div className="text-[13px] text-muted md:flex md:h-9 md:items-center">
              {t('channelList.followsBot')}
            </div>
          ) : (
            <div className="flex gap-1.5">
              <BlurInput
                type="text"
                placeholder={globalConfig?.runtime?.default_cwd || t('channelList.useGlobalDefault')}
                value={value.custom_cwd ?? ''}
                onCommit={(v) => onChange({ custom_cwd: v })}
                className="flex-1 font-mono text-[12px]"
              />
              <button
                type="button"
                onClick={onBrowseDirectory}
                title={t('directoryBrowser.title')}
                className="shrink-0 rounded-lg border border-edge bg-field px-2 py-2 text-muted transition-colors hover:border-cyan/40 hover:bg-field-hover hover:text-foreground active:bg-field-hover"
              >
                <FolderOpen size={14} />
              </button>
            </div>
          )}
        </div>

        {/* Require @mention (channels and topics only). When unset (null), reflects
            the platform group default; toggling writes an explicit boolean. */}
        {showRequireMention && (
          <div
            className={clsx(
              hasStoredBot ? 'flex items-center justify-between gap-3 py-3 md:block md:space-y-1 md:py-0' : 'space-y-1',
            )}
          >
            <label className={responsiveRowLabelClass}>{t('channelList.requireMention')}</label>
            <div className={clsx(hasStoredBot ? 'flex items-center md:h-9' : 'flex h-9 items-center')}>
              <ToggleSwitch
                enabled={effectiveRequireMention}
                disabled={readOnly}
                label={t('channelList.requireMention')}
                onClick={() => onChange({ require_mention: !effectiveRequireMention })}
              />
            </div>
          </div>
        )}

        {/* Require bind (channels and topics only): when On, only bound users can
            reach this scope. Does NOT inherit the platform default at runtime —
            unset means off. */}
        {showRequireMention && (
          <div className={clsx(hasStoredBot ? 'py-3 md:space-y-1 md:py-0' : 'space-y-1')}>
            <div
              className={clsx(
                hasStoredBot
                  ? 'flex flex-wrap items-center justify-between gap-x-3 gap-y-1 md:flex-col md:items-start md:gap-1'
                  : 'space-y-1',
              )}
            >
              <label className={responsiveRowLabelClass}>{t('channelList.requireBind')}</label>
              <div
                className={clsx(
                  hasStoredBot ? 'contents md:flex md:h-9 md:items-center md:gap-2.5' : 'flex h-9 items-center gap-2.5',
                )}
              >
                <ToggleSwitch
                  disabled={readOnly || !canManageAccessMembers}
                  enabled={effectiveRequireBind}
                  label={t('channelList.requireBind')}
                  onClick={() => onChange({ require_bind: !effectiveRequireBind })}
                />
                {showBindTurnedOnNote && (
                  <span className="w-full text-[12px] text-mint-ink md:w-auto">
                    {t('channelList.requireBindEnabledByBot')}
                  </span>
                )}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* 3. Show message types chips: Agent-only (stored value untouched on Bot routes). */}
      {!hasStoredBot && (
        <div className="space-y-2">
          <div className="flex items-center gap-1 text-xs font-medium uppercase text-muted">
            {t('channelList.showMessageTypes')}
            <span className="group relative">
              <HelpCircle size={12} className="cursor-help text-muted/50" />
              <span className="pointer-events-none absolute bottom-full left-0 z-10 mb-2 w-64 whitespace-normal rounded bg-text px-3 py-2 text-xs font-normal normal-case text-bg opacity-0 shadow-elevation-2 transition-opacity group-hover:opacity-100">
                {t('channelList.showMessageTypesHint')}
              </span>
            </span>
          </div>
          <div className="flex flex-wrap gap-2 text-sm">
            {availableMessageTypes.map((msgType) => {
              const checked = (value.show_message_types || []).includes(msgType);
              const label = t(`channelList.messageType.${msgType}`, { defaultValue: `channelList.messageType.${msgType}` });
              return (
                <button
                  key={msgType}
                  type="button"
                  aria-pressed={checked}
                  onClick={() => {
                    const next = checked
                      ? (value.show_message_types || []).filter((v) => v !== msgType)
                      : [...(value.show_message_types || []), msgType];
                    onChange({ show_message_types: next });
                  }}
                  className={clsx(
                    'inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-[12px] font-medium transition-colors',
                    checked
                      ? 'border-mint/40 bg-mint/15 text-mint-ink'
                      : 'border-edge bg-field text-muted hover:text-foreground',
                  )}
                >
                  <span
                    className={clsx(
                      'size-1.5 rounded-full',
                      checked ? 'bg-mint shadow-glow-dot-mint' : 'bg-muted/50',
                    )}
                  />
                  {label}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* 4. Custom footer slot — e.g., admin/remove buttons on /users */}
      {footerActions && (
        <div className="flex items-center justify-end gap-2 border-t border-border/60 pt-3">
          {footerActions}
        </div>
      )}
    </div>
  );
};
