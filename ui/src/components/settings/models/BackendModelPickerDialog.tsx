// Picking models to add to a backend's catalog.
//
// The lists render one server read. What a candidate is, which group it
// belongs to, which suppliers it has, and what its label and efforts should be
// are all answered by `GET .../models/candidates` (C4) — this file adds no rule
// of its own, because every rule it could add is one the server already applies
// to the write that follows. A client that re-derived them would disagree with
// the server the moment either changed.
//
// A search also asks the model catalog (the custom-model editor's lookup), so a
// model no provider lists is still one click away, described by the catalog; and
// a search that finds nothing to add ends in adding exactly what was typed.
//
// It writes nothing either. Picks go back into the catalog dialog's draft, so
// the list still settles through one `PUT .../models` with one baseline.
import * as React from 'react';
import { ChevronRight, LoaderCircle, Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { SearchBox } from '@/components/ui/search-box';
import { cn } from '@/lib/utils';
import { getBackendUiMeta } from '@/lib/agentBackends';
import { backendModelId, catalogPick, chosenCandidate, EMPTY_PICKER_GROUPS, pickerGroups, typedPick } from './backendCatalog';
import type { ChosenCandidate, PickerGroups } from './backendCatalog';
import { FamilyEffortChips } from './FamilyEffortChips';
import {
  countByFamilyId,
  familyRowPresentation,
  readFamilyEfforts,
  readFamilyId,
} from './familyDisplay';
import { modelSearchMatches } from './modelSearch';
import { modelsApi } from './modelsApi';
import { RadioDot } from './RadioDot';
import type { AgentBackend, BackendModelCandidates, ModelCandidate, ModelCandidateSupplier, ModelsDevMatch } from './types';

type ReadState = 'loading' | 'ready' | 'error';

/** The catalog is asked once typing pauses, like the custom-model editor's lookup. */
const CATALOG_DEBOUNCE_MS = 250;
/** Catalog rows trail the providers' own; a handful is what a search needs. */
const CATALOG_ROWS = 6;

/** The catalog's answer to one query. */
type CatalogRead = { query: string; matches: readonly ModelsDevMatch[] };

const NO_SEED: ReadonlySet<string> = new Set();
const NO_PICKS: ReadonlyMap<string, ChosenCandidate> = new Map();
/** More provider models than one screen holds open folded, one line per provider. */
const PROVIDER_FOLD_ABOVE = 12;
/** One provider's models past this many get a second fold, by how their IDs begin. */
const SEGMENT_FOLD_ABOVE = 30;
const SEGMENT_MIN = 3;
/** How an ID begins, read off its text and nothing else: the path in front of a
 *  slash, otherwise the word in front of the first hyphen. No vendor is guessed. */
const leadingSegment = (id: string): string | null => {
  const slash = id.indexOf('/');
  if (slash > 0) return id.slice(0, slash + 1);
  const hyphen = id.indexOf('-');
  return hyphen > 0 ? id.slice(0, hyphen + 1) : null;
};
/** A long provider list by leading segment, in first-seen order; segments too
 *  small to be worth a fold share one 「other」 at the end. Null when the split
 *  would not shorten anything. */
const segmentGroups = (rows: ModelCandidate[]): { key: string; label: string | null; rows: ModelCandidate[] }[] | null => {
  if (rows.length <= SEGMENT_FOLD_ABOVE) return null;
  const bySegment = new Map<string, ModelCandidate[]>();
  for (const candidate of rows) {
    const segment = leadingSegment(candidate.id) ?? '';
    bySegment.set(segment, [...(bySegment.get(segment) ?? []), candidate]);
  }
  const named = [...bySegment].filter(([segment, members]) => segment !== '' && members.length >= SEGMENT_MIN);
  if (named.length < 2) return null;
  const rest = [...bySegment].filter(([segment, members]) => segment === '' || members.length < SEGMENT_MIN).flatMap(([, members]) => members);
  return [
    ...named.map(([segment, members]) => ({ key: segment, label: segment, rows: members })),
    ...(rest.length > 0 ? [{ key: '', label: null, rows: rest }] : []),
  ];
};

/**
 * The seed, re-agreed against the read that just arrived.
 *
 * A re-ask is a question about suppliers, so only today's answer can settle it:
 * a seeded id the server still offers comes back picked with its current chips,
 * and one it no longer offers is simply not picked. That withdrawal needs no
 * sentence of its own — the row is absent and the confirmation counts one fewer,
 * which is the same signal the user gets from unpicking it themselves, and
 * nothing carries the old projection forward.
 */
const seededPicks = (
  read: BackendModelCandidates,
  seed: ReadonlySet<string>,
): ReadonlyMap<string, ChosenCandidate> => {
  const picks = new Map<string, ChosenCandidate>();
  if (seed.size === 0) return picks;
  for (const candidate of [...read.builtin, ...read.providers]) {
    if (seed.has(candidate.id) && !picks.has(candidate.id)) picks.set(candidate.id, chosenCandidate(candidate));
  }
  return picks;
};

/** Id, display name, and supplier name — the three things a row shows are the
 *  three things a query searches, so nothing on screen is unsearchable and
 *  nothing off it is matched. */
const matchesQuery = (candidate: ModelCandidate, needle: string): boolean => modelSearchMatches(needle, [
  candidate.id,
  candidate.display_name,
  readFamilyId(candidate),
  ...candidate.suppliers.map((supplier) => supplier.source_name),
]);

export const BackendModelPickerDialog: React.FC<{
  open: boolean;
  backend: AgentBackend;
  /** Ids the catalog draft already holds — saved rows and unsaved additions alike. */
  listedIds: ReadonlySet<string>;
  /** Ids to open with already picked, for a re-ask: the server refused an
   *  addition because its suppliers had moved (C1), so the same models come back
   *  selected with the chips they have now and one confirmation answers again.
   *  Applied against the read, not before it — see `seededPicks`. Keep the value
   *  stable while the dialog is open. */
  seedPicked?: ReadonlySet<string>;
  onCancel: () => void;
  /** The picks, each carrying the projection its row displayed. */
  onAdd: (chosen: ChosenCandidate[]) => void;
  /** Hand off to the custom-model editor, seeding the id with the query when the
   *  action the user pressed named it, with the rows ticked so far: going on to
   *  write one more model does not untick the others. A host with no editor to
   *  hand off to — setup picking a built-in assistant's first model — omits it,
   *  and the action is not offered. */
  onCustom?: (seedId: string, picks: ChosenCandidate[]) => void;
  /** `one` asks for a single model — setup choosing a built-in assistant's model —
   *  so picking a row replaces the pick instead of adding to it. */
  choose?: 'many' | 'one';
  /** The search the dialog opens with: a search the model list already ran. */
  initialQuery?: string;
  /** The add is being written: the dialog holds still until it settles. */
  busy?: boolean;
  /** Offer only models a provider lists. Setup has no step to route a model nothing
   *  supplies, so there a catalog row or a typed ID would leave the assistant with no
   *  model; Settings offers them, where the model's route can be set by hand. */
  suppliedOnly?: boolean;
}> = ({ open, backend, listedIds, seedPicked, onCancel, onAdd, onCustom, choose = 'many', initialQuery = '', busy = false, suppliedOnly = false }) => {
  const { t } = useTranslation();
  const [readState, setReadState] = React.useState<ReadState>('loading');
  const [candidates, setCandidates] = React.useState<BackendModelCandidates | null>(null);
  const [query, setQuery] = React.useState(initialQuery);
  const [catalog, setCatalog] = React.useState<CatalogRead>({ query: '', matches: [] });
  /** What the confirmation will send, held as the agreement itself rather than as
   *  ids beside a projection kept somewhere else. */
  const [chosen, setChosen] = React.useState<ReadonlyMap<string, ChosenCandidate>>(NO_PICKS);
  /** Providers whose fold the user has set, and to what; the rest keep the default. */
  const [folds, setFolds] = React.useState<ReadonlyMap<string, boolean>>(new Map());
  const readAttempt = React.useRef(0);

  const load = React.useCallback((seed: ReadonlySet<string>) => {
    const attempt = ++readAttempt.current;
    setReadState('loading');
    setChosen(NO_PICKS);
    void (async () => {
      try {
        const read = await modelsApi.getAgentModelCandidates(backend);
        if (attempt !== readAttempt.current) return;
        setCandidates(read);
        setChosen(seededPicks(read, seed));
        setReadState('ready');
      } catch {
        if (attempt === readAttempt.current) setReadState('error');
      }
    })();
  }, [backend]);

  const seed = seedPicked ?? NO_SEED;
  React.useEffect(() => {
    if (!open) return;
    setQuery(initialQuery);
    setFolds(new Map());
    load(seed);
    return () => { readAttempt.current += 1; };
    // Opening with a query is opening a search; a later prop change is not a new one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [load, open, seed]);

  const allGroups = candidates ? pickerGroups(candidates, listedIds) : EMPTY_PICKER_GROUPS;
  const supplied = (candidate: ModelCandidate) => !suppliedOnly || candidate.suppliers.length > 0;
  const groups: PickerGroups = {
    fresh: allGroups.fresh.filter(supplied),
    builtin: allGroups.builtin.filter(supplied),
    providers: allGroups.providers.filter(supplied),
    listed: allGroups.listed,
  };
  const needle = query.trim().toLowerCase();
  const filtering = needle !== '';
  const shown: PickerGroups = {
    fresh: groups.fresh.filter((candidate) => matchesQuery(candidate, needle)),
    builtin: groups.builtin.filter((candidate) => matchesQuery(candidate, needle)),
    providers: groups.providers.filter((candidate) => matchesQuery(candidate, needle)),
    // With no query the list shows only what can be added, so the already-added
    // group exists exactly when a search could otherwise dead-end on it.
    listed: filtering ? groups.listed.filter((candidate) => matchesQuery(candidate, needle)) : [],
  };

  /**
   * The catalog's answer to the current search: models it knows that no group above
   * offers. Asked only while a search is typed and the candidates are read, so a row
   * it adds is judged against the same ids the groups hold. An unreachable catalog
   * adds nothing — the providers' rows and the typed-ID action still stand.
   */
  const searchText = query.trim();
  // Only the answer is stored: an answer for another query reads as 「still asking」.
  React.useEffect(() => {
    if (suppliedOnly || !open || readState !== 'ready' || searchText === '') return undefined;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void modelsApi.searchModelsDev(searchText, controller.signal).then(
        (matches) => { if (!controller.signal.aborted) setCatalog({ query: searchText, matches }); },
        () => { if (!controller.signal.aborted) setCatalog({ query: searchText, matches: [] }); },
      );
    }, CATALOG_DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [open, readState, searchText]);
  const offeredIds = new Set([...groups.fresh, ...groups.builtin, ...groups.providers, ...groups.listed].map((candidate) => candidate.id));
  const catalogPicks = !suppliedOnly && filtering && catalog.query === searchText
    ? catalog.matches
      .map((match) => catalogPick(match, backend))
      .filter((pick, index, all) => pick.candidate.id !== ''
        && !offeredIds.has(pick.candidate.id) && !listedIds.has(pick.candidate.id)
        && all.findIndex((other) => other.candidate.id === pick.candidate.id) === index)
      .slice(0, CATALOG_ROWS)
    : [];
  const catalogSettled = suppliedOnly || !filtering || catalog.query === searchText;
  const addableShown = shown.fresh.length + shown.builtin.length + shown.providers.length + catalogPicks.length;
  const nothingShown = addableShown === 0 && shown.listed.length === 0;
  /** What was typed, as an ID — offered once nothing that can be added matched and
   *  the catalog has answered, and never for an ID the list or a group already holds. */
  const typedId = backendModelId(searchText);
  const offerTyped = !suppliedOnly && filtering && catalogSettled && addableShown === 0 && typedId !== ''
    && !offeredIds.has(typedId) && !listedIds.has(typedId);

  /** Picking a row records the row: the id and the suppliers it is showing.
   *  Unpicking deletes that one object, so there is no expectation left over to
   *  promise something about a model the user just took off the list. */
  const toggle = (candidate: ModelCandidate, pick: ChosenCandidate = chosenCandidate(candidate)) => {
    setChosen((current) => {
      const next = new Map(choose === 'one' ? [] : current);
      if (!current.has(candidate.id)) next.set(candidate.id, pick);
      else if (choose === 'many') next.delete(candidate.id);
      return next;
    });
  };

  /** Resolved against the unfiltered groups, in group order: a pick survives
   *  clearing or retyping the query, and additions land in the order they were
   *  offered rather than the order they were clicked. The count comes from the
   *  same list the confirmation sends, so a seeded id the current read no longer
   *  offers cannot be counted in a label that would then add fewer. */
  const groupPicks = [...groups.fresh, ...groups.builtin, ...groups.providers].flatMap((candidate) => {
    const pick = chosen.get(candidate.id);
    return pick ? [pick] : [];
  });
  // Catalog picks carry their own row, so they outlive the search that showed them.
  const picks = [
    ...groupPicks,
    ...[...chosen.values()].filter((pick) => pick.row && !offeredIds.has(pick.candidate.id)),
  ];
  /** Adding what was typed needs no second step: it is the one thing left to do. */
  const addTyped = () => !busy && onAdd(choose === 'one' ? [typedPick(typedId, backend)] : [...picks, typedPick(typedId, backend)]);

  const typedAction = (prominent: boolean) => (
    <button
      type="button"
      className={cn('model-hub-picker-typed', prominent && 'model-hub-picker-typed--prominent')}
      disabled={busy}
      onClick={addTyped}
    >
      <Plus aria-hidden="true" />
      <span className="min-w-0 flex-1">
        <span className="model-hub-picker-typed-title">
          {t('settings.models.gateway.picker.customFromQuery', { query: typedId })}
        </span>
      </span>
    </button>
  );

  // Judged on the full inventory (like `providerCount`), so searching never shifts
  // row layout: Sources that carry at least one declared family use the stacked
  // identity + untruncated ID layout across their sibling rows, while undeclared
  // Sources keep the compact one-line layout unchanged.
  const declaredSourceIds = React.useMemo(() => {
    const ids = new Set<string>();
    if (!candidates) return ids;
    for (const candidate of [...candidates.builtin, ...candidates.providers, ...candidates.in_list]) {
      if (readFamilyEfforts(candidate).length === 0 && readFamilyId(candidate) === null) continue;
      for (const supplier of candidate.suppliers) ids.add(supplier.source_id);
    }
    return ids;
  }, [candidates]);

  const isDeclaredLayout = (candidate: ModelCandidate): boolean => (
    readFamilyEfforts(candidate).length > 0
    || readFamilyId(candidate) !== null
    || candidate.suppliers.some((supplier) => declaredSourceIds.has(supplier.source_id))
  );

  const group = (key: 'fresh' | 'builtin' | 'providers' | 'listed', label: string, rows: ModelCandidate[]) => {
    if (rows.length === 0) return null;
    const familyCounts = countByFamilyId(rows);
    return (
      <div
        key={key}
        role="group"
        aria-label={label}
        className="model-hub-picker-group"
        {...(key === 'fresh' ? { 'data-new-models': '' } : {})}
      >
        <div className="model-hub-picker-group-head">
          <span>{label}</span>
          <span>{rows.length}</span>
        </div>
        {rows.map((candidate) => {
          const familyId = readFamilyId(candidate);
          return (
          <PickerRow
            key={candidate.id}
            candidate={candidate}
            picked={chosen.has(candidate.id)}
            listed={key === 'listed'}
            single={choose === 'one'}
            declaredLayout={isDeclaredLayout(candidate)}
            familySiblingCount={familyId ? (familyCounts.get(familyId) ?? 1) : 1}
            onToggle={() => toggle(candidate)}
          />
          );
        })}
      </div>
    );
  };

  /**
   * 「From your providers」, one fold per provider.
   *
   * A model several providers list sits under each of them — it is one model,
   * so ticking it in one place ticks it in all. A long inventory opens folded,
   * a short one open; a search opens every provider that has a match and drops
   * the ones that have none, so a fold never hides an answer.
   */
  const providerGroups = (label: string, rows: ModelCandidate[]) => {
    const bySource = new Map<string, { name: string; rows: ModelCandidate[] }>();
    for (const candidate of rows) {
      for (const supplier of candidate.suppliers) {
        const entry = bySource.get(supplier.source_id) ?? { name: supplier.source_name, rows: [] };
        if (!entry.rows.includes(candidate)) entry.rows.push(candidate);
        bySource.set(supplier.source_id, entry);
      }
    }
    // One provider needs no heading of its own. Judged on the whole inventory, not
    // on what a search left of it, so searching never changes how the list is laid out.
    const providerCount = new Set(groups.providers.flatMap((candidate) => candidate.suppliers.map((supplier) => supplier.source_id))).size;
    if (providerCount < 2) return group('providers', label, rows);
    if (rows.length === 0) return null;
    // A re-ask reopens the picker on picks whose suppliers moved, to be looked at
    // again: whatever holds one of them starts open, however long the inventory is.
    const holdsSeed = (members: ModelCandidate[]) => members.some((candidate) => seed.has(candidate.id));
    // A row no provider is named for has no fold to sit under; it stays in the list, after them.
    const unnamed = rows.filter((candidate) => candidate.suppliers.length === 0);
    const openByDefault = groups.providers.length <= PROVIDER_FOLD_ABOVE;
    return (
      <div key="providers" role="group" aria-label={label} className="model-hub-picker-group">
        <div className="model-hub-picker-group-head">
          <span>{label}</span>
          <span>{rows.length}</span>
        </div>
        {[...bySource].map(([sourceId, entry]) => {
          const unfolded = filtering || (folds.get(sourceId) ?? (openByDefault || holdsSeed(entry.rows)));
          const pickedHere = entry.rows.filter((candidate) => chosen.has(candidate.id)).length;
          return (
            <div key={sourceId} role="group" aria-label={entry.name} className="model-hub-picker-source">
              <button
                type="button"
                aria-expanded={unfolded}
                disabled={filtering}
                className="model-hub-picker-source-head"
                onClick={() => setFolds((current) => new Map(current).set(sourceId, !unfolded))}
              >
                <ChevronRight aria-hidden="true" className={cn(unfolded && 'rotate-90')} />
                <span className="min-w-0 truncate">{entry.name}</span>
                <span className="model-hub-picker-source-count">{entry.rows.length}</span>
                {pickedHere > 0 && (
                  <span className="model-hub-picker-source-picked">{t('settings.models.gateway.picker.sourcePicked', { count: pickedHere })}</span>
                )}
              </button>
              {unfolded && (() => {
                const sourceFamilyCounts = countByFamilyId(entry.rows);
                const row = (candidate: ModelCandidate) => {
                  const familyId = readFamilyId(candidate);
                  return (
                  <PickerRow
                    key={candidate.id}
                    candidate={candidate}
                    picked={chosen.has(candidate.id)}
                    listed={false}
                    single={choose === 'one'}
                    grouped
                    declaredLayout={isDeclaredLayout(candidate)}
                    familySiblingCount={familyId ? (sourceFamilyCounts.get(familyId) ?? 1) : 1}
                    onToggle={() => toggle(candidate)}
                  />
                  );
                };
                const segments = segmentGroups(entry.rows);
                if (!segments) return <div className="model-hub-picker-source-rows">{entry.rows.map(row)}</div>;
                return (
                  <div className="model-hub-picker-source-rows">
                    {segments.map((segment) => {
                      const foldKey = `${sourceId}\0${segment.key}`;
                      const shown = filtering || (folds.get(foldKey) ?? holdsSeed(segment.rows));
                      const picked = segment.rows.filter((candidate) => chosen.has(candidate.id)).length;
                      return (
                        <div key={segment.key} role="group" aria-label={segment.label ?? t('settings.models.gateway.picker.segmentOther') as string} className="model-hub-picker-source">
                          <button
                            type="button"
                            aria-expanded={shown}
                            disabled={filtering}
                            className="model-hub-picker-segment-head"
                            onClick={() => setFolds((current) => new Map(current).set(foldKey, !shown))}
                          >
                            <ChevronRight aria-hidden="true" className={cn(shown && 'rotate-90')} />
                            <span className={cn('min-w-0 truncate', segment.label !== null && 'font-mono')}>
                              {segment.label ?? t('settings.models.gateway.picker.segmentOther')}
                            </span>
                            <span className="model-hub-picker-source-count">{segment.rows.length}</span>
                            {picked > 0 && (
                              <span className="model-hub-picker-source-picked">{t('settings.models.gateway.picker.sourcePicked', { count: picked })}</span>
                            )}
                          </button>
                          {shown && <div className="model-hub-picker-source-rows">{segment.rows.map(row)}</div>}
                        </div>
                      );
                    })}
                  </div>
                );
              })()}
            </div>
          );
        })}
        {unnamed.map((candidate) => (
          <PickerRow
            key={candidate.id}
            candidate={candidate}
            picked={chosen.has(candidate.id)}
            listed={false}
            single={choose === 'one'}
            declaredLayout={isDeclaredLayout(candidate)}
            onToggle={() => toggle(candidate)}
          />
        ))}
      </div>
    );
  };

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !busy) onCancel(); }}>
      <DialogContent
        // A search typed and rows ticked are work in progress, kept like a form's.
        keepOnOutsideClick
        mobileSheetHeight="tall"
        closeLabel={t('common.close') as string}
        className="model-hub-catalog-dialog model-hub-picker flex h-[min(642px,calc(100dvh-32px))] w-[min(680px,calc(100vw-32px))] max-w-[680px] flex-col gap-0 overflow-hidden rounded-[14px] p-0 max-md:w-full max-md:max-w-none max-md:rounded-t-2xl max-md:p-0 max-md:pt-2"
      >
        <DialogHeader className="model-hub-catalog-head shrink-0 justify-center border-b border-border">
          <DialogTitle className="model-hub-catalog-title">
            {choose === 'one'
              ? t('settings.models.gateway.picker.chooseTitle', { backend: getBackendUiMeta(backend).label })
              : t('settings.models.gateway.picker.title', { backend: getBackendUiMeta(backend).label })}
          </DialogTitle>
          <DialogDescription className="sr-only">
            {t(choose === 'one' ? 'settings.models.gateway.picker.chooseDescription' : 'settings.models.gateway.picker.description')}
          </DialogDescription>
        </DialogHeader>

        <div className="model-hub-catalog-body flex min-h-0 flex-1 flex-col">
          <SearchBox
            value={query}
            onValueChange={setQuery}
            placeholder={t('settings.models.gateway.picker.search') as string}
            aria-label={t('settings.models.gateway.picker.search') as string}
            className="min-w-0 shrink-0"
            disabled={readState !== 'ready'}
          />

          <div className="model-hub-catalog-scroll flex min-h-0 flex-1 flex-col overflow-y-auto">
            {readState === 'loading' ? (
              <div className="model-hub-picker-empty">
                <LoaderCircle className="size-5 animate-spin" aria-hidden="true" />
              </div>
            ) : readState === 'error' ? (
              <div className="model-hub-picker-empty">
                <p>{t('settings.models.gateway.picker.unavailable')}</p>
                <Button type="button" variant="outline" size="sm" onClick={() => load(seed)}>
                  {t('settings.models.gateway.retry')}
                </Button>
              </div>
            ) : nothingShown ? (
              <div className="model-hub-picker-empty">
                {catalogSettled ? (
                  <>
                    <p>{t(!suppliedOnly ? 'settings.models.gateway.picker.noMatch'
                      // Nothing typed and nothing supplied: no provider lists a model yet.
                      : filtering ? 'settings.models.gateway.picker.noSuppliedMatch' : 'onboarding.setup.noModelsToPick')}</p>
                    {/* Only for a typed query: with none there is nothing to name. */}
                    {offerTyped && typedAction(true)}
                  </>
                ) : <LoaderCircle className="size-5 animate-spin" aria-label={t('settings.models.gateway.picker.searchingCatalog') as string} />}
              </div>
            ) : (
              <div className="model-hub-picker-list">
                {/* ui/design: models/new-models-hint/settings-add */}
                {group('fresh', t('settings.models.gateway.picker.groupNew') as string, shown.fresh)}
                {group('builtin', t('settings.models.gateway.picker.groupBuiltin', { backend: getBackendUiMeta(backend).label }) as string, shown.builtin)}
                {providerGroups(t('settings.models.gateway.picker.groupProviders') as string, shown.providers)}
                {catalogPicks.length > 0 && (
                  <div role="group" aria-label={t('settings.models.gateway.picker.groupCatalog') as string} className="model-hub-picker-group">
                    <div className="model-hub-picker-group-head">
                      <span>{t('settings.models.gateway.picker.groupCatalog')}</span>
                      <span>{catalogPicks.length}</span>
                    </div>
                    <p className="model-hub-picker-group-note">{t('settings.models.gateway.picker.catalogNote')}</p>
                    {catalogPicks.map((pick) => (
                      <PickerRow
                        key={pick.candidate.id}
                        candidate={pick.candidate}
                        picked={chosen.has(pick.candidate.id)}
                        listed={false}
                        unlisted
                        single={choose === 'one'}
                        onToggle={() => toggle(pick.candidate, pick)}
                      />
                    ))}
                  </div>
                )}
                {group('listed', t('settings.models.gateway.picker.groupListed') as string, shown.listed)}
                {/* Only when nothing that can be added matched: then what was typed is most likely an ID. */}
                {offerTyped && typedAction(false)}
              </div>
            )}
          </div>
        </div>

        {/* `max-sm:flex-col` overrides the shared footer's `flex-col-reverse`,
            which exists so a Cancel/Confirm PAIR puts its primary nearest the
            thumb. This footer's first child is a third, tertiary action, so
            reversing lifts "Add custom model…" below the pair instead of
            leaving it above it. Stacking in DOM order restores the approved
            order — ghost row first, then Cancel/Confirm at the very bottom —
            and the `sm:` half of the primitive still owns the one-row desktop
            layout. */}
        <DialogFooter className={cn('model-hub-catalog-foot shrink-0 items-center border-t border-border max-sm:flex-col',
          onCustom ? 'sm:justify-between' : 'sm:justify-end')}>
          {onCustom && (
            <Button
              type="button"
              variant="ghost"
              className="model-hub-catalog-control shrink-0 rounded-md px-2.5 text-[12.5px] font-semibold text-muted-foreground max-sm:w-full"
              disabled={busy}
              onClick={() => onCustom('', picks)}
            >
              <Plus aria-hidden="true" />
              {t('settings.models.gateway.picker.custom')}
            </Button>
          )}
          <div className="flex w-full gap-2 sm:w-auto">
            <Button
              type="button"
              variant="outline"
              className="model-hub-catalog-control flex-1 rounded-md px-5 text-[12.5px] font-semibold sm:flex-none"
              disabled={busy}
              onClick={onCancel}
            >
              {t('settings.models.gateway.catalog.cancel')}
            </Button>
            <Button
              type="button"
              variant="brand"
              className="model-hub-catalog-control flex-1 rounded-md px-5 text-[12.5px] font-semibold sm:flex-none"
              disabled={picks.length === 0 || busy}
              onClick={() => onAdd(picks)}
            >
              {busy && <LoaderCircle className="animate-spin" aria-hidden="true" />}
              {/* The empty state borrows the catalog's own action label rather
                  than a count of zero, so the footer keeps its width and the
                  button keeps naming what it does. */}
              {choose === 'one'
                ? t('settings.models.gateway.picker.use')
                : picks.length === 0
                  ? t('settings.models.gateway.catalog.add')
                  : t('settings.models.gateway.picker.confirm', { count: picks.length })}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

/** One displayed supplier pill per Source ID; `chosenCandidate` still sends the full
 *  unmodified member list in `expected_suppliers` on PUT. */
const uniqueSuppliersBySource = (suppliers: readonly ModelCandidateSupplier[]): ModelCandidateSupplier[] => {
  const seen = new Set<string>();
  const unique: ModelCandidateSupplier[] = [];
  for (const supplier of suppliers) {
    if (seen.has(supplier.source_id)) continue;
    seen.add(supplier.source_id);
    unique.push(supplier);
  }
  return unique;
};

/**
 * One candidate.
 *
 * The row owns the `checkbox` role and the box inside it is presentational —
 * one target, one toggle, and the whole line is clickable. An already-listed row
 * renders checked and disabled: it answers 「this exists」 without offering a
 * duplicate.
 */
export const PickerRow: React.FC<{
  candidate: ModelCandidate;
  picked: boolean;
  listed: boolean;
  /** One of a single choice: the row is a radio rather than a checkbox. */
  single?: boolean;
  /** A catalog model no provider lists: the chip says so instead of naming suppliers. */
  unlisted?: boolean;
  /** Under its provider's own heading: the heading names the supplier, so the row does not. */
  grouped?: boolean;
  /** Row belongs to a declared-family Source (or is itself a declared family): stack name/id and keep IDs untruncated. */
  declaredLayout?: boolean;
  /** Number of rows in this rendered list sharing this row's `family_id`. */
  familySiblingCount?: number;
  onToggle: () => void;
}> = ({ candidate, picked, listed, single = false, unlisted = false, grouped = false, declaredLayout = false, familySiblingCount = 1, onToggle }) => {
  const { t } = useTranslation();
  const checked = picked || listed;
  const visibleSuppliers = uniqueSuppliersBySource(candidate.suppliers);
  const supplied = !grouped && (visibleSuppliers.length > 0 || unlisted);
  const presentation = familyRowPresentation(candidate, familySiblingCount);
  const displayName = presentation
    ? presentation.displayName
    : (candidate.display_name && candidate.display_name !== candidate.id ? candidate.display_name : null);
  const displayedId = presentation ? presentation.displayId : candidate.id;
  const familyEfforts = readFamilyEfforts(candidate);
  const hasFamilyEfforts = familyEfforts.length > 0;
  const useDeclaredLayout = hasFamilyEfforts || presentation !== null || declaredLayout;
  const stacked = useDeclaredLayout && Boolean(displayName || hasFamilyEfforts);
  return (
    <button
      type="button"
      role={single ? 'radio' : 'checkbox'}
      aria-checked={checked}
      disabled={listed}
      data-candidate-id={candidate.id}
      onClick={onToggle}
      className={cn(
        'model-hub-picker-row min-w-0',
        stacked && 'model-hub-picker-row--stacked',
        picked && 'is-picked',
        listed && 'model-hub-picker-row--listed cursor-not-allowed',
        supplied && 'model-hub-picker-row--suppliers',
      )}
    >
      {single
        ? <RadioDot selected={checked} />
        : <Checkbox presentational checked={checked} disabled={listed} />}
      {/* The label and the strip share a box so the checkbox stays centred on
        * the pair however the pair is arranged, and so the narrow layout can
        * stack them without the row itself having to wrap. */}
      <span className="model-hub-picker-entry">
        {/* `flex-auto`, not `flex-1`: both grow into the space the strip
          * leaves, but `flex-1` bases the label at 0, and a flex base of 0 is
          * also a shrink weight of 0 — the strip would claim its full width
          * first and the label would be left with whatever remained, down to
          * nothing. From `auto` the two yield in proportion to what they are
          * actually showing, so a wide strip costs the label some of its name
          * rather than all of it, and neither is what overflows. */}
        {/* ui/design: models/declared-families/picker-declared */}
        <span
          className={cn(
            'model-hub-picker-line flex-auto',
            useDeclaredLayout && 'model-hub-picker-line--declared',
            stacked && 'model-hub-picker-line--stacked',
          )}
        >
          {displayName ? (
            <>
              <span className="model-hub-picker-name truncate">{displayName}</span>
              <span className={cn('model-hub-picker-id font-mono', !useDeclaredLayout && 'truncate')}>{displayedId}</span>
              {hasFamilyEfforts && <FamilyEffortChips efforts={familyEfforts} className="model-hub-picker-efforts" />}
            </>
          ) : (
            // No display name, so the id IS the label and sits where one would.
            <>
              <span className={cn('model-hub-picker-name model-hub-picker-name--id font-mono', !useDeclaredLayout && 'truncate')}>{displayedId}</span>
              {hasFamilyEfforts && <FamilyEffortChips efforts={familyEfforts} className="model-hub-picker-efforts" />}
            </>
          )}
        </span>
        {supplied && (
          <span className="model-hub-picker-chips">
            {unlisted && (
              <span className="model-hub-pill model-hub-fill-0a border border-edge text-muted">
                {t('settings.models.gateway.picker.notListed')}
              </span>
            )}
            {visibleSuppliers.map((supplier) => (
              <span
                key={supplier.source_id}
                className="model-hub-pill model-hub-fill-0a border border-edge text-muted"
              >
                {supplier.source_name}
              </span>
            ))}
          </span>
        )}
      </span>
    </button>
  );
};

export default BackendModelPickerDialog;
