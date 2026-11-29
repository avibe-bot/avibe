// Design proposal kit for "Add another assistant" (any ACP Agent, 3.2.11).
//
// Uses only shipped UI/Settings/Onboarding primitives and product tokens (`src/index.css`
// and `onboarding.css`), plus existing i18n keys for unchanged shipped copy and `useDraft()`
// for proposed copy. Deleted once the shipped components replace it.
import React from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import {
  ArrowRight,
  Check,
  ChevronRight,
  CircleDashed,
  Info,
  Loader2,
  Play,
  Plus,
  Search,
  Send,
  Settings2,
  Terminal,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { SegmentedRadio } from '@/components/ui/segmented';
import { BackendLifecycleChip } from '@/components/settings/BackendLifecycleChip';
import { SettingsPageShell } from '@/components/settings/SettingsPageShell';
import { SettingsResourceRow, ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { AssistantRow } from '@/components/onboarding/AssistantRow';
import { BuiltinAssistantRow } from '@/components/onboarding/BuiltinAssistantRow';
import { MoreAssistantsCard } from '@/components/onboarding/MoreAssistantsCard';
import { SetupHeader } from '@/components/Wizard';
import { AGENT_BACKENDS } from '@/lib/agentBackends';
import type { BackendRuntimeInfo } from '@/context/ApiContext';

import { RUNTIMES } from '../frames/models/backends.fixtures';
import { useDraft } from './draft';

// ── Shared entry row (one component in two places) ───────────────────────────

export type AddAssistantEntrySurface = 'settings' | 'setup';

/**
 * Shared "Add another assistant" entry row rendered in both:
 * 1. Bottom of Settings › Backends (`surface="settings"`), matching `SettingsResourceRow` geometry.
 * 2. Bottom of Setup wizard's expanded More assistants (`surface="setup"`), matching `AssistantRow`
 *    inside `.onboarding-more-panel-rows` (the slot left by #4507).
 */
export const AddAssistantEntryRow: React.FC<{
  surface: AddAssistantEntrySurface;
  onAdd?: () => void;
}> = ({ surface, onAdd }) => {
  const d = useDraft();
  const title = d('添加其他助手', 'Add another assistant');
  const note = d(
    '接入本机已安装的助手，支持 ACP 协议的 Agent 都可以。',
    'Connect an assistant installed on this computer. Works with any ACP agent.',
  );
  const action = d('添加', 'Add');

  if (surface === 'setup') {
    return (
      <div
        className="onboarding-assistant onboarding-assistant-row"
        data-add-acp-entry="setup"
        aria-label={title}
      >
        <div className="onboarding-card-identity onboarding-row-main">
          <span
            className="onboarding-card-logo inline-flex items-center justify-center rounded-md bg-mint-soft text-mint-ink"
            aria-hidden="true"
          >
            <Plus size={16} />
          </span>
          <div className="onboarding-row-meta">
            <div className="onboarding-assistant-headline">
              <h3 className="onboarding-card-name">{title}</h3>
            </div>
            <p className="onboarding-assistant-note">{note}</p>
          </div>
          <div className="onboarding-row-actions-shell" data-open="true">
            <div className="onboarding-row-actions-inner">
              <div className="onboarding-assistant-actions onboarding-row-actions">
                <Button
                  type="button"
                  variant="secondary"
                  className="onboarding-row-action"
                  onClick={onAdd}
                >
                  <Plus size={13} />
                  <span>{action}</span>
                </Button>
              </div>
            </div>
          </div>
          <div className="onboarding-assistant-enable" aria-hidden="true" />
        </div>
      </div>
    );
  }

  return (
    <div
      data-add-acp-entry="settings"
      className="flex flex-col gap-4 rounded-xl border border-dashed border-border-strong bg-surface/60 px-5 py-4 transition-colors shadow-elevation-0 hover:border-mint/50 hover:bg-surface md:flex-row md:items-center"
    >
      <div className="flex min-w-0 flex-1 items-center gap-4">
        <div className="flex size-11 shrink-0 items-center justify-center rounded-[10px] bg-mint-soft text-mint-ink">
          <Plus size={20} />
        </div>
        <div className="flex min-w-0 flex-col gap-1">
          <span className="text-[15px] font-semibold text-foreground">{title}</span>
          <p className="text-[12px] leading-snug text-muted">{note}</p>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3 md:shrink-0 md:justify-end">
        <Button type="button" variant="secondary" size="xs" onClick={onAdd}>
          <Plus className="size-3.5" />
          {action}
          <ChevronRight className="size-3.5" />
        </Button>
      </div>
    </div>
  );
};

// ── ACP Registry presets ─────────────────────────────────────────────────────

export type AcpPreset = {
  id: string;
  name: string;
  command: string;
  publisher: string;
};

const COMMON_ACP_PRESETS: readonly AcpPreset[] = [
  { id: 'gemini-cli', name: 'Gemini CLI', command: 'gemini --acp', publisher: 'Google' },
  { id: 'cursor', name: 'Cursor', command: 'cursor-agent acp', publisher: 'Cursor' },
  { id: 'copilot', name: 'GitHub Copilot', command: 'copilot --acp', publisher: 'GitHub' },
  { id: 'kimi', name: 'Kimi', command: 'kimi acp', publisher: 'Moonshot AI' },
  { id: 'cline', name: 'Cline', command: 'cline --acp', publisher: 'Cline' },
  { id: 'goose', name: 'Goose', command: 'goose acp', publisher: 'Block' },
];

// ── Add assistant dialog (fixed-frame geometry, Setup-consistent motion) ─────

export type AddAssistantCapabilities = {
  canChat: boolean;
  canResume: boolean;
  canChooseModel: boolean;
  signedIn: boolean;
};

export type AddAssistantDialogState =
  | { stage: 'preset'; selectedId: string; query?: string }
  | { stage: 'custom'; name: string; command: string }
  | { stage: 'trying'; name: string; command: string }
  | {
      stage: 'result-ok';
      name: string;
      command: string;
      capabilities: AddAssistantCapabilities;
      trialDraft: { zh: string; en: string };
    }
  | {
      stage: 'result-gaps';
      name: string;
      command: string;
      capabilities: AddAssistantCapabilities;
      signInHintCommand: string;
    }
  | {
      stage: 'not-found';
      name: string;
      command: string;
      missingBinary: string;
    }
  | {
      stage: 'trial-save';
      name: string;
      command: string;
      capabilities: AddAssistantCapabilities;
      trialPrompt: { zh: string; en: string };
      trialReply: { zh: string; en: string };
      latencyLabel: string;
    };

const noop = () => undefined;

const PermissionNote: React.FC = () => {
  const d = useDraft();
  return (
    <div className="flex items-start gap-2 rounded-lg bg-field/70 px-3 py-2 text-[12px] leading-relaxed text-muted">
      <Info className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
      <span>
        {d(
          '它会像其他助手一样，直接在你的电脑上执行命令，不逐条询问。',
          'Like other assistants, it runs commands directly on your computer without asking each time.',
        )}
      </span>
    </div>
  );
};

type CapabilityRowItem = {
  key: string;
  ok: boolean;
  /** Sign-in gap calls for an action in terminal (calm gold); capability limits stay neutral muted. */
  tone?: 'neutral' | 'action';
  label: string;
};

const CapabilityCard: React.FC<{
  pending?: boolean;
  capabilities?: AddAssistantCapabilities;
}> = ({ pending = false, capabilities }) => {
  const d = useDraft();

  const rows: CapabilityRowItem[] = pending || !capabilities
    ? [
        { key: 'chat', ok: false, label: d('能对话', 'Can chat') },
        { key: 'resume', ok: false, label: d('能接着上次聊', 'Can continue past chats') },
        { key: 'model', ok: false, label: d('能选模型', 'Can choose model') },
        { key: 'auth', ok: false, label: d('已登录', 'Signed in') },
      ]
    : [
        {
          key: 'chat',
          ok: capabilities.canChat,
          label: d('能对话', 'Can chat'),
        },
        {
          key: 'resume',
          ok: capabilities.canResume,
          tone: 'neutral',
          label: capabilities.canResume
            ? d('能接着上次聊', 'Can continue past chats')
            : d('空闲或重启后，从摘要继续', 'Continues from a summary after idle or restart'),
        },
        {
          key: 'model',
          ok: capabilities.canChooseModel,
          tone: 'neutral',
          label: capabilities.canChooseModel
            ? d('能选模型', 'Can choose model')
            : d('模型由它自己决定', 'Model is chosen by the assistant'),
        },
        {
          key: 'auth',
          ok: capabilities.signedIn,
          tone: 'action',
          label: capabilities.signedIn
            ? d('已登录', 'Signed in')
            : d('请先在终端里运行它并登录', 'Run it in your terminal to sign in first'),
        },
      ];

  return (
    <div
      className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
      data-acp-result-card=""
    >
      {rows.map((row) => (
        <div key={row.key} className="flex min-h-[44px] items-center gap-3 px-4 py-2.5">
          {pending ? (
            <span
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-field text-muted"
              aria-hidden="true"
            >
              <CircleDashed className="size-3.5" />
            </span>
          ) : row.ok ? (
            <span
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink"
              aria-hidden="true"
            >
              <Check className="size-3.5 stroke-[2.5]" />
            </span>
          ) : row.tone === 'action' ? (
            <span
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-gold/15 text-gold-ink"
              aria-hidden="true"
            >
              <Info className="size-3.5" />
            </span>
          ) : (
            <span
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-field text-muted"
              aria-hidden="true"
            >
              <span className="size-1.5 rounded-full bg-muted" />
            </span>
          )}
          <span
            className={clsx(
              'min-w-0 flex-1 text-[13px] leading-snug',
              pending
                ? 'text-muted'
                : row.ok
                  ? 'font-medium text-foreground'
                  : row.tone === 'action'
                    ? 'font-medium text-gold-ink'
                    : 'text-muted',
            )}
          >
            {row.label}
          </span>
        </div>
      ))}
    </div>
  );
};

/**
 * Fixed-frame Add Assistant dialog.
 *
 * Mirrors `BackendConnectionDialog` (`connection.css`): a fixed height on desktop
 * (`md:h-[600px]`) and a stable tall sheet on mobile (`max-md:h-[85dvh]`) with a
 * three-row grid (fixed header, scrolling middle, fixed footer) so switching tabs
 * or revealing the capability result card never jumps the dialog's top edge or footer.
 */
export const ProposedAddAssistantDialog: React.FC<{
  state: AddAssistantDialogState;
}> = ({ state }) => {
  const { t } = useTranslation();
  const d = useDraft();

  const selectedPreset = state.stage === 'preset'
    ? COMMON_ACP_PRESETS.find((item) => item.id === state.selectedId) ?? COMMON_ACP_PRESETS[0]
    : null;

  const showModeSwitch = state.stage === 'preset' || state.stage === 'custom';
  const modeValue: 'preset' | 'custom' = state.stage === 'custom' ? 'custom' : 'preset';

  const summaryTarget =
    state.stage === 'trying' ||
    state.stage === 'result-ok' ||
    state.stage === 'result-gaps' ||
    state.stage === 'trial-save'
      ? { name: state.name, command: state.command }
      : null;

  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent
        keepOnOutsideClick
        closeLabel={t('common.close') as string}
        mobileSheetHeight="tall"
        className="grid-rows-[auto_minmax(0,1fr)_auto] gap-0 overflow-hidden p-0 md:h-[600px] md:max-w-[540px] max-md:h-[85dvh]"
      >
        {/* Fixed header (row 1) */}
        <div className="flex flex-col gap-1.5 border-b border-border px-6 pb-4 pt-5 max-md:px-5 max-md:pt-3">
          <div className="flex items-center gap-3 pr-7">
            <div className="flex size-9 shrink-0 items-center justify-center rounded-[10px] bg-mint-soft text-mint-ink">
              <Terminal className="size-[18px]" />
            </div>
            <DialogTitle className="text-[16px] font-semibold tracking-tight text-foreground">
              {d('添加其他助手', 'Add another assistant')}
            </DialogTitle>
          </div>
          <DialogDescription className="text-[12px] leading-relaxed text-muted">
            {d(
              '连接本机已安装的助手，Avibe 会当场试连并确认能力。支持 ACP 协议的 Agent 都可以。',
              'Connect an assistant installed on this computer. Avibe checks what it supports right away. Works with any ACP agent.',
            )}
          </DialogDescription>
        </div>

        {/* Stable scrolling middle (row 2) — the only part whose contents change */}
        <div className="flex min-h-0 flex-col gap-4 overflow-y-auto px-6 py-4 max-md:px-5">
          {showModeSwitch && (
            <SegmentedRadio
              value={modeValue}
              onChange={noop}
              ariaLabel={d('添加方式', 'How to add')}
              className="grid w-full grid-cols-2"
              options={[
                { id: 'preset', label: d('从常见名单选', 'Common assistants') },
                { id: 'custom', label: d('自己填写命令', 'Enter command') },
              ]}
            />
          )}

          {/* Stage: Preset list choice */}
          {state.stage === 'preset' && selectedPreset && (
            <>
              <div className="relative">
                <Search
                  size={14}
                  className="pointer-events-none absolute left-3 top-1/2 z-10 -translate-y-1/2 text-muted"
                />
                <Input
                  readOnly
                  value={state.query ?? ''}
                  placeholder={d('搜索常见助手（共 43 个）', 'Search common assistants (43 available)')}
                  className="pl-9 pr-3 text-[13px]"
                />
              </div>

              <div className="flex flex-col gap-1.5">
                {COMMON_ACP_PRESETS.slice(0, 4).map((preset) => {
                  const selected = preset.id === selectedPreset.id;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      className={clsx(
                        'flex items-center gap-3 rounded-xl border px-3.5 py-2.5 text-left transition-colors',
                        selected
                          ? 'border-mint/50 bg-mint-soft/50'
                          : 'border-edge bg-surface hover:bg-wash',
                      )}
                    >
                      <span
                        className={clsx(
                          'flex size-8 shrink-0 items-center justify-center rounded-lg text-[12px] font-semibold',
                          selected ? 'bg-mint-soft text-mint-ink' : 'bg-field text-muted',
                        )}
                      >
                        {preset.name.slice(0, 2).toUpperCase()}
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2">
                          <span className="truncate text-[13px] font-semibold text-foreground">
                            {preset.name}
                          </span>
                          <span className="text-[11px] text-muted">{preset.publisher}</span>
                        </span>
                        <span className="block truncate font-mono text-[11px] text-muted">
                          {preset.command}
                        </span>
                      </span>
                      {selected ? (
                        <span className="flex size-5 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink">
                          <Check className="size-3.5 stroke-[2.5]" />
                        </span>
                      ) : (
                        <ChevronRight className="size-4 shrink-0 text-muted" />
                      )}
                    </button>
                  );
                })}
              </div>

              {/* Prefilled command confirmation */}
              <div className="flex flex-col gap-2 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-3">
                <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
                  <span>{d('将运行的启动命令', 'Start command to run')}</span>
                  <span className="font-medium text-foreground">{selectedPreset.name}</span>
                </div>
                <Input
                  readOnly
                  value={selectedPreset.command}
                  className="h-8 font-mono text-[12px]"
                  aria-label={d('启动命令', 'Start command')}
                />
              </div>

              <PermissionNote />
            </>
          )}

          {/* Stage: Custom name + start command */}
          {state.stage === 'custom' && (
            <>
              <div className="flex flex-col gap-4 pt-1">
                <div className="flex flex-col gap-1.5">
                  <label className="text-[12px] font-medium text-foreground">
                    {d('助手名称', 'Assistant name')}
                  </label>
                  <Input
                    readOnly
                    value={state.name}
                    placeholder={d('例如：Kimi', 'e.g. Kimi')}
                    className="text-[13px]"
                  />
                </div>

                <div className="flex flex-col gap-1.5">
                  <label className="text-[12px] font-medium text-foreground">
                    {d('启动命令', 'Start command')}
                  </label>
                  <Input
                    readOnly
                    value={state.command}
                    placeholder={d('例如：kimi acp', 'e.g. kimi acp')}
                    className="font-mono text-[13px]"
                  />
                  <p className="text-[11px] leading-relaxed text-muted">
                    {d(
                      '请先在本机终端装好并登录，再填写启动命令或可执行文件的完整路径。',
                      'Install and sign in via your terminal first, then enter the start command or full executable path.',
                    )}
                  </p>
                </div>
              </div>

              <div className="mt-auto pt-2">
                <PermissionNote />
              </div>
            </>
          )}

          {/* Stage: Failed connection (command not found) — calm, editable in place */}
          {state.stage === 'not-found' && (
            <>
              <div className="flex flex-col gap-3">
                <div className="flex flex-col gap-1.5">
                  <label className="text-[12px] font-medium text-foreground">
                    {d('助手名称', 'Assistant name')}
                  </label>
                  <Input readOnly value={state.name} className="text-[13px]" />
                </div>

                <div className="flex flex-col gap-1.5">
                  <label className="text-[12px] font-medium text-foreground">
                    {d('启动命令', 'Start command')}
                  </label>
                  <Input
                    readOnly
                    value={state.command}
                    className="border-gold/50 font-mono text-[13px]"
                  />
                </div>
              </div>

              <div
                role="status"
                className="flex flex-col gap-2 rounded-xl border border-gold/35 bg-gold/[0.06] px-4 py-3.5"
              >
                <div className="flex items-center gap-2 text-[13px] font-semibold text-foreground">
                  <Info className="size-4 shrink-0 text-gold-ink" aria-hidden="true" />
                  <span>
                    {d(
                      `这台电脑上没有找到命令 ${state.missingBinary}`,
                      `Command ${state.missingBinary} was not found on this computer`,
                    )}
                  </span>
                </div>
                <p className="text-[12px] leading-relaxed text-muted">
                  {d(
                    `请先在终端里安装 ${state.name}，或者把上面的启动命令改成完整路径（例如 /usr/local/bin/${state.missingBinary}），然后再试连。`,
                    `Install ${state.name} in your terminal first, or replace the command above with its full path (for example /usr/local/bin/${state.missingBinary}), then try again.`,
                  )}
                </p>
              </div>

              <div className="mt-auto pt-2">
                <PermissionNote />
              </div>
            </>
          )}

          {/* Target summary strip for trying / result / trial stages */}
          {summaryTarget && (
            <div className="flex items-center justify-between gap-3 rounded-xl border border-edge bg-surface-2/60 px-3.5 py-2.5">
              <div className="flex min-w-0 items-center gap-2.5">
                <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-cyan-soft text-cyan-ink">
                  <Terminal className="size-4" />
                </span>
                <div className="min-w-0">
                  <p className="truncate text-[13px] font-semibold text-foreground">
                    {summaryTarget.name}
                  </p>
                  <p className="truncate font-mono text-[11px] text-muted">
                    {summaryTarget.command}
                  </p>
                </div>
              </div>
              {state.stage !== 'trying' && (
                <Button type="button" variant="ghost" size="2xs" onClick={noop}>
                  {d('修改', 'Edit')}
                </Button>
              )}
            </div>
          )}

          {/* Stage: Trying */}
          {state.stage === 'trying' && (
            <>
              <div className="flex items-center gap-2.5 px-1 text-[13px] font-medium text-foreground">
                <Loader2 className="size-4 shrink-0 text-mint-ink motion-safe:animate-spin" />
                <span>
                  {d(`正在试连 ${state.name}…`, `Testing connection to ${state.name}…`)}
                </span>
              </div>
              <CapabilityCard pending />
              <p className="px-1 text-[12px] text-muted">
                {d(
                  '正在启动进程并确认它支持的能力，通常只需几秒。',
                  'Starting the process and checking what it supports. This usually takes a few seconds.',
                )}
              </p>
            </>
          )}

          {/* Stage: Result card — all ticks */}
          {state.stage === 'result-ok' && (
            <>
              <CapabilityCard capabilities={state.capabilities} />

              <div className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
                <label className="text-[12px] font-medium text-foreground">
                  {d('发一条消息试试', 'Send a trial message')}
                </label>
                <div className="flex items-center gap-2">
                  <Input
                    readOnly
                    value={d(state.trialDraft.zh, state.trialDraft.en)}
                    className="h-9 flex-1 text-[13px]"
                  />
                  <Button type="button" variant="secondary" size="sm" onClick={noop}>
                    <Send className="size-3.5" />
                    {d('发送', 'Send')}
                  </Button>
                </div>
              </div>

              <div className="mt-auto">
                <PermissionNote />
              </div>
            </>
          )}

          {/* Stage: Result card — with gaps (cannot resume, no model choice, not signed in) */}
          {state.stage === 'result-gaps' && (
            <>
              <CapabilityCard capabilities={state.capabilities} />

              <div className="flex items-start gap-2.5 rounded-xl border border-gold/35 bg-gold/[0.06] px-4 py-3 text-[12px] leading-relaxed text-muted">
                <Info className="mt-0.5 size-4 shrink-0 text-gold-ink" aria-hidden="true" />
                <span>
                  {d(
                    `先在终端里运行 ${state.signInHintCommand} 完成登录，完成后点下方重新试连即可。`,
                    `Run ${state.signInHintCommand} in your terminal to sign in, then try connecting again below.`,
                  )}
                </span>
              </div>

              <div className="mt-auto">
                <PermissionNote />
              </div>
            </>
          )}

          {/* Stage: Trial message received & ready to save */}
          {state.stage === 'trial-save' && (
            <>
              {/* Compact 2×2 tick strip keeps all four verified capabilities visible with zero scroll */}
              <div className="grid grid-cols-2 gap-x-4 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0">
                {[
                  d('能对话', 'Can chat'),
                  d('能接着上次聊', 'Can continue past chats'),
                  d('能选模型', 'Can choose model'),
                  d('已登录', 'Signed in'),
                ].map((label) => (
                  <div key={label} className="flex items-center gap-2 text-[12px] font-medium text-foreground">
                    <span className="flex size-4 shrink-0 items-center justify-center rounded-full bg-mint-soft text-mint-ink">
                      <Check className="size-3 stroke-[2.5]" />
                    </span>
                    <span className="truncate">{label}</span>
                  </div>
                ))}
              </div>

              {/* Trial message exchange */}
              <div className="flex flex-col gap-3 rounded-xl border border-mint/35 bg-surface px-4 py-3.5 shadow-elevation-0">
                <div className="flex items-center justify-between text-[11px] text-muted">
                  <span className="font-medium text-foreground">{d('试用对话', 'Trial message')}</span>
                  <span className="font-mono text-mint-ink">{state.latencyLabel}</span>
                </div>
                <div className="flex flex-col gap-2.5 text-[12.5px] leading-relaxed">
                  <div className="self-end rounded-xl rounded-br-sm bg-field px-3 py-2 text-foreground">
                    {d(state.trialPrompt.zh, state.trialPrompt.en)}
                  </div>
                  <div className="self-start rounded-xl rounded-bl-sm border border-edge bg-surface-2 px-3 py-2 text-foreground">
                    {d(state.trialReply.zh, state.trialReply.en)}
                  </div>
                </div>
              </div>

              <div className="mt-auto">
                <PermissionNote />
              </div>
            </>
          )}
        </div>

        {/* Fixed footer (row 3) */}
        <div className="flex items-center justify-end gap-2.5 border-t border-border bg-popover px-6 py-4 max-md:px-5 max-md:pb-[calc(1rem+env(safe-area-inset-bottom))]">
          {state.stage === 'preset' || state.stage === 'custom' ? (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {t('common.cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('试连', 'Test connection')}
              </Button>
            </>
          ) : state.stage === 'trying' ? (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {t('common.cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm" disabled>
                <Loader2 className="size-3.5 motion-safe:animate-spin" />
                {d('试连中…', 'Testing…')}
              </Button>
            </>
          ) : state.stage === 'result-ok' ? (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {d('返回修改', 'Back')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('保存', 'Save')}
              </Button>
            </>
          ) : state.stage === 'result-gaps' ? (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {d('修改命令', 'Edit command')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('重新试连', 'Try again')}
              </Button>
            </>
          ) : state.stage === 'not-found' ? (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {t('common.cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('重新试连', 'Try again')}
              </Button>
            </>
          ) : (
            <>
              <Button type="button" variant="secondary" size="sm" onClick={noop}>
                {t('common.cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('保存', 'Save')}
              </Button>
            </>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
};

// ── Proposed Settings › Backends page with shared entry row + added row ──────

export type AddedAcpBackend = {
  id: string;
  name: string;
  command: string;
  enabled: boolean;
};

/**
 * Renders Settings › Backends with the shipped `SettingsPageShell`, `SettingsResourceRow`,
 * `BackendLifecycleChip`, and `ToggleSwitch`, adding:
 * - any user-added ACP assistant rows using the exact same row layout (state, switch, test, configure)
 * - the shared `AddAssistantEntryRow` at the bottom
 * - an optional `AddAssistantDialog` overlay
 */
export const ProposedSettingsBackendsPage: React.FC<{
  added?: readonly AddedAcpBackend[];
  dialog?: AddAssistantDialogState;
}> = ({ added = [], dialog }) => {
  const { t } = useTranslation();
  const d = useDraft();

  return (
    <>
      <SettingsPageShell
        activeTab="backends"
        title={t('settings.backendsTitle')}
        subtitle={t('settings.backendsSubtitle')}
      >
        <div className="flex flex-col gap-3.5">
          {AGENT_BACKENDS.map((meta) => {
            const Icon = meta.Icon;
            const runtime = (RUNTIMES as Record<string, BackendRuntimeInfo | undefined>)[meta.id];
            return (
              <SettingsResourceRow
                key={meta.id}
                icon={Icon}
                tileClassName={meta.tileCls}
                iconClassName={meta.iconCls}
                title={meta.label}
                badges={
                  meta.builtin && (
                    <Badge variant="secondary">{t('settings.backends.builtinBadge')}</Badge>
                  )
                }
                detail={t(meta.descriptionKey)}
                actions={
                  <>
                    {meta.capabilities.supports_runtime_refresh && runtime && (
                      <BackendLifecycleChip
                        name={meta.id}
                        enabled
                        cliStatus="ok"
                        cliPath={runtime.cli_path || meta.id}
                        detectedRuntime={runtime}
                      />
                    )}
                    {!meta.builtin && <ToggleSwitch enabled onClick={noop} />}
                    {meta.settingsRoute && (
                      <Button asChild variant="secondary" size="xs">
                        <Link
                          to={meta.settingsRoute}
                          aria-label={t('settings.backends.configure', { name: meta.label }) as string}
                        >
                          <Settings2 className="size-3.5" />
                          {t('settings.backends.configure')}
                          <ChevronRight className="size-3.5" />
                        </Link>
                      </Button>
                    )}
                  </>
                }
              />
            );
          })}

          {added.map((item) => (
            <SettingsResourceRow
              key={item.id}
              icon={Terminal}
              tileClassName="bg-cyan-soft"
              iconClassName="text-cyan-ink"
              title={item.name}
              detail={
                <span className="inline-flex flex-wrap items-center gap-1.5">
                  <span>{d('本地命令', 'Local command')}</span>
                  <span>·</span>
                  <span className="font-mono text-[11px]">{item.command}</span>
                </span>
              }
              actions={
                <>
                  <Badge variant="success">
                    <span className="size-1.5 rounded-full bg-mint" />
                    {d('就绪', 'Ready')}
                  </Badge>
                  <ToggleSwitch enabled={item.enabled} onClick={noop} />
                  <Button type="button" variant="secondary" size="xs" onClick={noop}>
                    <Play className="size-3" />
                    {d('测试', 'Test')}
                  </Button>
                  <Button type="button" variant="secondary" size="xs" onClick={noop}>
                    <Settings2 className="size-3.5" />
                    {t('settings.backends.configure')}
                    <ChevronRight className="size-3.5" />
                  </Button>
                </>
              }
            />
          ))}

          <AddAssistantEntryRow surface="settings" />
        </div>
      </SettingsPageShell>

      {dialog && <ProposedAddAssistantDialog state={dialog} />}
    </>
  );
};

// ── Proposed Setup › AI assistants with shared entry row inside More assistants ──

/**
 * Renders the Setup wizard's AI assistants screen using the shipped `SetupHeader`,
 * `BuiltinAssistantRow`, `AssistantRow`, and `MoreAssistantsCard` (expanded), placing
 * the shared `AddAssistantEntryRow` in the slot left by #4507 below OpenCode.
 */
export const ProposedSetupAssistantsWithAddRow: React.FC = () => {
  const { t } = useTranslation();

  const enabledBadge = (
    <Badge variant="success">
      <span className="size-1.5 rounded-full bg-mint" />
      {t('onboarding.setup.enabled')}
    </Badge>
  );
  const notEnabledBadge = (
    <Badge variant="secondary">
      <span className="size-1.5 rounded-full bg-muted/60" />
      {t('onboarding.setup.notEnabled')}
    </Badge>
  );

  const primaryAssistants: Array<{
    backend: 'claude' | 'codex' | 'antigravity';
    enabled: boolean;
    model?: string;
    hubManaged: boolean;
  }> = [
    { backend: 'claude', enabled: true, model: 'Opus 5.5', hubManaged: true },
    { backend: 'codex', enabled: true, model: 'GPT-5.6 Sol', hubManaged: true },
    { backend: 'antigravity', enabled: false, hubManaged: false },
  ];

  return (
    <div className="onboarding-shell">
      <SetupHeader />
      <main className="onboarding-shell-content">
        <div className="onboarding-step" data-setup-screen="assistants">
          <div className="onboarding-screens">
            <div data-setup-screen-root="assistants">
              <div className="onboarding-setup">
                <header className="onboarding-heading">
                  <h1 tabIndex={-1} className="text-balance">{t('onboarding.setup.title')}</h1>
                  <p className="text-balance">{t('onboarding.setup.subtitle')}</p>
                </header>
                <div className="onboarding-stage">
                  <div className="onboarding-assistants">
                    <div className="onboarding-assistants-list">
                      <BuiltinAssistantRow
                        backend="vibey"
                        route={{ kind: 'route', model: 'Opus 5.5', backups: 1 }}
                        onConfigure={noop}
                        onPick={noop}
                        onAllModels={noop}
                      />

                      <div className="onboarding-assistants-section">
                        <div className="onboarding-assistants-section-head">
                          <span>{t('onboarding.setup.otherAssistantsHeading')}</span>
                        </div>
                        <div className="onboarding-assistants-group">
                          {primaryAssistants.map(({ backend, enabled, model, hubManaged }) => (
                            <AssistantRow
                              key={backend}
                              backend={backend}
                              status="ok"
                              installing={false}
                              detecting={false}
                              lifecycle={enabled ? enabledBadge : notEnabledBadge}
                              enabled={enabled}
                              hubManaged={hubManaged}
                              connection={hubManaged ? 'hub' : undefined}
                              route={model ? { kind: 'route', model, backups: 0 } : undefined}
                              enabledControl={
                                <ToggleSwitch variant="onboarding" enabled={enabled} onClick={noop} />
                              }
                              onInstall={noop}
                              onDetect={noop}
                              onConfigure={noop}
                            />
                          ))}

                          <MoreAssistantsCard
                            backends={['opencode']}
                            expanded
                            onToggle={noop}
                            state={() => 'notEnabled'}
                          >
                            <AssistantRow
                              backend="opencode"
                              status="ok"
                              installing={false}
                              detecting={false}
                              lifecycle={notEnabledBadge}
                              enabled={false}
                              hubManaged
                              connection="hub"
                              enabledControl={
                                <ToggleSwitch variant="onboarding" enabled={false} onClick={noop} />
                              }
                              onInstall={noop}
                              onDetect={noop}
                              onConfigure={noop}
                            />
                            <AddAssistantEntryRow surface="setup" />
                          </MoreAssistantsCard>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <div className="onboarding-setup-footer">
            <Button
              type="button"
              variant="brand"
              className="group onboarding-action-w onboarding-primary-action"
              onClick={noop}
            >
              {t('onboarding.connection.enter')}
              <ArrowRight size={16} />
            </Button>
          </div>
        </div>
      </main>
    </div>
  );
};
