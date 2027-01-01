// Setup's second screen: where models come from, and the one picture that explains
// why that question has a single answer.
//
// The screen is a diagram, not a form. Providers at the top, the gateway in the
// middle, the assistants at the bottom, wired together — so "add a key once and every
// assistant can use it" is something you SEE before you read it. Everything on the
// stage is therefore derived from one scan and one source list; two reads of the same
// machine would let the cards, the sentence and the button disagree about it.
//
// What this file owns is composition and lifecycle. It owns no migration semantics
// (the shipped takeover does), no install-and-start sequence (`runtimeLifecycle` does),
// no adoption sequence (`gatewayAdoption` does), no credential write (the add dialog
// does), no derivation (`providerStage.ts` does) and no primary button (the shell does,
// through `onActionChange` and `activate`). Ordering those two runtime sequences is
// composition, and therefore is this file's: the engine has to be up whether or not
// there is an assistant to adopt.
import * as React from 'react';
import { useTranslation } from 'react-i18next';

import { clearMigrationDismissed, isMigrationDismissed, writeMigrationDismissed } from '@/lib/modelHubMigrationDismiss';
import { Button } from '@/components/ui/button';
import {
  createAgentCollectionReadAuthority,
  createSourceCollectionReadAuthority,
  type CollectionReadAuthority,
} from '@/components/settings/models/collectionReadAuthority';
import { resumeGatewayAdoption, type GatewayAdoptionFailure } from '@/components/settings/models/gatewayAdoption';
import { MigrationDialog, SilentProjectsNotice } from '@/components/settings/models/MigrationDialog';
import { requiredBackends } from '@/components/settings/models/migrationGrouping';
import { isImportableKey } from '@/components/settings/models/migrationScan';
import type { GuardPlan } from '@/components/settings/models/GuardImpact';
import { confirmGuardPlan, sendAgreed, unansweredRefusal } from '@/components/settings/models/guardedWrite';
import { apiFailure, modelsApi, type SourceCreated } from '@/components/settings/models/modelsApi';
import { foldRegionRead, readyRegion } from '@/components/settings/models/regionRead';
import {
  installAndStartStep,
  pollRuntimeStatus,
  resumeInstallAndStartRuntime,
  runtimeDownloadFailureCause,
  runtimeIsRunning,
  runtimeNeedsDownload,
} from '@/components/settings/models/runtimeLifecycle';
import type {
  AgentBackend,
  AgentSupply,
  RuntimeDependency,
  RuntimeDownloadFailureCause,
  RuntimeDownloadProgress,
  Source,
} from '@/components/settings/models/types';

import { useOnboardingMotion } from '../motion';
import {
  setupCanAttemptInstall,
  setupHubAdmitsApiKey,
  setupHubPendingInstall,
  setupNavigationReady,
  type SetupScreenHandle,
  type SetupScreenProps,
} from '../setupFlow';
import { AddSourceDialog } from './AddSourceDialog';
import { DestinationRow } from './DestinationRow';
import { GatewayCard, type GatewayPhase } from './GatewayCard';
import { AddMoreCard, ProviderCard } from './ProviderCard';
import { SourceKeyDialog } from './SourceKeyDialog';
import { SupplyWires } from './SupplyWires';
import {
  addedThroughMoreCount,
  adoptionBackend,
  byCheckAttention,
  defaultSelection,
  offeredImportKeys,
  gatewayEvidenceSettled,
  gatewayIntent,
  isSilentFolderScanError,
  nothingPassed,
  pendingImportRows,
  providerAction,
  providerSetupAction,
  providerSlots,
  providerSummary,
  reconcileSelection,
  scanHasSilentFolder,
  scanSilentProjects,
  slotSelected,
  sourceCheckFailure,
  sourceCheckKey,
  sourceNeedsCheck,
  stagedSource,
  suppliedModelCount,
  toggleSlotSelection,
  unlistedDetected,
  usableSource,
  type ProviderSlot,
  type SourceCheck,
} from './providerStage';

// The tier tokens this screen is measured in, and the shell classes it renders
// (`.onboarding-setup`, `.onboarding-stage`, `.onboarding-heading`), are declared
// there. Today the Wizard always mounts an earlier step that imports it, so the
// dependency is satisfied by accident; a screen reached first — a handoff, a
// deep link — would render untiered without this line.
import '../onboarding.css';
import '../onboarding-providers.css';

/** A resume attempt this screen started. `step` is the step currently being attempted:
 *  it opens on what the authoritative read called for and follows the lifecycle
 *  helper's own report across the install/start boundary. */
type GatewayRun =
  /** Nothing outstanding: either nothing has been attempted for the current
   *  authorization, or one is about to be armed for it. */
  | { kind: 'idle' }
  | { kind: 'running'; step: 'install' | 'start'; downloadProgress: RuntimeDownloadProgress | null }
  /**
   * Every step reported success, and the read this screen asked for on the strength
   * of that is outstanding. Kept apart from `idle` because success is not a claim
   * that the engine is ready — only the shell's read says that — and `against` is
   * the evidence the request was made on, so the answer can be told apart from the
   * stale read the attempt itself ran against. It is a waiting room: the answer
   * turns it into one of the states above or below.
   */
  | { kind: 'settled'; against: GatewayEvidence }
  /** A dead end with a Retry beside it. `step` names the step that failed where one
   *  did, and is `null` where none did — every step reported success and the machine
   *  the shell then read still asks to be resumed. There is nothing to name there,
   *  and naming one would be a report of a failure that did not happen. */
  | { kind: 'failed'; step: GatewayAdoptionFailure['step'] | null; downloadFailureCause: RuntimeDownloadFailureCause | null };

/** Everything the shell hands down that decides whether an attempt is authorized at
 *  all: the runtime read and the two configuration facts beside it. A retry holds the
 *  set it was pressed against, and is answered when any part of it is replaced. */
type GatewayEvidence = Pick<SetupScreenProps, 'runtimeRead' | 'gatewayEnabled' | 'capability'>;

/**
 * Whether the shell has ANSWERED a read this screen asked for.
 *
 * Two things have to be true, and they are different things. The evidence must have
 * moved off what the request was made against — the only read a request can see is
 * the one it was made from, so that read is never its answer. And what replaced it
 * must be an answer at all: the shell reports a read STARTING before it reports what
 * it found — `refreshing` over the old value, a configuration back to 「pending」 —
 * and treating one of those as the reply loses the request the person is waiting on.
 */
const gatewayReadAnswered = (against: GatewayEvidence | null, now: GatewayEvidence): boolean =>
  (against === null
    || against.runtimeRead !== now.runtimeRead
    || against.gatewayEnabled !== now.gatewayEnabled
    || against.capability !== now.capability)
  && gatewayEvidenceSettled(now);

/**
 * An observation as a VALUE, rather than as the object that carried it.
 *
 * What a supply read is taken against is the machine that will answer it, and these
 * are the facts that decide whether it can: whether it is up, whether it is the
 * runtime it claims to be, which build is installed, and whether one may exist on
 * this host at all. A shell that hands down an equal read it rebuilt — a refresh
 * that confirmed nothing changed, a parent that re-created its props — has observed
 * nothing new, so taking the carrier's identity for the observation would restart
 * the read on every render that produced one.
 */
const observationOf = (runtime: RuntimeDependency | null): string => (runtime === null
  ? 'none'
  : [
    runtime.status.health,
    runtime.status.verified,
    runtime.status.installed_version ?? '',
    runtime.manifest.resolution,
  ].join(':'));

/** Enumeration joined with the separator the active language punctuates lists with
 *  (`, ` in English, `、` in Chinese), which `Intl.ListFormat`'s unit style drops
 *  entirely for zh. */
const formatNames = (names: readonly string[], separator: string): string =>
  names.join(separator);

/**
 * C4 names one owner for every setup supply read, so the shell may hand this screen
 * the authority it shares with the completion gate. Optional because a screen mounted
 * on its own is still a screen: it then owns one for its own life, which is what the
 * shipped behaviour already was.
 */
export type ProvidersScreenProps = SetupScreenProps & {
  agentReads?: CollectionReadAuthority<AgentSupply[]>;
  /** Publish a fresh runtime snapshot observed by background status polling back to
   *  the shell so the shared runtime region updates without reloading `/api/config`. */
  onRuntimeObserved?: (runtime: RuntimeDependency) => void;
  /**
   * Finish setup now, without a provider: the way out for someone who has no
   * subscription or key yet. The Wizard owns what finishing means; absent, the
   * screen offers no way out (a host that is not the setup journey).
   */
  onLater?: () => void;
  /** The finish `onLater` started is still being written. */
  laterPending?: boolean;
};

export const ProvidersScreen = React.forwardRef<SetupScreenHandle, ProvidersScreenProps>(
  function ProvidersScreen({
    active,
    capability,
    gatewayEnabled,
    runtimeRead,
    onRetrySetup,
    onRuntimeObserved,
    flowState,
    setFlowState,
    onActionChange,
    onNavigate,
    agentReads: sharedAgentReads,
    onLater,
    laterPending = false,
  }, ref) {
    const { t } = useTranslation();
    const motion = useOnboardingMotion();
    const attachMotion = motion.ref;

    // The stage is held as an ELEMENT, not a ref: `SupplyWires` measures inside it and
    // a ref object would still be empty when the children first lay out.
    const [stage, setStage] = React.useState<HTMLElement | null>(null);
    const attachStage = React.useCallback((element: HTMLDivElement | null) => {
      setStage(element);
      attachMotion(element);
    }, [attachMotion]);

    // One owner per collection, for the whole life of the screen: the add dialog
    // settles an unknown write against the same generation this screen reads.
    const [sourceReads] = React.useState(createSourceCollectionReadAuthority);
    const [ownAgentReads] = React.useState(createAgentCollectionReadAuthority);
    const agentReads = sharedAgentReads ?? ownAgentReads;

    const [sources, setSources] = React.useState<Source[]>([]);
    // Whether the list above is an answer. It starts as neither empty nor absent but
    // unknown, because that is what it is before the first read lands. It tracks the
    // SOURCE read alone: a scan that failed says nothing about whether a credential
    // exists, and only this read can answer that.
    const [sourceRead, setSourceRead] = React.useState<'reading' | 'unreadable' | 'read'>('reading');
    const [scanFailed, setScanFailed] = React.useState(false);
    const [scanSilent, setScanSilent] = React.useState(false);
    // True only when a 409 scan could read nothing at all; partial scans with a
    // silent project still expose answering offers and keep the person's ticks.
    const [scanSuppressed, setScanSuppressed] = React.useState(false);
    const [appliedSilentProjects, setAppliedSilentProjects] = React.useState<string[]>([]);
    const [manualScanBusy, setManualScanBusy] = React.useState(false);
    // The sentence is about the picture, which either read can leave incomplete.
    // A temporarily silent project folder wears its own quiet line and retry, not the red error.
    const supplyFailed = sourceRead === 'unreadable' || scanFailed;
    const [supplyToken, setSupplyToken] = React.useState(0);
    const [scanToken, setScanToken] = React.useState(0);
    const scanInFlightRef = React.useRef(false);
    const scanSilentRef = React.useRef(false);
    scanSilentRef.current = scanSilent;
    const scanSuppressedRef = React.useRef(false);
    scanSuppressedRef.current = scanSuppressed;
    const [gatewayRun, setGatewayRun] = React.useState<GatewayRun>({ kind: 'idle' });
    const [gatewayToken, setGatewayToken] = React.useState(0);
    // Latest runtime snapshot observed via passive status polling while waiting for
    // a background fetch or retry to bring the engine up. Cleared whenever the shell
    // hands down a new `runtimeRead` prop so the shell remains authoritative.
    const [observedRuntime, setObservedRuntime] = React.useState<{
      forRead: SetupScreenProps['runtimeRead'];
      runtime: RuntimeDependency;
    } | null>(null);
    const activeObservedRuntime = observedRuntime?.forRead === runtimeRead
      ? observedRuntime.runtime
      : null;
    const effectiveRuntimeRead = activeObservedRuntime !== null
      ? readyRegion(activeObservedRuntime)
      : runtimeRead;
    const [addDialog, setAddDialog] = React.useState<{ more: boolean; vendor: string | null } | null>(null);
    const [importOpen, setImportOpen] = React.useState(false);
    const [importFailed, setImportFailed] = React.useState(false);
    const [verifying, setVerifying] = React.useState(false);
    // What setup's free check found for each key on the stage, by source and key
    // generation. Held by the screen, not the server: the server keeps only whether a
    // listing failed, and the card has to say whether the provider refused the key.
    const [checks, setChecks] = React.useState<ReadonlyMap<string, SourceCheck>>(() => new Map());
    // Every key a check was started for, so a re-render, a re-read or a revisit never
    // asks the provider the same question twice. Cleared for one key by Check again.
    const checkedRef = React.useRef(new Set<string>());
    const [editing, setEditing] = React.useState<string | null>(null);

    const selection = flowState.providerSelection;
    const ready = setupNavigationReady(capability, gatewayEnabled);
    const intent = gatewayIntent({ capability, gatewayEnabled, runtimeRead: effectiveRuntimeRead });

    // One scan view across slots, the Add dialog's Detected list, pending import
    // rows, and the summary: only a 409 scan (nothing at all could be read) hides
    // detected offers while keeping the last scan's selection intact to restore on
    // recovery. A partial scan with a silent project keeps answering offers live.
    const shownScan = scanSuppressed ? null : selection.scan;
    const shownSelected = scanSuppressed ? [] : selection.selectedBackends;

    // One card per provider, and every key behind it is checked: the card stands for
    // the key that needs the person, so pressing it opens that key.
    const slots = React.useMemo(
      () => providerSlots({ sources: byCheckAttention(sources, checks), scan: shownScan }),
      [sources, checks, shownScan],
    );
    const detected = React.useMemo(
      () => unlistedDetected({ sources, scan: shownScan }),
      [sources, shownScan],
    );
    // Against the Hub's own inventory: a key it is already supplying is not a batch
    // this screen should ask for, and the action continues instead of opening a review
    // of work that is done.
    const pending = React.useMemo(
      () => (scanSuppressed ? [] : pendingImportRows(selection)),
      [scanSuppressed, selection],
    );
    // ── Supply ──────────────────────────────────────────────────────────────

    // Whether the server's own row defaults have been honoured yet. A scan is nulled
    // again once a batch lands, so 「no scan held」 alone cannot answer this: it is
    // also true for the rescan that follows an import, whose consent has just been
    // spent on purpose and must not come back ticked.
    const seededSelectionRef = React.useRef(false);
    /**
     * Which request the answer on screen belongs to, or `null` while none does.
     *
     * A read with no answer yet, and a retry someone asked for, both mean the screen
     * is back to not knowing — that is what `reading` says and both have to say it. A
     * refresh a NEW OBSERVATION started is neither: the inventory it describes has not
     * been contradicted, so the answer in hand is still the best thing known about it,
     * and retracting it would take the action away for exactly as long as that refresh
     * runs. The same reason the shell holds a stale runtime region through a refresh
     * rather than falling back to `loading`.
     *
     * The window that costs is not a matter of patience. The observation that starts
     * the refresh is the same one that makes the action pressable — `hubAdmitted` needs
     * the runtime read this screen is re-reading against — so the two land one commit
     * apart: Continue turns pressable, and the effect that runs straight after takes it
     * back. A press that arrives in between reaches `activate` with the screen already
     * 「checking」 and is dropped, and nothing re-issues it. Holding the answer through
     * the refresh is what stops that commit from existing, rather than narrowing it.
     */
    const answeredRef = React.useRef<number | null>(null);
    // Retained screens must re-establish supply on each visit. Reset on both
    // transitions: a write can finish its readback while this screen is hidden.
    React.useLayoutEffect(() => {
      answeredRef.current = null;
      setSourceRead('reading');
    }, [active]);
    /**
     * The runtime observation this screen's supply read is taken against.
     *
     * A supply read is answered by the controller, and D11 is what makes the controller
     * answerable. On a machine whose controller was merely stopped, the read taken on
     * arrival can fail for that reason alone — and nothing would ever come back for it,
     * because the sequence that fixes it publishes into the shell's runtime region, not
     * into this screen. The observation is therefore part of what the read is taken
     * against: one current read per observation. It adds no owner, no timer and no
     * second bootstrap, and a read that fails AFTER establishment is still the explicit
     * Retry it always was, because nothing new has been observed since.
     *
     * Held as the observation's own value — see `observationOf` — so it changes when a
     * genuinely new one lands and not when the shell merely re-reports the one already
     * standing. That is also how coming back to this screen brings current server facts
     * rather than the ones it left behind.
     */
    const currentRuntime = foldRegionRead(effectiveRuntimeRead, {
      loading: () => null,
      ready: (runtime) => runtime,
      unread: () => null,
      degraded: (stale) => stale,
    });
    const observation = observationOf(currentRuntime);
    // Own providers load independently of migration scan: a project folder that
    // hangs for 10s (409) must never delay showing the person's own keys or `+` / Continue.
    React.useEffect(() => {
      if (!active || !ready) return;
      let cancelled = false;
      // A read with no answer behind it is a read: while it is in flight the screen is
      // back to not knowing, which is what a retry means and what the action should
      // say. A refresh of an answer this screen already holds is not — see
      // `answeredRef`.
      if (answeredRef.current !== supplyToken) setSourceRead('reading');
      void (async () => {
        try {
          const read = await sourceReads.refresh();
          if (cancelled) return;
          // A stale source read is neither an answer nor a failure: a newer generation
          // superseded it, and that newer one is what will settle this.
          if (read.kind === 'current') {
            setSources(read.value);
            setSourceRead('read');
            answeredRef.current = supplyToken;
          }
        } catch {
          if (cancelled) return;
          // Nothing is held now, so the next refresh is a read with no answer behind
          // it again and says so.
          answeredRef.current = null;
          setSourceRead('unreadable');
        }
      })();
      return () => { cancelled = true; };
    }, [active, ready, observation, supplyToken, sourceReads]);

    // Migration scan runs beside the source list so a slow or silent project folder
    // never blocks the user's own providers. A 409 scan (nothing could be read)
    // leaves `providerSelection` intact so recovery restores prior ticks; a 200 scan
    // with silent projects keeps answering offers and ticks live, shows the quiet
    // non-red notice, and retries calmly every 30s while visible.
    React.useEffect(() => {
      if (!active || !ready) return;
      let cancelled = false;
      scanInFlightRef.current = true;
      void (async () => {
        try {
          const scanned = await modelsApi.scanMigration();
          if (cancelled) return;
          const hasSilent = scanHasSilentFolder(scanned);
          const silentNames = scanSilentProjects(scanned);
          setScanFailed(false);
          setScanSuppressed(false);
          setScanSilent(hasSilent);
          if (!hasSilent) {
            setAppliedSilentProjects([]);
          } else if (silentNames.length > 0) {
            setAppliedSilentProjects((previous) => previous.filter((name) => silentNames.includes(name)));
          }
          // Read outside the updater and written after it: an updater has to be pure,
          // and one that flips this on its first call answers its own question
          // differently on the second.
          const first = !seededSelectionRef.current;
          setFlowState((previous) => {
            // The first whole scan has no prior consent to carry, so it opens on the
            // server's own defaults — the same rows the shipped dialog opens ticked.
            // Afterwards the selection is the person's, and survives only where this
            // scan asks the same question the last one did.
            const offer = offeredImportKeys({ scan: scanned, selectedBackends: [] });
            const priorDismissed = isMigrationDismissed(offeredImportKeys(previous.providerSelection));
            const dismissed = isMigrationDismissed(offer);
            const defaults = defaultSelection(scanned).filter((backend) =>
              !offer.some((item) => requiredBackends(scanned.items, [backend]).has(item.backend)
                && isMigrationDismissed([item])));
            const selectedBackends = first && previous.providerSelection.scan === null
              ? defaults
              : priorDismissed && !dismissed && previous.providerSelection.selectedBackends.length === 0
                ? defaults
                : reconcileSelection(
                  { scan: scanned, selectedBackends: previous.providerSelection.selectedBackends },
                  previous.providerSelection.scan,
                );
            return { ...previous, providerSelection: { scan: scanned, selectedBackends } };
          });
          seededSelectionRef.current = true;
        } catch (error) {
          if (cancelled) return;
          if (isSilentFolderScanError(error)) {
            // 409 means nothing could be read at all: suppress offers without
            // discarding the last scan's ticks, and retry calmly every 30s.
            setScanFailed(false);
            setScanSuppressed(true);
            setScanSilent(true);
          } else if (scanSuppressedRef.current || scanSilentRef.current) {
            // Preserve the current silent state (including 409 suppression if active)
            // and the 30s recovery cadence across transient errors until a scan succeeds.
            setScanFailed(false);
            setScanSilent(true);
          } else {
            setScanFailed(true);
          }
        } finally {
          if (!cancelled) {
            scanInFlightRef.current = false;
            setManualScanBusy(false);
          }
        }
      })();
      return () => {
        cancelled = true;
        scanInFlightRef.current = false;
      };
    }, [active, ready, observation, supplyToken, scanToken, setFlowState]);

    // While a project folder is temporarily unreadable, re-scan calmly every 30s
    // while the page is open and in the foreground, so the quiet line clears by
    // itself once the disk or folder answers again and any recovered keys appear.
    const needsSilentRetry = scanSilent || appliedSilentProjects.length > 0;
    React.useEffect(() => {
      if (!active || !ready || !needsSilentRetry) return;
      const SCAN_RETRY_INTERVAL_MS = 30_000;
      let timer: ReturnType<typeof globalThis.setTimeout> | undefined;
      let hiddenSince: number | null = null;
      const isHidden = (): boolean =>
        typeof document !== 'undefined' && document.visibilityState === 'hidden';
      const clearTimer = () => {
        if (timer !== undefined) {
          globalThis.clearTimeout(timer);
          timer = undefined;
        }
      };
      const triggerScan = () => {
        if (!scanInFlightRef.current) {
          setScanToken((token) => token + 1);
        }
      };
      const schedule = () => {
        clearTimer();
        if (isHidden()) return;
        timer = globalThis.setTimeout(() => {
          timer = undefined;
          triggerScan();
          schedule();
        }, SCAN_RETRY_INTERVAL_MS);
      };
      const onVisibilityChange = () => {
        if (isHidden()) {
          hiddenSince = Date.now();
          clearTimer();
        } else {
          const elapsed = hiddenSince !== null ? Date.now() - hiddenSince : 0;
          hiddenSince = null;
          if (elapsed >= SCAN_RETRY_INTERVAL_MS) {
            triggerScan();
          }
          schedule();
        }
      };
      if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange);
      if (isHidden()) {
        hiddenSince = Date.now();
      } else {
        schedule();
      }
      return () => {
        clearTimer();
        if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange);
      };
    }, [active, ready, needsSilentRetry]);

    // ── Gateway ─────────────────────────────────────────────────────────────

    // Which attempt the gateway effect has already made, named by the token that
    // armed it — so it is both the guard against making it twice and the identity of
    // the live one. `gatewayToken` only ever increases, so an attempt is superseded
    // exactly when this no longer holds its token.
    //
    // One attempt per explicit retry. Not per intent change: the intent is recomputed
    // from a read the shell refreshes, and re-running on every recomputation would
    // reinstall in a loop while an install was still settling. Not per activation
    // either — an attempt outlives the screen being hidden, so re-arming on re-entry
    // could launch a second install over one still running. Coming back to a failed
    // attempt finds it on the card, with its retry.
    //
    // And nothing else supersedes one. A closure flag would be flipped by the effect's
    // cleanup, which runs when the screen is merely hidden and again on every
    // StrictMode replay — abandoning a mutation the server is still performing,
    // leaving the card stuck on 「正在安装」 and the shell's runtime read describing a
    // machine that has since changed. What supersedes an attempt is another attempt.
    const attemptedRef = React.useRef<number | null>(null);
    /** The attempt he asked for with Retry. All others this screen makes by itself. */
    const pressedRef = React.useRef<number | null>(null);

    // Held in a ref for the same reason the publication is: a shell whose callback is
    // re-created each render would otherwise re-run the effect below, re-arming an
    // attempt that is still in flight.
    const refreshRuntimeRef = React.useRef(onRetrySetup);
    refreshRuntimeRef.current = onRetrySetup;
    const runtimeObservedRef = React.useRef(onRuntimeObserved);
    runtimeObservedRef.current = onRuntimeObserved;
    const currentRuntimeRef = React.useRef<RuntimeDependency | null>(currentRuntime);
    currentRuntimeRef.current = currentRuntime;
    const runtimeReadRef = React.useRef(runtimeRead);
    runtimeReadRef.current = runtimeRead;
    const gatewayRunRef = React.useRef(gatewayRun);
    gatewayRunRef.current = gatewayRun;

    const resumeStep = intent.kind === 'resume' ? intent.step : null;
    // The snapshot the step was read from, held for the same reason the callbacks are:
    // it is a new object on every read, and depending on it would re-arm an attempt
    // that is still in flight. Captured synchronously below, before any await.
    const resumeRuntimeRef = React.useRef<RuntimeDependency | null>(null);
    resumeRuntimeRef.current = intent.kind === 'resume' ? intent.runtime : null;
    // What the shell is handing down right now, for the attempt to record its own
    // refresh request against when it completes. An attempt spans awaits, so the
    // props its closure captured are a memory of the evidence rather than the
    // evidence — and the whole point of the record is which read came after it.
    const evidenceRef = React.useRef<GatewayEvidence>({ runtimeRead, gatewayEnabled, capability });
    evidenceRef.current = { runtimeRead, gatewayEnabled, capability };

    React.useEffect(() => {
      if (!active || attemptedRef.current === gatewayToken) return;
      if (resumeStep === null) {
        pressedRef.current = null; // It runs already: what he asked for is done, and a later start is this screen's own.
        return;
      }
      const runtime = resumeRuntimeRef.current;
      if (runtime === null) return;
      attemptedRef.current = gatewayToken;
      const automatic = pressedRef.current !== gatewayToken;
      const api = { ...modelsApi, startRuntime: () => modelsApi.startRuntime({ automatic }) };
      const superseded = () => attemptedRef.current !== gatewayToken;
      setGatewayRun({
        kind: 'running',
        step: resumeStep === 'install' || runtimeNeedsDownload(runtime) ? 'install' : 'start',
        downloadProgress: runtime.status.download_progress ?? null,
      });
      void (async () => {
        try {
          // The engine first, and on its own. `resumeGatewayAdoption` is named for
          // adoption: it returns success without touching the runtime when its backend
          // is already in hub mode, and on a machine with no assistant CLI there is no
          // backend to name at all. Either exit used to leave a missing or stopped
          // engine exactly as it was — card idle, no retry beside it, Continue blocked
          // on a read that never moves, and the screen that installs assistants on the
          // far side of it.
          const started = await resumeInstallAndStartRuntime(api, runtime, (value) => {
            // Install and start are one press and two waits; the helper reports the
            // crossing, so the card can say which one it is in.
            const step = installAndStartStep(value);
            if (!superseded() && step !== 'complete') {
              setGatewayRun({
                kind: 'running',
                step: runtimeNeedsDownload(value) ? 'install' : step,
                downloadProgress: value.status.download_progress ?? null,
              });
            }
          });
          if (superseded()) return;
          if (started.failedStep !== null) {
            setGatewayRun({
              kind: 'failed',
              step: started.failedStep,
              downloadFailureCause: runtimeDownloadFailureCause(started.runtime, started.error),
            });
            // A failed install or start changed supervisor health; the shell's read
            // still describes the health it had before the attempt.
            refreshRuntimeRef.current();
            return;
          }
          // Then what there is to adopt, which may be nothing: no CLI on this machine
          // is not a gateway failure, and the engine is up either way.
          const agents = await agentReads.refresh();
          if (superseded()) return;
          const backend = agents.kind === 'current' ? adoptionBackend(agents.value) : null;
          const outcome = backend === null
            ? { ok: true as const }
            : await resumeGatewayAdoption(api, agentReads, backend);
          if (superseded()) return;
          setGatewayRun(outcome.ok
            // Recorded against the evidence standing NOW, in the same update that
            // ends the attempt: the refresh below is this screen asking a question,
            // and the read it is asking about is by definition the next one.
            ? { kind: 'settled', against: evidenceRef.current }
            : { kind: 'failed', step: outcome.failure.step, downloadFailureCause: null });
          // The engine moved; the shell's read still describes where it was. Asking
          // for that read again is what turns the card from 「正在启动」 to 「运行中」
          // and unblocks Continue — without it the attempt succeeds and the screen
          // falls back to the stale intent, which is still 'resume'.
          refreshRuntimeRef.current();
          // And an engine that just came up can answer reads that failed before it did.
          if (outcome.ok) setSupplyToken((token) => token + 1);
        } catch {
          if (!superseded()) setGatewayRun({ kind: 'failed', step: 'read', downloadFailureCause: null });
        }
      })();
    }, [active, resumeStep, gatewayToken, agentReads]);

    // A retry that is waiting for the shell to answer. The press asks for a fresh read;
    // the ANSWER re-arms the attempt, never the press — the only read a press can see is
    // the one its failure was read from, so arming on it starts the same attempt against
    // the same snapshot, ahead of the shell and on evidence already known to be stale.
    const [resumeRequested, setResumeRequested] = React.useState(false);
    const requestedAgainstRef = React.useRef<GatewayEvidence | null>(null);
    const autoStartAttemptedRef = React.useRef(false);

    const retryGateway = React.useCallback(() => {
      // One owner at a time: an attempt that has not reported still owns the engine, and
      // a second press over it is a second install or start on the same machine.
      if (gatewayRun.kind === 'running') return;
      autoStartAttemptedRef.current = false;
      requestedAgainstRef.current = { runtimeRead, gatewayEnabled, capability };
      setResumeRequested(true);
      // The shell owns the authoritative read. Asking for it is all this does.
      onRetrySetup();
    }, [gatewayRun.kind, runtimeRead, gatewayEnabled, capability, onRetrySetup]);

    React.useEffect(() => {
      if (!active || !resumeRequested) return;
      // Nothing to act on until the shell has answered the read this press asked for:
      // the same read and the same configuration it was made against is not new
      // information, and a different one that has not landed yet is not an answer
      // either. Spending the request on one loses it — the person pressed Retry, the
      // read they asked for arrives a moment later saying the engine is stopped, and
      // nothing starts it.
      if (!gatewayReadAnswered(requestedAgainstRef.current, { runtimeRead, gatewayEnabled, capability })) return;
      requestedAgainstRef.current = null;
      setResumeRequested(false);
      // Only an answer that still calls for a resume re-arms one. A configuration that
      // came back disabled ends the request instead of being overridden by it, and an
      // engine that is simply running now has nothing left to resume. Either way the
      // card goes on describing the fresh read rather than this screen's last attempt.
      if (resumeStep === null) return;
      setGatewayRun({ kind: 'idle' });
      pressedRef.current = gatewayToken + 1;
      setGatewayToken(gatewayToken + 1);
    }, [active, resumeRequested, runtimeRead, gatewayEnabled, capability, resumeStep, gatewayToken]);

    // The other half of the same rule, for the refresh an ATTEMPT asks for when it
    // finishes. The answer to that one may not re-arm anything — a machine the engine
    // keeps dying on would reinstall forever without a person ever asking — so it is
    // recorded instead: a demand still standing is a dead end, and a dead end on this
    // screen is the card with the Retry on it. Recorded rather than re-derived each
    // render, because the press that follows starts another read, and a verdict
    // recomputed from a read in flight would take its own card away mid-press.
    React.useEffect(() => {
      if (gatewayRun.kind !== 'settled') return;
      if (!gatewayReadAnswered(gatewayRun.against, { runtimeRead, gatewayEnabled, capability })) return;
      setGatewayRun(resumeStep === null
        ? { kind: 'idle' }
        : { kind: 'failed', step: null, downloadFailureCause: runtimeDownloadFailureCause(currentRuntimeRef.current) });
    }, [gatewayRun, runtimeRead, gatewayEnabled, capability, resumeStep]);

    // Supply recovers on its own, because its failures are reads: a source list or a
    // scan that could not be fetched is what breaks the sentence, and the gateway
    // neither caused that nor can fix it. Rearming an install from it would be a server
    // mutation nobody asked for.
    const retrySupply = React.useCallback(() => setSupplyToken((token) => token + 1), []);
    const retryScan = React.useCallback(() => {
      // Pressing Retry while an automatic background scan is already running joins
      // that in-flight scan and shows busy until it settles, rather than ignoring the press.
      setManualScanBusy(true);
      if (!scanInFlightRef.current) setScanToken((token) => token + 1);
    }, []);

    const liveDownloadProgress = gatewayRun.kind === 'running'
      ? gatewayRun.downloadProgress
      : (currentRuntime?.status.download_progress ?? null);
    // A non-null `download_progress` means a fetch is running on the server right now,
    // whatever `status.health` says (the startup fetch keeps `health` unchanged so turns
    // and updates do not stall on `installing`).
    const gatewayBusy = gatewayRun.kind === 'running' || liveDownloadProgress !== null;
    const gatewayPhase: GatewayPhase = liveDownloadProgress !== null
      ? 'installing'
      : gatewayRun.kind === 'running'
        ? (gatewayRun.step === 'install' ? 'installing' : 'starting')
        : intent.kind === 'running'
          ? 'running'
          : gatewayRun.kind === 'failed'
            ? 'failed'
            : intent.kind === 'unsupported'
              ? 'unsupported'
              // A read this screen could not make wears the same not-ready line and the
              // same retry as an attempt that failed. The contract asks for exactly
              // that — the runtime-unread copy with retry, never the unsupported
              // notice — and the alternative is the idle card, which says the engine is
              // fine while Continue stays disabled for a reason nothing on screen gives.
              : intent.kind === 'unreadable'
                ? 'failed'
                : 'idle';
    const gatewayDownloadFailureCause: RuntimeDownloadFailureCause | null = gatewayPhase === 'failed'
      ? ((gatewayRun.kind === 'failed' ? gatewayRun.downloadFailureCause : null)
        ?? runtimeDownloadFailureCause(currentRuntime))
      : null;
    const gatewayDownloadStopped = gatewayDownloadFailureCause !== null;

    // Passive recovery polling: when the card is waiting or red (for example after an
    // offline download stopped while the server keeps retrying in the background),
    // reuse `pollRuntimeStatus` (paused when hidden) so the card follows live progress
    // and turns ready with the primary action enabled as soon as the engine is up,
    // without a click or a reload.
    const shouldPollRuntime = active
      && ready
      && !resumeRequested
      && gatewayRun.kind !== 'running'
      && intent.kind !== 'running'
      && intent.kind !== 'unsupported'
      && currentRuntime?.enabled !== false;
    const pollIntervalMs = liveDownloadProgress !== null ? 2_000 : 5_000;
    React.useEffect(() => {
      if (!shouldPollRuntime) return undefined;
      return pollRuntimeStatus(modelsApi, (nextRuntime) => {
        setObservedRuntime({ forRead: runtimeReadRef.current, runtime: nextRuntime });
        runtimeObservedRef.current?.(nextRuntime);
        if (nextRuntime.status.download_progress != null) {
          autoStartAttemptedRef.current = false;
        }
        if (runtimeIsRunning(nextRuntime)) {
          autoStartAttemptedRef.current = false;
          setGatewayRun({ kind: 'idle' });
        } else if (
          nextRuntime.status.download_progress == null
          && nextRuntime.status.verified
          && (
            nextRuntime.status.health === 'not_started'
            || (
              nextRuntime.status.health === 'down'
              && gatewayRunRef.current.kind === 'failed'
              && gatewayRunRef.current.downloadFailureCause !== null
            )
          )
          && !autoStartAttemptedRef.current
        ) {
          autoStartAttemptedRef.current = true;
          setGatewayRun((previous) => (previous.kind === 'failed' ? { kind: 'idle' } : previous));
          setGatewayToken((token) => token + 1);
        } else if (nextRuntime.status.download_progress == null) {
          const nextCause = runtimeDownloadFailureCause(nextRuntime);
          if (nextCause !== null) {
            setGatewayRun((previous) => (previous.kind === 'failed' && previous.downloadFailureCause !== nextCause
              ? { ...previous, downloadFailureCause: nextCause }
              : previous));
          }
        }
      }, pollIntervalMs, { pauseWhenHidden: true });
    }, [shouldPollRuntime, pollIntervalMs]);

    // ── Write admission ─────────────────────────────────────────────────────

    // One rule for every control that can start a write, wherever it is drawn: the
    // cards, the footer and the dialogs all admit the same thing, so a
    // control that is drawn somewhere else cannot admit what the footer refuses.
    //
    // Four separate facts, and a write needs all of them. What the machine's HEALTH is
    // (`intent.kind === 'running'`, the authoritative read rather than this screen's
    // attempt). Whether this flow is admitted to use the Hub at all (`ready`, the same
    // prerequisite C4 gates the next screen on). Whether this screen is the one the
    // person is on. And whether a write this screen already issued is still out.
    //
    // Health is not permission, and the card is right to say so: `gatewayIntent`
    // reports a running engine even while the configuration that admits the flow is
    // pending or off, on purpose — a truthful engine state is what the person needs to
    // read. It is not authorization to write to it, and reusing it as one is how a
    // Model Hub someone turned off still gets a source written into it.
    //
    // What this deliberately keeps is the case that looks like an exception and is
    // not: a healthy engine on a host that cannot INSTALL one is still a healthy
    // engine, and with the configuration enabled, writing to it is fine. That
    // boundary is about installing, not about writing.
    const hubAdmitted = ready && intent.kind === 'running';
    const enginePendingInstall = ready && !hubAdmitted && setupHubPendingInstall(effectiveRuntimeRead);
    const apiKeyPendingInstall = ready && !hubAdmitted && setupHubAdmitsApiKey(effectiveRuntimeRead);
    const writeAdmitted = active && hubAdmitted && !gatewayBusy && !verifying;
    // API keys do not need the engine to save, edit, remove, or list models:
    // `+` and `Add more` always open while a supported engine is downloading or
    // waiting to retry a stopped download (including disk full, while Continue
    // stays gated on `enginePendingInstall`).
    const apiKeyAdmitted = active && ready && (hubAdmitted || apiKeyPendingInstall) && !verifying;

    // The one write on this screen that installs. `apply_native_migration` ensures the
    // runtime dependency before it touches a credential, and it does so unconditionally
    // — on a host whose runtime manifest resolves to unsupported that ensure fails ahead
    // of the branch that would have reused the engine already running, so the whole
    // batch comes back 422 no matter how healthy the engine is. Offering it there is
    // offering something the server has already decided to refuse.
    //
    // It narrows nothing else. A source, a key or an OAuth authorization is a write to
    // an engine that is up, and the paragraph above is why that stays available: the
    // boundary is about installing one, and this is the only button behind which an
    // install is still waiting to happen.
    const migrationAdmitted = writeAdmitted
      && !scanSuppressed
      && setupCanAttemptInstall(capability, gatewayEnabled, effectiveRuntimeRead);

    const openAdd = React.useCallback((more: boolean, vendor: string | null) => {
      if (!apiKeyAdmitted || sourceRead !== 'read') return;
      setAddDialog({ more, vendor });
    }, [apiKeyAdmitted, sourceRead]);

    // The takeover reads the machine for itself, and can take over a credential an
    // unreadable inventory knows nothing about; an unread source list is no reason to
    // withhold it. An engine that cannot be written to is.
    const openImport = React.useCallback(() => {
      if (!writeAdmitted) return;
      setImportOpen(true);
    }, [writeAdmitted]);

    // ── The action the shell renders ────────────────────────────────────────

    // What the screen knows, not what the list happens to hold: an inventory it
    // could not read is not an empty one, and 「添加」 offered against it is how a
    // credential that already exists gets written a second time.
    const hasSource = sourceRead === 'read' && sources.some(stagedSource);

    // ── Key checks ──────────────────────────────────────────────────────────

    // Read the inventory back after this screen changed it, and settle what the
    // screen knows from that read. A readback can supersede a read the supply effect
    // still has out, whose answer is then dropped as stale — so it has to settle the
    // readiness that read would have, or the action waits on an answer never coming.
    const readBack = React.useCallback(async () => {
      try {
        const read = await sourceReads.refresh();
        if (read.kind === 'current') {
          setSources(read.value);
          setSourceRead('read');
        }
      } catch {
        // A write may well have landed; what failed is the read that would show it.
        // Keeping the old list silently would report a provider that exists as one
        // that does not, so the screen says it could not read instead.
        setSourceRead('unreadable');
      }
    }, [sourceReads]);

    const dialogOpenRef = React.useRef(false);
    dialogOpenRef.current = addDialog !== null || importOpen || editing !== null;
    const activeRef = React.useRef(active);
    activeRef.current = active;
    const offlineSuspected = gatewayDownloadFailureCause === 'offline'
      || (enginePendingInstall && liveDownloadProgress === null)
      || (typeof navigator !== 'undefined' && navigator.onLine === false);
    const offlineSuspectedRef = React.useRef(offlineSuspected);
    offlineSuspectedRef.current = offlineSuspected;
    const lateRetryInFlightRef = React.useRef(new Set<string>());

    // Saving a key does not ask the provider about it, so a refused key would look
    // exactly like a working one until the next screen came up empty. Listing its
    // models is free and answers that, so every staged key nothing has answered for
    // yet is listed once, as soon as the inventory says it is there.
    //
    // `agreed` is a list change the person confirmed from the card: the listing is
    // sent again with that plan, and a refusal the plan does not cover is asked again.
    const runCheck = React.useCallback(async (
      source: Source,
      agreed: GuardPlan | null = null,
      options?: { fromLateRetry?: boolean },
    ) => {
      const key = sourceCheckKey(source);
      if (options?.fromLateRetry) {
        if (lateRetryInFlightRef.current.has(key)) return;
        lateRetryInFlightRef.current.add(key);
      } else {
        checkedRef.current.add(key);
        setChecks((previous) => new Map(previous).set(key, { kind: 'checking' }));
      }
      let result: SourceCheck;
      try {
        const refreshed = await sendAgreed(agreed !== null, agreed, (plan) =>
          modelsApi.refreshSource(source.id, plan ? confirmGuardPlan(plan) : undefined));
        result = { kind: 'connected', models: suppliedModelCount(refreshed.source) };
      } catch (error) {
        const plan = unansweredRefusal(error, agreed !== null, agreed);
        result = plan
          ? { kind: 'changed', plan }
          : sourceCheckFailure(apiFailure(error), {
            unverifiedApiKey: source.kind === 'api_key' && Boolean(source.verification_pending),
            offlineSuspected: offlineSuspectedRef.current,
          });
      } finally {
        if (options?.fromLateRetry) {
          lateRetryInFlightRef.current.delete(key);
        }
      }
      setChecks((previous) => new Map(previous).set(key, result));
      // The listing rewrote the source's state either way; the stage reads it back.
      await readBack();
      // If a late automatic check finds a previously unchecked key was rejected, tell
      // the person at once with the key field open to type it again.
      if (
        options?.fromLateRetry
        && result.kind === 'rejected'
        && activeRef.current
        && !dialogOpenRef.current
      ) {
        setEditing(source.id);
      }
    }, [readBack]);

    const sourceCanCheck = React.useCallback((source: Source): boolean => (
      source.kind === 'api_key' ? (hubAdmitted || apiKeyPendingInstall) : hubAdmitted
    ), [hubAdmitted, apiKeyPendingInstall]);

    const checkable = active && sourceRead === 'read' && !verifying;
    React.useEffect(() => {
      if (!checkable) return;
      for (const source of sources) {
        if (!stagedSource(source) || !sourceNeedsCheck(source) || !sourceCanCheck(source)) continue;
        if (checkedRef.current.has(sourceCheckKey(source))) continue;
        void runCheck(source);
      }
    }, [checkable, sources, sourceCanCheck, runCheck]);

    /** The check a card shows: its own answer, or 「checking」 for one about to start. */
    const checkFor = (source: Source | undefined): SourceCheck | undefined => {
      if (!source) return undefined;
      const held = checks.get(sourceCheckKey(source));
      if (held) return held;
      return sourceCanCheck(source) && sourceNeedsCheck(source) ? { kind: 'checking' } : undefined;
    };
    const checking = sources.some((source) =>
      stagedSource(source) && checkFor(source)?.kind === 'checking');
    const uncheckedSources = React.useMemo(() => sources.filter((source) => (
      stagedSource(source)
      && source.kind === 'api_key'
      && sourceCanCheck(source)
      && checks.get(sourceCheckKey(source))?.kind === 'unchecked'
    )), [sources, checks, sourceCanCheck]);
    const uncheckedSourcesRef = React.useRef(uncheckedSources);
    uncheckedSourcesRef.current = uncheckedSources;

    // Automatic late check for keys saved without a net: every 30 s while the page
    // is active and visible, and at once when the browser reports it is back online.
    // Never polls while hidden in the background.
    const hasUnchecked = active && sourceRead === 'read' && !verifying && uncheckedSources.length > 0;
    React.useEffect(() => {
      if (!hasUnchecked) return undefined;
      const CHECK_INTERVAL_MS = 30_000;
      let timer: ReturnType<typeof globalThis.setTimeout> | undefined;
      let pendingVisibleCheck = false;
      const isHidden = (): boolean =>
        typeof document !== 'undefined' && document.visibilityState === 'hidden';
      const clearTimer = () => {
        if (timer !== undefined) {
          globalThis.clearTimeout(timer);
          timer = undefined;
        }
      };
      const triggerCheck = () => {
        if (isHidden()) {
          pendingVisibleCheck = true;
          return;
        }
        pendingVisibleCheck = false;
        for (const source of uncheckedSourcesRef.current) {
          void runCheck(source, null, { fromLateRetry: true });
        }
      };
      const schedule = () => {
        clearTimer();
        if (isHidden()) return;
        timer = globalThis.setTimeout(() => {
          timer = undefined;
          triggerCheck();
          schedule();
        }, CHECK_INTERVAL_MS);
      };
      const onOnline = () => {
        clearTimer();
        triggerCheck();
        schedule();
      };
      const onVisibilityChange = () => {
        if (isHidden()) {
          clearTimer();
        } else if (pendingVisibleCheck) {
          triggerCheck();
          schedule();
        } else {
          schedule();
        }
      };
      if (typeof window !== 'undefined') window.addEventListener('online', onOnline);
      if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange);
      schedule();
      return () => {
        clearTimer();
        if (typeof window !== 'undefined') window.removeEventListener('online', onOnline);
        if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange);
      };
    }, [hasUnchecked, runCheck]);

    const hasCheckedSource = sourceRead === 'read' && sources.some((source) => {
      if (!stagedSource(source) || !usableSource(source)) return false;
      const check = checkFor(source);
      if (check?.kind === 'connected') return check.models > 0;
      if (check?.kind === 'changed') return suppliedModelCount(source) > 0;
      if (check?.kind === 'checking' || check?.kind === 'unchecked' || check?.kind === 'rejected' || check?.kind === 'failed') {
        return false;
      }
      return !sourceNeedsCheck(source);
    });
    const hasUncheckedOnly = hasSource
      && !hasCheckedSource
      && sources.some((source) => stagedSource(source) && checkFor(source)?.kind === 'unchecked');

    const editingSource = editing === null ? null : sources.find((source) => source.id === editing) ?? null;
    const openEdit = React.useCallback((id: string) => {
      const target = sources.find((source) => source.id === id);
      const allowed = target?.kind === 'api_key' ? apiKeyAdmitted : writeAdmitted;
      if (!allowed || sourceRead !== 'read') return;
      setEditing(id);
    }, [apiKeyAdmitted, writeAdmitted, sourceRead, sources]);

    const action = providerAction({
      pendingCount: pending.length,
      importFailed,
      supply: sourceRead === 'read'
        ? { kind: 'read', hasSource, hasCheckedSource, hasUncheckedOnly }
        : { kind: sourceRead },
      gatewayBusy,
      gatewayDownloading: gatewayPhase === 'installing',
      enginePendingInstall,
      apiKeyAdmitted: hubAdmitted || apiKeyPendingInstall,
      // The same admission the dialogs are opened and submitted against, so the footer
      // cannot reach a write the rest of the screen refuses. `gatewayBusy` and
      // `verifying` are answered earlier in that ordering and stay separate facts.
      hubAdmitted,
      verifying,
      checking,
    });

    // Held in a ref so a shell that re-renders on every publication cannot turn this
    // into a loop: what the effect depends on is the action's VALUE.
    const publishRef = React.useRef(onActionChange);
    publishRef.current = onActionChange;
    React.useEffect(() => {
      if (!active) return;
      publishRef.current(providerSetupAction({
        kind: action.kind,
        count: action.count,
        ...(action.blocked ? { blocked: true } : {}),
      }));
    }, [active, action.kind, action.count, action.blocked]);

    React.useImperativeHandle(ref, () => ({
      activate: () => {
        // A blocked state is the right one to show and the wrong one to press. The
        // shell already renders it disabled; refusing it here too is what makes a
        // keyboard activation on a stale render unrepresentable rather than merely
        // unlikely.
        if (action.blocked) return;
        switch (action.kind) {
          case 'import':
          case 'retryImport':
            // Consent is the takeover's, always. Continuing is what the next press
            // does, once the batch has landed and the rescan has emptied the pending
            // set — an automatic navigation here would hide the report of what landed.
            openImport();
            return;
          case 'continue':
            onNavigate('assistants');
            return;
          case 'add':
            openAdd(true, null);
            return;
          case 'retrySupply':
            // Asking again is the whole action. The effect flips back to 「reading」 on
            // its way in, so the button reports the retry it just started. It is the
            // supply read that failed, so the supply read is what it asks for again.
            retrySupply();
            return;
          default:
            // Busy. The shell already renders the action disabled; ignoring the call
            // rather than trusting that is what makes it unrepresentable.
        }
      },
    }), [action.kind, action.blocked, onNavigate, openAdd, openImport, retrySupply]);

    // ── Writes landing ──────────────────────────────────────────────────────

    const landSource = React.useCallback(async (created: SourceCreated | null, viaMore: boolean) => {
      setVerifying(true);
      try {
        // The dialog swallows a rejection here to stay closable, so reporting a
        // failed readback is this screen's job, and `readBack` does it.
        await readBack();
        const id = created?.source.id;
        if (!viaMore || !id) return;
        setFlowState((previous) => (previous.addedThroughMore.includes(id)
          ? previous
          : { ...previous, addedThroughMore: [...previous.addedThroughMore, id] }));
      } finally {
        setVerifying(false);
      }
    }, [setFlowState, readBack]);

    const changeSelection = React.useCallback((selectedBackends: AgentBackend[]) => {
      const newlySelected = selectedBackends.filter((backend) => !selection.selectedBackends.includes(backend));
      clearMigrationDismissed(offeredImportKeys(selection).filter((item) => newlySelected.includes(item.backend)));
      // Editing the selection retires the verdict the server gave about the batch it
      // no longer describes.
      setImportFailed(false);
      setFlowState((previous) => ({
        ...previous,
        providerSelection: { ...previous.providerSelection, selectedBackends },
      }));
    }, [selection, setFlowState]);

    const toggleSlot = React.useCallback((slot: ProviderSlot) => {
      changeSelection(toggleSlotSelection(selection, slot));
    }, [changeSelection, selection]);

    const declineImport = React.useCallback(() => {
      writeMigrationDismissed(offeredImportKeys(selection));
      changeSelection([]);
    }, [selection, changeSelection]);

    // ── Sentence ────────────────────────────────────────────────────────────

    const summary = providerSummary({
      scan: shownScan,
      sources,
      selected: shownSelected,
      failed: supplyFailed,
      reading: sourceRead === 'reading',
    });
    const showSilentScanNotice = (scanSilent || appliedSilentProjects.length > 0)
      && sourceRead !== 'unreadable'
      && summary.kind !== 'error';
    // Said beside Continue rather than discovered on the next screen: every key on the
    // stage has been asked, and none of them can supply a model.
    // A picture the screen could not read keeps its own error and Retry instead.
    const warnNothingPassed = summary.kind !== 'error' && sourceRead === 'read' && (hubAdmitted || apiKeyPendingInstall)
      && nothingPassed(sources, checks);
    const summaryTone = summary.kind === 'error' || warnNothingPassed ? 'error' : null;
    // 「稍后再配」 stays open whenever the person cannot yet continue (no provider,
    // downloading/stopped engine, or an unchecked offline key), without blinking in
    // during an ordinary sub-second online key check.
    const offerLater = onLater !== undefined
      && !(action.kind === 'continue' && !action.blocked)
      && !(action.kind === 'checking' && hasSource && !hasUncheckedOnly && hubAdmitted);
    const dialogEngineWaiting: 'downloading' | 'stopped' | 'starting' | null = writeAdmitted
      ? null
      : gatewayPhase === 'installing'
        ? 'downloading'
        : gatewayPhase === 'starting'
          ? 'starting'
          : gatewayDownloadStopped
            ? 'stopped'
            : null;
    const summaryText = warnNothingPassed
      ? t('onboarding.providers.nothingPassed')
      : summary.kind === 'pending'
      ? ''
      : summary.kind === 'none'
      ? t('onboarding.providers.summaryNone')
      : summary.kind === 'error'
        ? t('onboarding.providers.summaryError')
        : [
          t(
            summary.kind === 'added'
              ? 'onboarding.providers.summaryAdded'
              : 'onboarding.providers.summarySelected',
            { count: summary.count, names: formatNames(summary.names, t('onboarding.providers.summaryNameSeparator')) },
          ),
        ].join(' · ');

    return (
      <div className="onboarding-setup">
        <header className="onboarding-heading">
          {/* `h1` with a programmatic tab stop, like every other screen's heading: the
              shell moves focus here on activation, and a heading it cannot find or
              cannot focus leaves a keyboard journey standing on the footer button. */}
          <h1 tabIndex={-1}>{t('onboarding.providers.title')}</h1>
          <p>{t('onboarding.providers.subtitle')}</p>
        </header>

        <div className="onboarding-stage">
          <div
            ref={attachStage}
            className="setup-provider-stage"
            data-motion={motion.running ? 'running' : 'paused'}
            // The diagram's meaning is its arrangement, which a screen reader cannot
            // see. One group, named by what the arrangement says.
            role="group"
            aria-label={t('onboarding.providers.stageLabel')}
          >
            <div className="setup-provider-grid">
              {slots.map((slot) => (
                <ProviderCard
                  key={slot.vendor}
                  slot={slot}
                  selected={slotSelected(slot, selection.selectedBackends)}
                  onToggle={() => toggleSlot(slot)}
                  // The brand, not the slot's identity: the dialog opens on a catalog
                  // vendor, and a card standing for a credential the server named no
                  // provider for has none to open on.
                  onAdd={() => openAdd(false, slot.brand)}
                  onEdit={slot.source ? () => openEdit(slot.source!.id) : undefined}
                  check={checkFor(slot.source)}
                />
              ))}
              <AddMoreCard
                count={addedThroughMoreCount(flowState.addedThroughMore, sources)}
                onAdd={() => openAdd(true, null)}
              />
            </div>

            <SupplyWires
              direction="inbound"
              stage={stage}
              endpointSelector=".setup-provider-card"
            />

            <GatewayCard
              phase={gatewayPhase}
              failedStep={gatewayRun.kind === 'failed' ? gatewayRun.step : null}
              downloadProgress={liveDownloadProgress}
              downloadStopped={gatewayDownloadStopped}
              downloadFailureCause={gatewayDownloadFailureCause}
              onRetry={gatewayPhase === 'failed' || gatewayPhase === 'unsupported' ? retryGateway : null}
            />

            <SupplyWires
              direction="outbound"
              stage={stage}
              endpointSelector=".setup-destination"
            />

            <DestinationRow />

            {/* Offered while there is nothing to continue with: someone who has a
                provider continues, and the way out is for someone who has none yet. */}
            <p
              className="setup-provider-summary"
              {...(summaryTone ? { 'data-tone': summaryTone } : {})}
              {...(offerLater ? { 'data-later': '' } : {})}
              role="status"
              aria-live="polite"
            >
              <span>{summaryText}</span>
              {(summary.kind === 'error' || offerLater) && (
                <span className="setup-summary-actions">
                  {summary.kind === 'error' && (
                    <Button type="button" variant="outline" size="sm" className="setup-summary-retry" onClick={retrySupply}>
                      {t('common.retry')}
                    </Button>
                  )}
                  {/* Quiet way out whenever the person cannot yet continue (no provider,
                      engine still downloading/stopped, or an offline unchecked key). */}
                  {offerLater && (
                    <Button type="button" variant="link" size="xs" className="setup-summary-later h-auto p-0"
                      disabled={!active || laterPending} onClick={onLater}>
                      {t('onboarding.providers.later')}
                    </Button>
                  )}
                </span>
              )}
            </p>
            {showSilentScanNotice && (
              appliedSilentProjects.length > 0 ? (
                <SilentProjectsNotice
                  inline
                  projects={appliedSilentProjects}
                  action={(
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="setup-summary-retry"
                      disabled={manualScanBusy}
                      onClick={retryScan}
                    >
                      {t('common.retry')}
                    </Button>
                  )}
                />
              ) : (
                <p className="setup-scan-notice" role="status" aria-live="polite">
                  <span>{t('onboarding.providers.scanSilentFolder')}</span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="setup-summary-retry"
                    disabled={manualScanBusy}
                    onClick={retryScan}
                  >
                    {t('common.retry')}
                  </Button>
                </p>
              )
            )}
          </div>
        </div>

        {addDialog && (
          <AddSourceDialog
            more={addDialog.more}
            vendor={addDialog.vendor}
            detected={detected}
            pendingCount={pending.length}
            sources={sources}
            sourceReads={sourceReads}
            // Admission is not only a door: it can be withdrawn while this is open, and
            // the write is the thing that must not happen then. Closing the dialog
            // instead would take down a flow that is mid-authorization and lose the
            // report of what it landed, which is worse than the press it prevents.
            writable={writeAdmitted}
            apiKeyWritable={apiKeyAdmitted}
            engineWaiting={dialogEngineWaiting}
            downloadFailureCause={gatewayDownloadFailureCause}
            downloadProgress={liveDownloadProgress}
            isSelected={(slot) => slotSelected(slot, selection.selectedBackends)}
            onToggleDetected={toggleSlot}
            onReviewDetected={() => { setAddDialog(null); openImport(); }}
            onAdded={(created) => landSource(created, addDialog.more)}
            onClose={() => setAddDialog(null)}
          />
        )}

        {editingSource && (
          <SourceKeyDialog
            source={editingSource}
            label={slots.find((slot) => slot.source?.id === editingSource.id)?.label ?? editingSource.display_name}
            check={checkFor(editingSource)}
            writable={editingSource.kind === 'api_key' ? apiKeyAdmitted : writeAdmitted}
            offlineSuspected={offlineSuspected}
            onReplaced={async (replaced, check) => {
              // The replacement listed the provider's models before it committed, so
              // the card can say what that found without asking a second time.
              const key = sourceCheckKey(replaced);
              checkedRef.current.add(key);
              setChecks((previous) => new Map(previous).set(key, check));
              await landSource(null, false);
            }}
            onChanged={() => landSource(null, false)}
            onRecheck={(agreed) => {
              // A check is a write: it rewrites the source's state.
              const allowed = editingSource.kind === 'api_key' ? apiKeyAdmitted : writeAdmitted;
              if (!allowed) return;
              checkedRef.current.delete(sourceCheckKey(editingSource));
              void runCheck(editingSource, agreed);
            }}
            onClose={() => setEditing(null)}
          />
        )}

        {importOpen && (
          <MigrationDialog
            open
            scope="setup"
            eligible={isImportableKey}
            takeable={isImportableKey}
            value={selection}
            // The add dialog's admission plus the one thing only this batch needs: an
            // engine that stopped while the review was open has nothing to migrate keys
            // into, and a host that cannot install one has a server-side refusal waiting
            // behind the button. Either way the review stays readable and cancellable and
            // only the batch is refused — and Settings passes nothing and keeps writing,
            // as it always has.
            writable={migrationAdmitted}
            onChange={(next) => changeSelection(next.selectedBackends)}
            onApplied={(applied, silentProjects = []) => {
              // `onApplied(0)` is a refresh trigger, not a receipt: the takeover reports
              // a rejected batch that way, and the only observable difference between a
              // batch that landed and one that did not is this number. The count moves
              // only when something actually landed.
              //
              // The snapshot is spent on BOTH paths, in this tick. Success would
              // otherwise keep advertising rows that are now imported until the rescan
              // answers. A terminal rejection — `migration_credentials_invalid` closes
              // the dialog behind it — would otherwise leave the held scan and consent
              // looking like a batch still authorized to submit; a failed rescan must
              // not be able to revive those ids, and retrying them returns the same
              // error forever. Re-reading is what surfaces the reauthentication.
              setImportFailed(applied === 0);
              if (applied > 0) {
                setAppliedSilentProjects(silentProjects);
                if (silentProjects.length > 0) setScanSilent(true);
              }
              setFlowState((previous) => ({
                ...previous,
                importedCount: applied > 0 ? previous.importedCount + applied : previous.importedCount,
                providerSelection: { scan: null, selectedBackends: [] },
              }));
              setSupplyToken((token) => token + 1);
            }}
            onClose={() => setImportOpen(false)}
            onDecline={declineImport}
          />
        )}
      </div>
    );
  },
);
