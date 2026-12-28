import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useBotOrderHold, useBots } from '@/context/BotsContext';
import React, { useEffect, useId, useRef, useState } from 'react';
import { Check, ChevronDown, FolderOpen, Info, Loader2, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { Input } from '@/components/ui/input';
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { AgentRoutePicker } from '../workbench/AgentRoutePicker';
import type { VibeAgentBrief } from '../../context/ApiContext';
import { agentDisplayLabel } from '../../lib/agentBackends';
import { botRole } from '../../lib/bots';
import type { ScopeRoutingSettings } from '../../lib/scopeSettingsPatch';

// ui/design: settings/im-bot-binding/groups-bot-m, settings/im-bot-binding/groups-bot-info,
// settings/im-bot-binding/groups-bot-picker, settings/im-bot-binding/groups-agent,
// settings/im-bot-binding/dm-bot.
// Shared between groups (channels), Telegram topics, and bound DM users:
// two titled columns on desktop (`谁来回应` | `谁能和它说话`), stacked on phone.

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
  /** Wrapper class — controls outer padding/border. Default: 'border-t border-border/60 px-5 py-2'. */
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

/** Label + hint block anchored to an accessible click/tap info popover below the hint line. */
function InfoAnchoredHeader({
  label,
  hint,
  infoText,
  infoLabel,
}: {
  label: string;
  hint?: React.ReactNode;
  infoText: string;
  infoLabel: string;
}) {
  const surfaceActive = useRouteSurfaceActive();
  const [open, setOpen] = useState(false);
  const [wasActive, setWasActive] = useState(surfaceActive);
  if (wasActive !== surfaceActive) {
    setWasActive(surfaceActive);
    if (!surfaceActive && open) setOpen(false);
  }
  const contentId = useId();
  const textId = useId();

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverAnchor asChild>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5 text-scope-row font-medium text-foreground">
            <span>{label}</span>
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label={infoLabel}
                aria-expanded={open}
                aria-controls={open ? contentId : undefined}
                aria-describedby={open ? textId : undefined}
                className={clsx(
                  'relative grid size-5 shrink-0 place-items-center rounded-full transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring before:absolute before:-inset-1 before:content-[""]',
                  open ? 'bg-mint-soft text-mint-ink' : 'text-muted hover:bg-wash hover:text-foreground',
                )}
              >
                <Info size={14} />
              </button>
            </PopoverTrigger>
          </div>
          {hint && <div className="mt-0.5 text-scope-body leading-snug text-muted">{hint}</div>}
        </div>
      </PopoverAnchor>
      <PopoverContent
        id={contentId}
        aria-label={infoLabel}
        aria-describedby={textId}
        align="start"
        sideOffset={12}
        collisionPadding={16}
        className="w-80 max-w-(--radix-popover-content-available-width) rounded-xl border border-edge bg-popover p-3.5 text-base leading-relaxed text-foreground shadow-elevation-2"
      >
        <p id={textId}>{infoText}</p>
      </PopoverContent>
    </Popover>
  );
}

/** One setting row: label + quiet sub-line on the left, control at the row's end (or stacked below). */
function PanelRow({
  label,
  hint,
  infoPopover,
  stack = false,
  children,
}: {
  label: string;
  hint?: React.ReactNode;
  infoPopover?: { text: string; label: string };
  stack?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div
      className={clsx(
        'flex py-3.5',
        stack ? 'flex-col gap-2.5' : 'items-center justify-between gap-4 sm:gap-6',
      )}
    >
      {infoPopover ? (
        <InfoAnchoredHeader
          label={label}
          hint={hint}
          infoText={infoPopover.text}
          infoLabel={infoPopover.label}
        />
      ) : (
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5 text-scope-row font-medium text-foreground">
            <span>{label}</span>
          </div>
          {hint && <div className="mt-0.5 text-scope-body leading-snug text-muted">{hint}</div>}
        </div>
      )}
      <div className={clsx(stack ? 'w-full' : 'flex shrink-0 items-center gap-2')}>
        {children}
      </div>
    </div>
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
  containerClass = 'border-t border-border/60 px-5 py-2',
  saving = false,
  routeNotice,
}) => {
  const { capabilities } = useInstanceAuthorization();
  const canBindBot = capabilities.can_manage_instance === true;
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
  const activeChoosingBot = canBindBot && !hasStoredBot && choosingBot;
  // Selecting "伙伴" opens the Bot picker without hiding the Agent fields until
  // a Bot is actually chosen and stored.
  const showBotPicker = hasStoredBot || activeChoosingBot;
  // Who cannot manage the instance cannot bind, rebind, or unbind a Bot: a Bot-bound room is locked
  // whole, while an Agent room stays editable with only the Bot side locked.
  const readOnly = !canBindBot && hasStoredBot;
  const botLocked = !canBindBot && !hasStoredBot;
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

  const botInfoPopover = botSentence
    ? { text: botSentence, label: t('channelList.botBindingInfoLabel') }
    : undefined;

  const showBindTurnedOnNote =
    bindTurnedOn && hasStoredBot && !isBotUnavailable && !readOnly && canManageAccessMembers && effectiveRequireBind;

  const showMessageTypesSubline =
    effectiveScopeKind === 'topic'
      ? t('channelList.showMessageTypesSublineTopic')
      : effectiveScopeKind === 'user'
        ? t('channelList.showMessageTypesSublineUser')
        : t('channelList.showMessageTypesSublineGroup');

  return (
    <div className={containerClass}>
      <div
        className={clsx(
          'grid grid-cols-1 gap-y-4 md:grid-cols-2',
          showRequireMention && 'md:divide-x md:divide-border/60',
        )}
      >
        {/* Left column: Who responds */}
        <section className="md:pr-10">
          <h4 className="pb-1 text-scope-meta font-semibold tracking-wide text-muted">
            {t('channelList.whoAnswers')}
          </h4>
          <div className="divide-y divide-border/60">
            {/* 1. Bind target: Bot | Agent */}
            <PanelRow
              label={t('channelList.bindTo')}
              hint={
                readOnly || botLocked ? (
                  <span id={lockReasonId} className="inline-flex items-center gap-1">
                    {!botLocked && <Lock size={12} className="shrink-0" />}
                    {botLocked ? t('channelList.botTargetOwnerOnly') : t('channelList.botLockedOwnerOnly')}
                  </span>
                ) : (
                  t('channelList.bindToHint')
                )
              }
            >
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
                        'inline-flex items-center gap-1.5 rounded-md px-3.5 py-1 text-scope-body font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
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
            </PanelRow>

            {/* 2. Bot picker OR Agent route picker */}
            {showBotPicker ? (
              <PanelRow
                stack
                label={t('channelList.bindTargetBot')}
                hint={t('channelList.botFollowsHint')}
                infoPopover={!showRequireMention ? botInfoPopover : undefined}
              >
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
                        'flex min-h-[52px] w-full items-center gap-3 rounded-lg border px-3 py-2 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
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
                            <BotAvatar avatar={resolvedBot?.avatar ?? null} name={chosenBotName} size={32} />
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="flex flex-wrap items-center gap-2">
                              <span
                                className={clsx(
                                  'text-scope-row font-medium',
                                  isBotUnavailable ? 'text-muted line-through' : 'text-foreground',
                                )}
                              >
                                {chosenBotName}
                              </span>
                              {isBotUnavailable && (
                                <span className="shrink-0 rounded-full border border-gold/40 bg-gold-soft px-2 py-0.5 text-scope-meta font-medium text-gold-ink">
                                  {t('channelList.botArchivedBadge')}
                                </span>
                              )}
                            </span>
                            {!isBotUnavailable && chosenBotRole && (
                              <span className="block truncate text-scope-meta text-muted">{chosenBotRole}</span>
                            )}
                          </span>
                        </>
                      ) : (
                        <span className="min-w-0 flex-1 text-scope-row text-muted">
                          {t('channelList.botChoosePlaceholder')}
                        </span>
                      )}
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
                    collisionPadding={16}
                    className="w-[var(--radix-popover-trigger-width)] rounded-xl border border-edge bg-popover p-1.5 shadow-elevation-2"
                  >
                    <div role="listbox" aria-label={t('channelList.bindTargetBot')} className="max-h-72 space-y-0.5 overflow-y-auto">
                      {bots.length === 0 ? (
                        <div className="px-2.5 py-2 text-scope-body text-muted">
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
                                'flex w-full items-start gap-3 rounded-lg px-2.5 py-2 text-left transition-colors',
                                selected ? 'bg-mint-soft' : 'hover:bg-wash',
                              )}
                            >
                              <BotAvatar avatar={each.avatar} name={name} size={28} inList />
                              <span className="min-w-0 flex-1">
                                <span className="block text-scope-row font-medium text-foreground">{name}</span>
                                {role && (
                                  <span className="line-clamp-2 text-scope-meta leading-snug text-muted">{role}</span>
                                )}
                              </span>
                              {selected && <Check size={14} className="mt-1 shrink-0 text-mint-ink" />}
                            </button>
                          );
                        })
                      )}
                    </div>
                  </PopoverContent>
                </Popover>

                {hasStoredBot && isBotUnavailable && (
                  <p className="mt-2 flex gap-2 text-scope-body leading-relaxed text-gold-ink">
                    <Info size={14} className="mt-0.5 shrink-0" />
                    <span>{t(readOnly ? 'channelList.botArchivedNotice' : 'channelList.botArchivedNoticeOwner')}</span>
                  </p>
                )}
              </PanelRow>
            ) : (
              <PanelRow
                stack
                label={t('channelList.agent')}
                hint={t('channelList.agentRouteHint')}
              >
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
                  <p role="status" className="pt-1 text-scope-meta leading-snug text-gold-ink">{routeNotice}</p>
                )}
              </PanelRow>
            )}

            {/* 3. Working directory + Show message types: Agent-only (stored values untouched on Bot routes). */}
            {!hasStoredBot && (
              <>
                <PanelRow
                  stack
                  label={t('channelList.workingDirectory')}
                  hint={t('channelList.workingDirectoryHint')}
                >
                  <div className="flex w-full gap-1.5">
                    <BlurInput
                      type="text"
                      placeholder={globalConfig?.runtime?.default_cwd || t('channelList.useGlobalDefault')}
                      value={value.custom_cwd ?? ''}
                      onCommit={(v) => onChange({ custom_cwd: v })}
                      className="flex-1 font-mono text-scope-body"
                    />
                    <button
                      type="button"
                      onClick={onBrowseDirectory}
                      title={t('directoryBrowser.title')}
                      className="grid shrink-0 place-items-center rounded-lg border border-edge bg-field px-2.5 text-muted transition-colors hover:border-cyan/40 hover:bg-field-hover hover:text-foreground active:bg-field-hover"
                    >
                      <FolderOpen size={14} />
                    </button>
                  </div>
                </PanelRow>

                <PanelRow
                  stack
                  label={t('channelList.showMessageTypes')}
                  hint={showMessageTypesSubline}
                >
                  <div className="flex flex-wrap gap-2">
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
                            'inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-scope-body font-medium transition-colors',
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
                </PanelRow>
              </>
            )}
          </div>
        </section>

        {/* Right column: Who can talk to it (channels and topics only) */}
        {showRequireMention && (
          <section className="md:pl-10">
            <h4 className="pb-1 text-scope-meta font-semibold tracking-wide text-muted">
              {t('channelList.whoCanTalk')}
            </h4>
            <div className="divide-y divide-border/60">
              {/* Require @mention: when unset (null), reflects the platform group default;
                  toggling writes an explicit boolean. */}
              <PanelRow
                label={t('channelList.requireMention')}
                hint={t('channelList.requireMentionSubline')}
              >
                <ToggleSwitch
                  enabled={effectiveRequireMention}
                  disabled={readOnly}
                  label={t('channelList.requireMention')}
                  onClick={() => onChange({ require_mention: !effectiveRequireMention })}
                />
              </PanelRow>

              {/* Require bind: when On, only bound users can reach this scope.
                  Does NOT inherit the platform default at runtime — unset means off. */}
              <PanelRow
                label={t('channelList.requireBind')}
                infoPopover={botInfoPopover}
                hint={
                  showBindTurnedOnNote ? (
                    <span className="text-mint-ink">{t('channelList.requireBindEnabledByBot')}</span>
                  ) : !canManageAccessMembers && !readOnly ? (
                    <span className="inline-flex items-center gap-1">
                      <Lock size={12} className="shrink-0" />
                      {t('channelList.botLockedOwnerOnly')}
                    </span>
                  ) : (
                    t('channelList.requireBindSubline')
                  )
                }
              >
                <ToggleSwitch
                  disabled={readOnly || !canManageAccessMembers}
                  enabled={effectiveRequireBind}
                  label={t('channelList.requireBind')}
                  onClick={() => onChange({ require_bind: !effectiveRequireBind })}
                />
              </PanelRow>
            </div>
          </section>
        )}
      </div>

      {/* Custom footer slot — e.g., remove user action on /users */}
      {footerActions && (
        <div className="mt-2 flex items-center justify-end gap-2 border-t border-border/60 pb-1.5 pt-3">
          {footerActions}
        </div>
      )}
    </div>
  );
};
