// One-click native credential takeover. Each backend is one custody boundary;
// shared persisted assignments link those boundaries into one consent group.
import * as React from 'react';
import type { TFunction } from 'i18next';
import { ArrowDownToLine, Bot, CheckCircle2, ChevronDown, KeyRound, Loader2, Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { cn } from '@/lib/utils';
import { getBackendUiMeta } from '@/lib/agentBackends';
import { useToast } from '@/context/ToastContext';
import type { TranslationKey } from '@/i18n/types';
import { providerLabel, providerVendorId } from '../providers/providerIdentity';
import {
  BACKEND_ORDER,
  BLOCKED_REASON_FALLBACK_KEY,
  appliableItems,
  blockedReasonKey,
  groupMigrationCandidates,
  groupSelectable,
  isImportable,
  type MigrationSelection,
} from './migrationGrouping';
import { apiFailure, modelsApi } from './modelsApi';
import { ModelHubInfoHint } from './ModelHubInfoHint';
import { serverText } from './serverCopy';
import { VendorGlyph } from './vendorGlyph';
import { ACCENT_ICON, ACCENT_TILE, type Accent } from './vendorMeta';
import type { AgentBackend, MigrationItem, NativeCliBackend } from './types';
// Model Hub classes are drawn here; their stylesheet loads with this module's chunk.
import './modelHubSurface.css';

// Older payloads cannot identify the exact file or store. Name only the
// backend's configuration when the server supplies no file locators.
const SOURCE_KEY = {
  claude: 'settings.models.migration.source.claude',
  codex: 'settings.models.migration.source.codex',
  opencode: 'settings.models.migration.source.opencode',
} as const satisfies Record<NativeCliBackend, TranslationKey>;

const sourcePaths = (item: MigrationItem): string[] => [...new Set(item.source_paths ?? [])];

/** The provider a row belongs to, or `null` when the server sent no metadata —
 *  in which case the row falls back to `masked_detail` rather than guessing an
 *  identity from the backend that happened to hold the key. */
function migrationProvider(item: MigrationItem): string | null {
  const vendor = item.vendor?.trim() ?? '';
  const name = item.display_name?.trim() ?? '';
  if (!vendor && !name) return null;
  return providerLabel(vendor, name) || null;
}

function migrationVisual(item: MigrationItem): { Icon: React.ComponentType<{ size?: number; className?: string }>; accent: Accent } {
  if (item.kind === 'oauth_native') {
    if (item.backend === 'codex') return { Icon: Bot, accent: 'gold' };
    return { Icon: Sparkles, accent: 'cyan' };
  }
  const accent: Accent = item.backend === 'opencode' ? 'cyan' : item.backend === 'codex' ? 'gold' : 'violet';
  return { Icon: KeyRound, accent };
}

const ItemRow: React.FC<{
  item: MigrationItem;
  checked: boolean;
  onToggle: () => void;
  selectable: boolean;
}> = ({ item, checked, onToggle, selectable }) => {
  const { t } = useTranslation();
  const { Icon, accent } = migrationVisual(item);
  const provider = migrationProvider(item);
  const vendor = item.vendor?.trim();
  // The masked key and the source it came from are the two things that tell two
  // rows of the same provider apart. Without provider metadata there is nothing
  // to put above them, so the composed detail stays the title as before.
  const title = provider ?? item.masked_detail;
  const maskedKey = provider ? (item.masked_credential?.trim() || item.masked_detail) : '';
  const paths = sourcePaths(item);
  const origin = paths.length === 0 ? t(SOURCE_KEY[item.backend]) : '';
  const detail = [maskedKey, origin].filter(Boolean).join(' · ');
  const label = [title, detail, ...paths].filter(Boolean).join(' · ');
  return (
    <div
      className={cn(
        'flex flex-col gap-2 rounded-xl border px-3.5 py-3 sm:flex-row sm:items-center sm:gap-3',
        checked ? 'border-mint/40 bg-mint-soft/40' : 'border-edge shadow-elevation-0',
      )}
    >
      <div className="flex min-w-0 flex-1 items-center gap-3">
        <Checkbox checked={checked} onCheckedChange={onToggle} disabled={!selectable} label={label} />
        <span className={cn('flex size-9 shrink-0 items-center justify-center rounded-[10px]', ACCENT_TILE[accent])}>
          {vendor
            ? <VendorGlyph vendor={providerVendorId(vendor)} className={cn('h-[14px] w-auto shrink-0 aspect-[10/7]', ACCENT_ICON[accent])} />
            : <Icon size={18} className={ACCENT_ICON[accent]} />}
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="truncate text-[14px] font-semibold text-foreground">{title}</span>
          {detail && <span className="truncate text-[12px] text-muted">{detail}</span>}
          {paths.map((path) => (
            <span key={path} className="break-all font-mono text-[12px] text-muted">{path}</span>
          ))}
        </div>
      </div>
    </div>
  );
};

const DEFAULT_SCOPE = () => true;

const MIGRATION_ERROR_KEYS: Record<string, TranslationKey> = {
  migration_native_busy: 'settings.models.migration.errors.nativeBusy',
  migration_runtime_stopping: 'settings.models.migration.errors.runtimeStopping',
  migration_permission_needed: 'settings.models.migration.errors.permissionNeeded',
  migration_recovery_pending: 'settings.models.migration.errors.recoveryPending',
  migration_item_conflict: 'settings.models.migration.errors.itemConflict',
  migration_configuration_blocked: 'settings.models.migration.errors.configurationBlocked',
  migration_credentials_invalid: 'settings.models.migration.errors.credentialsInvalid',
  migration_reauthorization_required: 'settings.models.migration.errors.reauthorizationRequired',
};
function blockedMessages(
  t: TFunction,
  rows: MigrationItem[],
): { key: string; source: string; message: string }[] {
  const messages = new Map<string, { key: string; source: string; message: string }>();
  for (const item of rows) {
    // The dedup identity stays the key the SERVER sent: two rows on one file with
    // two unrecognised notes are two answers, even though both read as the generic
    // line. What each of them says is the shared rule's business.
    const reason = isImportable(item) ? 'onboarding.import.outOfScope' : item.notes_key ?? BLOCKED_REASON_FALLBACK_KEY;
    const message = serverText(t, blockedReasonKey(item), BLOCKED_REASON_FALLBACK_KEY) ?? '';
    const paths = sourcePaths(item);
    // Older scans cannot identify a file. Keep their backend-level locator,
    // with each distinct reason, without duplicating an account or key title.
    const sources = paths.length > 0 ? paths : [t(SOURCE_KEY[item.backend])];
    for (const source of sources) {
      const key = JSON.stringify([source, reason]);
      messages.set(key, { key, source, message });
    }
  }
  return [...messages.values()];
}

/**
 * Neutral notice for project folders that did not respond.
 * - `mode="applied"` (default): shown after an import succeeded while projects were left out.
 * - `mode="scan"`: shown in Settings before an import runs when the scan names silent projects.
 * One project is named inline; several keep the list folded behind the design
 * system's ghost button disclosure control.
 */
export const SilentProjectsNotice: React.FC<{
  projects: readonly string[];
  /** `applied` uses the post-import sentence; `scan` reuses `blocked.silent` before apply. */
  mode?: 'applied' | 'scan';
  /** True when cleanup was chosen and a shell startup line stayed in place for a silent project.
   *  Shown only inside the dialog/report box (`!inline && mode === 'applied'`), never without silent projects. */
  shellKept?: boolean;
  /** Inline layout for Setup's footer notice; boxed layout for MigrationDialog. */
  inline?: boolean;
  /** Optional trailing action placed beside the sentence (e.g. Retry on Setup). */
  action?: React.ReactNode;
}> = ({ projects, mode = 'applied', shellKept = false, inline = false, action }) => {
  const { t } = useTranslation();
  const names = React.useMemo(
    () => projects.map((name) => name.trim()).filter(Boolean),
    [projects],
  );
  const [expandedKey, setExpandedKey] = React.useState<string | null>(null);
  const listId = React.useId();

  if (names.length === 0) return null;

  const single = names.length === 1;
  const listKey = names.join('\n');
  const open = !single && expandedKey === listKey;
  const sentence = mode === 'scan'
    ? single
      ? t('settings.models.migration.blocked.silent')
      : t('settings.models.migration.silentProjects.scanMany', { count: names.length })
    : single
      ? t('settings.models.migration.silentProjects.one', { name: names[0] })
      : t('settings.models.migration.silentProjects.many', { count: names.length });
  const shellSentence = !inline && mode === 'applied' && shellKept === true
    ? t(
      single
        ? 'settings.models.migration.silentProjects.shellKeptOne'
        : 'settings.models.migration.silentProjects.shellKeptMany',
    )
    : null;

  const toggle = !single ? (
    <Button
      type="button"
      variant="ghost"
      size="2xs"
      className={cn(
        'text-muted hover:text-foreground',
        !inline && '-ml-2 self-start',
      )}
      aria-expanded={open}
      aria-controls={listId}
      onClick={() => setExpandedKey((current) => (current === listKey ? null : listKey))}
    >
      <ChevronDown className={cn('size-3.5 transition-transform', open && 'rotate-180')} aria-hidden="true" />
      {t(open ? 'settings.models.migration.silentProjects.hide' : 'settings.models.migration.silentProjects.show')}
    </Button>
  ) : null;

  if (inline) {
    return (
      <div className="setup-scan-notice" role="status" aria-live="polite">
        <div className="setup-scan-notice-row">
          <span>{sentence}</span>
          {toggle}
          {action}
        </div>
        {!single && open && (
          <ul
            id={listId}
            className="setup-scan-notice-list list-disc rounded-lg border border-border bg-field py-2 pl-7 pr-3.5 text-left text-[12px] leading-relaxed text-foreground"
          >
            {names.map((name, index) => (
              <li key={`${index}-${name}`} className="break-words">{name}</li>
            ))}
          </ul>
        )}
      </div>
    );
  }

  return (
    <div
      role="status"
      aria-live="polite"
      className="flex flex-col gap-1.5 rounded-lg border border-border bg-field px-3.5 py-2.5 text-left text-[12px] leading-relaxed text-foreground"
    >
      {mode === 'scan' && single ? (
        <div className="flex flex-col gap-0.5">
          <span className="break-words font-semibold text-foreground">{names[0]}</span>
          <span>{sentence}</span>
        </div>
      ) : (
        <p>{sentence}</p>
      )}
      {shellSentence && <p>{shellSentence}</p>}
      {toggle}
      {!single && open && (
        <ul
          id={listId}
          className="flex list-disc flex-col gap-1 border-t border-border/70 pt-2 pl-4 text-[12px] leading-relaxed text-foreground"
        >
          {names.map((name, index) => (
            <li key={`${index}-${name}`} className="break-words">{name}</li>
          ))}
        </ul>
      )}
    </div>
  );
};

/**
 * What setup's take-over is doing, and what it landed.
 *
 * It reports rather than promises: the running line names the batch that is in
 * flight, and the finished line names what the refreshed scan proves was taken
 * over plus whatever is still there to come back to. Neither claims anything
 * about rollback, copies or untouched connections — the apply owns those facts,
 * and this screen is not where they are decided.
 */
const MigrationReport: React.FC<{
  phase: SetupPhase;
  completed: number;
  remaining: number;
  silentProjects: readonly string[];
  shellKept: boolean;
  onContinue: () => void;
  onDone: () => void;
}> = ({ phase, completed, remaining, silentProjects, shellKept, onContinue, onDone }) => {
  const { t } = useTranslation();
  const running = phase.kind === 'applying';
  return (
    <div className="flex flex-col gap-5">
      <div className="flex flex-col items-center gap-3.5 py-6 text-center" role="status" aria-live="polite">
        <span className="flex size-8 shrink-0 items-center justify-center">
          {running
            ? <Loader2 className="model-hub-ink-mint size-8 animate-spin" />
            : <CheckCircle2 className="model-hub-ink-mint size-8" />}
        </span>
        <span className="text-[17px] font-semibold text-foreground">
          {running
            ? t('onboarding.import.progress', { count: phase.count })
            : t('onboarding.import.done', { count: completed })}
        </span>
        <span className="text-[12px] leading-relaxed text-muted">
          {t(running ? 'onboarding.import.progressDetail' : 'onboarding.import.doneDetail')}
        </span>
        {!running && remaining > 0 && (
          <span className="text-[12px] leading-relaxed text-muted">
            {t('onboarding.import.remaining', { count: remaining })}
          </span>
        )}
      </div>
      {!running && silentProjects.length > 0 && (
        <SilentProjectsNotice projects={silentProjects} shellKept={shellKept} />
      )}
      {!running && (
        <div className="flex items-center justify-end gap-2 border-t border-border pt-4">
          {remaining > 0 && (
            <Button variant="outline" size="sm" className="h-10 sm:h-9" onClick={onContinue}>
              {t('onboarding.import.remainingAction')}
            </Button>
          )}
          <Button variant="brand" size="sm" className="h-10 sm:h-9" onClick={onDone}>
            {t('onboarding.import.done')}
          </Button>
        </div>
      )}
    </div>
  );
};

export type MigrationDialogScope = 'settings' | 'setup';

/** The chrome each entry point wears. The rows, the consent groups and the
 *  apply call underneath are the same surface in both: only the words around
 *  them, and setup's progress/done phases, differ. */
const SCOPE_COPY = {
  settings: {
    title: 'settings.models.migration.title',
    description: 'settings.models.migration.subtitle',
    cancel: 'settings.models.migration.later',
    confirm: 'settings.models.migration.apply',
    confirming: 'settings.models.migration.applying',
  },
  setup: {
    title: 'onboarding.import.title',
    description: 'onboarding.import.description',
    cancel: 'onboarding.import.notNow',
    confirm: 'onboarding.import.confirm',
    confirming: 'settings.models.migration.applying',
  },
} as const satisfies Record<MigrationDialogScope, Record<string, TranslationKey>>;

/** Where setup's dialog is in its own take-over: choosing, running, or reporting
 *  what landed. Settings has no phases — it closes on success, as it always
 *  has. */
type SetupPhase = { kind: 'select' } | { kind: 'applying'; count: number } | { kind: 'done' };

export const MigrationDialog: React.FC<{
  open: boolean;
  onClose: () => void;
  onDecline?: () => void;
  /** Fired after a successful apply so callers can refresh sources/agents. */
  onApplied?: (applied: number, silentProjects?: string[]) => void;
  /** Scopes the entry point, then includes every native row and required
   *  backend so shared-file custody and blockers remain explicit. */
  eligible?: (item: MigrationItem) => boolean;
  /** Which of the rows in view this entry point may actually take over. One in view
   *  that fails it blocks its group — the server migrates a backend whole — so it
   *  stays visible, with its blocker, rather than riding along in someone else's
   *  batch. Omitted means every row the scan proposes importing, which is Settings. */
  takeable?: (item: MigrationItem) => boolean;
  /** Which entry point this is. `settings` is the shipped surface and renders
   *  exactly as it always has. */
  scope?: MigrationDialogScope;
  /** Passing `value` makes the dialog controlled: the caller owns the scan and
   *  the selection, and the dialog neither scans nor remembers. Setup does this
   *  because its screen already holds both (C2). */
  value?: MigrationSelection;
  onChange?: (next: MigrationSelection) => void;
  /**
   * Whether the host still admits the write this dialog would send.
   *
   * Defaults to true, which is Settings: a host that never withdraws permission never
   * passes it. Setup does withdraw it — the engine it would migrate into can stop, or
   * the read that said it was serving can fail, while this is open — and then the
   * take-over is what has to refuse. Refusing is all it does: the scan, the selection
   * and what already landed stay on screen to be read and cancelled, because closing
   * the dialog is not the same answer as declining to write and would take the report
   * with it. A batch already sent keeps its own outcome.
   */
  writable?: boolean;
}> = ({
  open,
  onClose,
  onDecline,
  onApplied,
  eligible,
  takeable,
  scope = 'settings',
  value,
  onChange,
  writable = true,
}) => {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const copy = SCOPE_COPY[scope];
  const controlled = value !== undefined;

  const [ownItems, setOwnItems] = React.useState<MigrationItem[]>([]);
  const [ownSilentProjects, setOwnSilentProjects] = React.useState<string[]>([]);
  const [ownLoading, setOwnLoading] = React.useState(true);
  const [applying, setApplying] = React.useState(false);
  const [phase, setPhase] = React.useState<SetupPhase>({ kind: 'select' });
  /** Why the last batch was refused, shown beside the selection it is retried from. */
  const [applyError, setApplyError] = React.useState<TranslationKey | null>(null);
  /** Consent to also delete the copied API keys natively. Subscription logins
   *  always move: a rotating refresh token cannot have two owners. */
  const [cleanApiKeys, setCleanApiKeys] = React.useState(false);
  /** Everything this dialog session has taken over, across re-entries. */
  const [completed, setCompleted] = React.useState(0);
  /** Projects left out by the last successful import because their folder did not answer. */
  const [appliedSilentProjects, setAppliedSilentProjects] = React.useState<string[]>([]);
  /** Whether the last import left a shell startup line in place for a silent project. */
  const [appliedShellKept, setAppliedShellKept] = React.useState(false);
  /** In Settings scope, keep the dialog open after apply when silent projects were left out
   *  so the user reads the notice and closes it themselves. */
  const [settingsDone, setSettingsDone] = React.useState(false);
  const aliveRef = React.useRef(true);
  React.useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  React.useEffect(() => {
    if (!open) return;
    setPhase({ kind: 'select' });
    setCompleted(0);
    setCleanApiKeys(false);
    setApplyError(null);
    setAppliedSilentProjects([]);
    setAppliedShellKept(false);
    setSettingsDone(false);
  }, [open]);

  React.useEffect(() => {
    if (!open || controlled) return;
    let cancelled = false;
    setOwnLoading(true);
    // Drop any rows from a prior scan so a failed rescan can't display — or
    // submit — stale migration ids.
    setOwnItems([]);
    setOwnSilentProjects([]);
    modelsApi
      .scanMigration()
      .then((scan) => {
        if (cancelled) return;
        setOwnItems(scan.items);
        setOwnSilentProjects((scan.silent_projects ?? []).map((name) => name.trim()).filter(Boolean));
        setOwnLoading(false);
      })
      .catch(() => {
        if (cancelled) return;
        setOwnLoading(false);
        showToast(t('settings.models.migration.scanFailed') as string, 'error');
      });
    return () => {
      cancelled = true;
    };
  }, [open, controlled, showToast, t]);

  const items = controlled ? (value.scan?.items ?? []) : ownItems;
  const scanSilentProjects = controlled
    ? (value.scan?.silent_projects ?? []).map((name) => name.trim()).filter(Boolean)
    : ownSilentProjects;
  const loading = controlled ? value.scan === null : ownLoading;
  const scopePredicate = eligible ?? DEFAULT_SCOPE;
  const grouped = groupMigrationCandidates(items, scopePredicate, takeable);
  // Uncontrolled selection lives on the rows, as it always has. A controlled
  // caller names backends instead, and a backend it named that this scope
  // cannot consent to selects nothing.
  const selectedBackends = new Set(
    grouped
      .filter((group) => (
        groupSelectable(group)
        && (controlled
          ? value.selectedBackends.includes(group.backend)
          : group.linkedImportRows.every((item) => item.selected))
      ))
      .map((group) => group.backend),
  );
  const toggle = (backend: AgentBackend) => {
    // A batch in flight — or already applied in Settings while showing silent
    // projects — owns its selection, like every other control here.
    if (applying || settingsDone) return;
    const group = grouped.find((item) => item.backend === backend);
    if (!group || !groupSelectable(group)) return;
    // The reason explained the batch that was refused, not the one now selected.
    setApplyError(null);
    if (controlled) {
      // Toggling any member selects or deselects the whole linked group.
      const next = new Set(value.selectedBackends);
      const on = selectedBackends.has(backend);
      for (const linked of group.required) {
        if (on) next.delete(linked);
        else next.add(linked);
      }
      onChange?.({ scan: value.scan, selectedBackends: [...next] });
      return;
    }
    setOwnItems((prev) => {
      const selected = group.linkedImportRows.every((item) => item.selected);
      return prev.map((item) => (
        group.required.has(item.backend) && isImportable(item)
          ? { ...item, selected: !selected }
          : item
      ));
    });
  };
  const appliable = appliableItems(items, selectedBackends);
  const selectedCount = appliable.length;
  const selectsApiKeys = appliable.some((item) => item.may_hold_api_key ?? item.kind !== 'oauth_native');
  /** What a re-entry would still find, once a batch has landed. */
  const remaining = grouped.filter(groupSelectable)
    .reduce((total, group) => total + group.importRows.length, 0);

  const apply = async () => {
    // Read here, not captured at mount: permission is whatever it is at the moment the
    // batch would be sent. The disabled button says the same thing, and this is what
    // makes it true for a press the button did not gate — a keyboard activation that
    // raced the render, or a caller invoking the confirm path some other way.
    if (!writable || applying || settingsDone || selectedCount === 0) return;
    setApplying(true);
    setApplyError(null);
    if (scope === 'setup') setPhase({ kind: 'applying', count: selectedCount });
    try {
      const ids = appliable.map((i) => i.id);
      const result = await modelsApi.applyMigration(ids, selectsApiKeys && cleanApiKeys);
      if (!aliveRef.current) return;
      const silentProjects = (result.silent_projects ?? []).map((name) => name.trim()).filter(Boolean);
      const shellKept = silentProjects.length > 0 && result.shell_kept === true;
      showToast(t('settings.models.migration.applied', { count: result.applied }) as string, 'success');
      setCompleted((prior) => prior + result.applied);
      setAppliedSilentProjects(silentProjects);
      setAppliedShellKept(shellKept);
      if (silentProjects.length > 0) onApplied?.(result.applied, silentProjects);
      else onApplied?.(result.applied);
      // Setup reports what landed and what is left rather than vanishing; the
      // caller's refreshed scan is what the remainder is counted from. Settings
      // closes on success as before unless silent projects were left out, in
      // which case it stays open so the user reads which ones and closes it.
      if (scope === 'setup') {
        setPhase({ kind: 'done' });
      } else if (silentProjects.length > 0) {
        setSettingsDone(true);
      } else {
        onClose();
      }
    } catch (error) {
      if (aliveRef.current) {
        // The selection is left exactly as it was: a failed batch is retried
        // from the same rows, not rebuilt.
        if (scope === 'setup') setPhase({ kind: 'select' });
        const code = apiFailure(error)?.code;
        const key =
          MIGRATION_ERROR_KEYS[code ?? ''] ??
          'settings.models.migration.applyFailed';
        if (code === 'migration_credentials_invalid') {
          // The dialog closes, so the reason outlives it as a toast.
          showToast(t(key) as string, 'error');
          onApplied?.(0);
          onClose();
        } else {
          setApplyError(key);
        }
      }
    } finally {
      if (aliveRef.current) setApplying(false);
    }
  };

  const reporting = scope === 'setup' && phase.kind !== 'select';
  const showPreImportSilent = scope !== 'setup' && !settingsDone && scanSilentProjects.length > 0;
  const showPostImportSilent = settingsDone && appliedSilentProjects.length > 0;
  const decline = () => {
    onDecline?.();
    onClose();
  };

  return (
    <Dialog open={open} onOpenChange={(v) => !v && !applying && (phase.kind === 'select' && !settingsDone ? decline() : onClose())}>
      <DialogContent className="max-w-[640px] gap-5">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-3 text-[18px] font-bold">
            <span className="flex size-10 shrink-0 items-center justify-center rounded-[12px] bg-mint-soft">
              <ArrowDownToLine className="model-hub-ink-mint size-5" />
            </span>
            {t(copy.title)}
          </DialogTitle>
          <DialogDescription className="flex items-center gap-1.5 sm:pl-[52px]">
            <span>{t(copy.description)}</span>
            {/* What an import does with each kind of sign-in, for whoever wants to know before agreeing. */}
            {scope === 'settings' && <ModelHubInfoHint label={t('settings.models.migration.detailsLabel') as string} content={t('settings.models.migration.details')} />}
          </DialogDescription>
        </DialogHeader>

        {reporting ? (
          <MigrationReport
            phase={phase}
            completed={completed}
            remaining={remaining}
            silentProjects={appliedSilentProjects}
            shellKept={appliedShellKept}
            onContinue={() => {
              setAppliedSilentProjects([]);
              setAppliedShellKept(false);
              setPhase({ kind: 'select' });
            }}
            onDone={onClose}
          />
        ) : loading ? (
          <div className="py-8 text-center text-[13px] text-muted">{t('common.loading')}</div>
        ) : grouped.length === 0 ? (
          showPreImportSilent ? (
            <SilentProjectsNotice mode="scan" projects={scanSilentProjects} />
          ) : (
            <div className="py-8 text-center text-[13px] text-muted">{t('settings.models.migration.empty')}</div>
          )
        ) : (
          <div className="flex flex-col gap-4">
            {scope === 'setup' && (
              <p className="text-[12px] leading-relaxed text-muted">{t('onboarding.import.scopeNote')}</p>
            )}
            {grouped.map((group) => (
              <div key={group.backend} className="flex flex-col gap-2">
                <span className="px-1 font-mono text-[11px] font-semibold uppercase tracking-normal text-muted">
                  {getBackendUiMeta(group.backend).label}
                </span>
                {group.required.size > 1 && (
                  <p className="px-1 text-[12px] leading-relaxed text-muted">
                    {t('settings.models.migration.sharedFiles', {
                      backends: BACKEND_ORDER
                        .filter((backend) => group.required.has(backend))
                        .map((backend) => getBackendUiMeta(backend).label)
                        .join(', '),
                    })}
                  </p>
                )}
                {group.blocked && (
                  <div
                    role="status"
                    className="rounded-lg border border-gold/40 bg-gold/[0.08] px-3 py-2 text-[12px] leading-relaxed text-foreground"
                  >
                    <ul className="flex flex-col gap-2">
                      {blockedMessages(t, group.blockedRows).map(({ key, source, message }) => (
                        <li key={key} className="flex flex-col gap-0.5">
                          <span className="break-all font-mono">{source}</span>
                          <span>{message}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {group.rows.map((item) => (
                  <ItemRow
                    key={item.id}
                    item={item}
                    checked={!group.blocked && selectedBackends.has(group.backend)}
                    selectable={!applying && !settingsDone && !group.blocked && isImportable(item)}
                    onToggle={() => toggle(group.backend)}
                  />
                ))}
              </div>
            ))}
            {selectsApiKeys && (
              <div className="flex items-start gap-3 rounded-xl border border-edge px-3.5 py-3 shadow-elevation-0">
                <Checkbox
                  checked={cleanApiKeys}
                  onCheckedChange={(checked) => {
                    setCleanApiKeys(checked);
                    setApplyError(null);
                  }}
                  disabled={applying || settingsDone}
                  label={t('settings.models.migration.cleanApiKeys') as string}
                  className="mt-px"
                />
                <div className="flex min-w-0 flex-col gap-0.5">
                  <span className="text-[14px] font-semibold text-foreground">{t('settings.models.migration.cleanApiKeys')}</span>
                  <span className="text-[12px] leading-relaxed text-muted">{t('settings.models.migration.cleanApiKeysHint')}</span>
                </div>
              </div>
            )}
            {!settingsDone && (
              <p className="px-1 text-[12px] leading-relaxed text-muted">{t('settings.models.migration.interruptNotice')}</p>
            )}
            {applyError && (
              <p role="alert" className="px-1 text-[12px] font-semibold leading-relaxed text-destructive-ink">{t(applyError)}</p>
            )}
            {showPreImportSilent && (
              <SilentProjectsNotice mode="scan" projects={scanSilentProjects} />
            )}
            {showPostImportSilent && (
              <SilentProjectsNotice projects={appliedSilentProjects} shellKept={appliedShellKept} />
            )}
          </div>
        )}

        {!reporting && (
          <div className="flex items-center justify-end gap-2 border-t border-border pt-4">
            {settingsDone ? (
              <Button variant="brand" size="sm" className="h-10 sm:h-9" onClick={onClose}>
                {t('common.close')}
              </Button>
            ) : (
              <>
                <Button variant="outline" size="sm" className="h-10 sm:h-9" onClick={decline} disabled={applying}>
                  {t(copy.cancel)}
                </Button>
                <Button variant="brand" size="sm" className="h-10 sm:h-9" onClick={() => void apply()} disabled={!writable || selectedCount === 0 || applying}>
                  {applying ? <Loader2 className="size-4 animate-spin" /> : <ArrowDownToLine className="size-4" />}
                  {t(applying ? copy.confirming : copy.confirm)}
                </Button>
              </>
            )}
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
};
